"""RC4.2: transfers of money between two projects of one organization (one legal entity).

A transfer is requested, previewed, approved by someone else, recorded once the bank movement is
confirmed outside the system (no money is ever moved from here), and reconciled leg by leg on the same
bank matching as everything else. Its two cash legs are planning cash rows keyed ``transfer:<reference>``:
each project's own view shows its leg, and the organization view leaves a matched pair out.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, or_, select, text

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo, ModuleCaller
from app.modules.fpna import calc
from app.modules.fpna import policy as pol
from app.modules.fpna.base import register
from app.modules.fpna.contract import Rc4Decision, Rc4MatchInput, Rc4MatchPart
from app.modules.fpna.errors import InvalidTransitionError
from app.modules.fpna.models import FpnaCash, FpnaTransfer
from app.modules.fpna.rc41 import SetupMixin
from app.modules.planhub.actions import close_action
from app.modules.planhub.errors import StaleVersionError
from app.modules.planhub.files import claim_file
from app.modules.planhub.idempotency import Stored
from app.modules.planhub.models import PlanningApprovalBinding, PlanningAudit
from app.modules.workflows.choices import SubjectType

SOURCE = "fpna_transfer"
Money = Annotated[str, StringConstraints(pattern=r"^(0|[1-9][0-9]{0,15})\.[0-9]{2}$")]
Reference = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9 ._/-]{2,99}$")]
Reason = Annotated[str, StringConstraints(min_length=3, max_length=1000, strip_whitespace=True)]
Status = Literal[
    "draft", "submitted", "returned", "rejected", "cancelled", "approved", "recorded", "reversed"
]
Recon = Literal[
    "not_applicable", "not_reconciled", "partially_reconciled", "reconciled", "reversed"
]


class Rc42(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Rc42TransferInput(Rc42):
    destination_project_id: uuid.UUID
    source_account_id: uuid.UUID
    destination_account_id: uuid.UUID
    amount: Money
    currency: Literal["INR"]
    transfer_date: date
    reference: Reference
    reason: Reason
    evidence_id: uuid.UUID | None = None


class Rc42LegMatch(Rc42):
    """One bank match of a transfer leg, linked by stable ids (the leg's cash row, the match, the bank
    row), every status and reversal kept: the leg's full match history, oldest first."""

    match_id: uuid.UUID
    version: int
    status: str
    bank_row_id: uuid.UUID
    bank_txn_date: date | None
    bank_reference: str | None
    amount: str  # the part of this match on the leg
    reversal_of: uuid.UUID | None  # set when this match reverses an earlier one
    reversed_by: uuid.UUID | None  # the reversal that undoes this match (pending or approved)
    approval_id: uuid.UUID | None
    created_by: uuid.UUID | None
    submitted_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class Rc42Leg(Rc42):
    leg: Literal["source", "destination"]
    project_id: uuid.UUID
    bank_account_id: uuid.UUID
    direction: Literal["in", "out"]
    cash_id: uuid.UUID | None
    cash_version: int | None
    amount: str
    matched: str
    remaining: str
    stage: str | None
    matches: list[Rc42LegMatch] = []


class Rc42Transfer(Rc42):
    id: uuid.UUID
    version: int
    source_project_id: uuid.UUID
    destination_project_id: uuid.UUID
    source_account_id: uuid.UUID
    destination_account_id: uuid.UUID
    amount: str
    currency: Literal["INR"]
    transfer_date: date
    reference: str
    reason: str
    evidence_id: uuid.UUID | None
    status: Status
    approval_id: uuid.UUID | None
    reconciliation_status: Recon
    external_reference: str | None
    executed_on: date | None
    created_by: uuid.UUID | None
    approved_by: uuid.UUID | None
    approved_at: datetime | None
    recorded_by: uuid.UUID | None
    recorded_at: datetime | None
    reversed_by: uuid.UUID | None
    reversed_at: datetime | None
    reversal_reason: str | None
    created_at: datetime
    legs: list[Rc42Leg]


class Rc42TransferPage(Rc42):
    items: list[Rc42Transfer]
    next_cursor: str | None


class Rc42Issue(Rc42):
    code: str
    message: str
    blocking: bool


class Rc42Impact(Rc42):
    project_id: uuid.UUID
    direction: Literal["in", "out"]
    bank_account_id: uuid.UUID
    amount: str
    month: str
    period_locked: bool


class Rc42Preview(Rc42):
    valid: bool
    issues: list[Rc42Issue]
    impact: list[Rc42Impact]
    organization_net: str


class Rc42Record(Rc42):
    expected_version: int = Field(ge=1)
    executed_on: date
    external_reference: Reference
    reason: Reason


class Rc42Reverse(Rc42):
    expected_version: int = Field(ge=1)
    reason: Reason


class Rc42ReconcileLeg(Rc42):
    leg: Literal["source", "destination"]
    bank_row_id: uuid.UUID
    bank_version: int = Field(ge=1)
    amount: Money | None = None


class Rc42Reconcile(Rc42):
    legs: Annotated[list[Rc42ReconcileLeg], Field(min_length=1, max_length=2)]
    reason: Reason


class Rc42ProposedMatch(Rc42):
    leg: Literal["source", "destination"]
    project_id: uuid.UUID
    match_id: uuid.UUID
    amount: str


class Rc42Reconciled(Rc42):
    transfer: Rc42Transfer
    matches: list[Rc42ProposedMatch]


class Rc42HistoryItem(Rc42):
    at: datetime
    actor_id: uuid.UUID | None
    action: str
    version: int
    reason: str | None
    detail: dict[str, Any]


class Rc42ComparisonMonth(Rc42):
    month: Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")]
    forecast: Money
    actual: Money
    difference: str


class Rc42Comparison(Rc42):
    forecast_id: uuid.UUID
    as_of: date
    kind: Literal["historical", "rolling"]
    note: str
    months: list[Rc42ComparisonMonth]


class Rc42History(Rc42):
    items: list[Rc42HistoryItem]


def _month(d: date) -> date:
    return date(d.year, d.month, 1)


class TransferMixin(SetupMixin):
    # --- reading ----------------------------------------------------------------------------------

    async def _legs(self, t: FpnaTransfer) -> list[FpnaCash]:
        return list(
            await self.session.scalars(
                select(FpnaCash).where(
                    FpnaCash.obligation_key == f"transfer:{t.reference}",
                    FpnaCash.project_id.in_((t.project_id, t.destination_project_id)),
                )
            )
        )

    def _recon(self, t: FpnaTransfer, legs: list[FpnaCash]) -> str:
        if t.status == "reversed":
            return "reversed"
        if t.status != "recorded" or len(legs) != 2:
            return "not_applicable"
        if all(leg.matched >= leg.amount for leg in legs):
            return "reconciled"
        if any(leg.matched > 0 for leg in legs):
            return "partially_reconciled"
        return "not_reconciled"

    async def _leg_matches(
        self, t: FpnaTransfer, cash_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, list[Rc42LegMatch]]:
        """Every bank match touching the legs, by the leg's cash id (never a date window), with the
        reversal that undoes each one. Bounded: a transfer has two legs and few matches."""
        if not cash_ids:
            return {}
        rows = (
            await self.session.execute(
                text(
                    "SELECT m.id, m.version, m.status, m.bank_row_id, m.reversal_of, m.approval_id,"
                    " m.created_by, m.submitted_by, m.created_at, m.updated_at, p.cash_id, p.amount,"
                    " l.txn_date, l.reference"
                    " FROM fpna_match_parts p"
                    " JOIN fpna_matches m ON m.id = p.match_id AND m.organization_id = p.organization_id"
                    " LEFT JOIN bank_statement_lines l ON l.id = m.bank_row_id"
                    " AND l.organization_id = m.organization_id"
                    " WHERE p.organization_id = :o AND p.cash_id = ANY(:ids)"
                    " ORDER BY m.created_at, m.id LIMIT 200"
                ),
                {"o": t.organization_id, "ids": cash_ids},
            )
        ).all()
        ids = list({r.id for r in rows})
        undone: dict[uuid.UUID, uuid.UUID] = {}
        if ids:
            for r in await self.session.execute(
                text(
                    "SELECT id, reversal_of FROM fpna_matches WHERE organization_id = :o"
                    " AND reversal_of = ANY(:ids) AND status NOT IN ('cancelled', 'rejected')"
                ),
                {"o": t.organization_id, "ids": ids},
            ):
                undone[r.reversal_of] = r.id
        out: dict[uuid.UUID, list[Rc42LegMatch]] = {}
        for r in rows:
            out.setdefault(r.cash_id, []).append(
                Rc42LegMatch(
                    match_id=r.id, version=r.version, status=r.status, bank_row_id=r.bank_row_id,
                    bank_txn_date=r.txn_date, bank_reference=r.reference, amount=calc.text(r.amount),
                    reversal_of=r.reversal_of, reversed_by=undone.get(r.id), approval_id=r.approval_id,
                    created_by=r.created_by, submitted_by=r.submitted_by, created_at=r.created_at,
                    updated_at=r.updated_at,
                )  # fmt: skip
            )
        return out

    async def transfer_dto(self, t: FpnaTransfer) -> Rc42Transfer:
        cash = {c.project_id: c for c in await self._legs(t)}
        matches = await self._leg_matches(t, [c.id for c in cash.values()])
        legs = []
        for name, pid, account, direction in (
            ("source", t.project_id, t.source_account_id, "out"),
            ("destination", t.destination_project_id, t.destination_account_id, "in"),
        ):
            c = cash.get(pid)
            legs.append(
                Rc42Leg(
                    leg=name,
                    project_id=pid,
                    bank_account_id=account,
                    direction=direction,
                    cash_id=c.id if c else None,
                    cash_version=c.version if c else None,
                    amount=calc.text(c.amount if c else t.amount),
                    matched=calc.text(c.matched if c else Decimal(0)),
                    remaining=calc.text(c.remaining if c else t.amount),
                    stage=c.stage if c else None,
                    matches=matches.get(c.id, []) if c else [],
                )  # fmt: skip
            )
        return Rc42Transfer(
            id=t.id, version=t.version, source_project_id=t.project_id,
            destination_project_id=t.destination_project_id, source_account_id=t.source_account_id,
            destination_account_id=t.destination_account_id, amount=calc.text(t.amount), currency="INR",
            transfer_date=t.transfer_date, reference=t.reference, reason=t.reason,
            evidence_id=t.evidence_id, status=t.status,
            approval_id=t.approval_id, reconciliation_status=self._recon(t, list(cash.values())),
            external_reference=t.external_reference, executed_on=t.executed_on, created_by=t.created_by,
            approved_by=t.approved_by, approved_at=t.approved_at, recorded_by=t.recorded_by,
            recorded_at=t.recorded_at, reversed_by=t.reversed_by, reversed_at=t.reversed_at,
            reversal_reason=t.reversal_reason, created_at=t.created_at, legs=legs,
        )  # fmt: skip

    async def _xfer(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID, *, lock: bool = False
    ) -> FpnaTransfer:
        stmt = select(FpnaTransfer).where(
            FpnaTransfer.id == id,
            FpnaTransfer.organization_id == caller.organization_id,
            or_(
                FpnaTransfer.project_id == project_id,
                FpnaTransfer.destination_project_id == project_id,
            ),
        )
        row = await self.session.scalar(stmt.with_for_update() if lock else stmt)
        if row is None:
            raise NotFoundError("Transfer not found.")
        return row

    async def rc42_list_transfers(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        direction: str,
        status: str | None,
        cursor: str | None,
        limit: int,
    ) -> Rc42TransferPage:
        await self.project(caller, project_id)
        stmt = select(FpnaTransfer).where(FpnaTransfer.organization_id == caller.organization_id)
        if direction == "outgoing":
            stmt = stmt.where(FpnaTransfer.project_id == project_id)
        elif direction == "incoming":
            stmt = stmt.where(FpnaTransfer.destination_project_id == project_id)
        else:
            stmt = stmt.where(
                or_(
                    FpnaTransfer.project_id == project_id,
                    FpnaTransfer.destination_project_id == project_id,
                )
            )
        if status:
            stmt = stmt.where(FpnaTransfer.status == status)
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaTransfer.created_at, FpnaTransfer.id, cursor, limit)
            )
        )
        return Rc42TransferPage(
            items=[await self.transfer_dto(r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def rc42_get_transfer(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc42Transfer:
        await self.project(caller, project_id)
        return await self.transfer_dto(await self._xfer(caller, project_id, id))

    async def rc42_transfer_history(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc42History:
        await self.project(caller, project_id)
        t = await self._xfer(caller, project_id, id)
        rows = await self.session.scalars(
            select(PlanningAudit)
            .where(
                PlanningAudit.organization_id == caller.organization_id,
                PlanningAudit.source_id == t.id,
            )
            .order_by(PlanningAudit.occurred_at, PlanningAudit.id)
            .limit(500)
        )
        return Rc42History(
            items=[
                Rc42HistoryItem(
                    at=r.occurred_at,
                    actor_id=r.actor_id,
                    action=r.action,
                    version=r.source_version,
                    reason=r.reason,
                    detail=r.detail,
                )  # fmt: skip
                for r in rows
            ]
        )

    # --- forecast against what really came in ----------------------------------------------------------

    async def rc42_compare_forecast(
        self, caller: ModuleCaller, project_id: uuid.UUID, forecast_id: uuid.UUID
    ) -> Rc42Comparison:
        """Customer collections a forecast expected, month by month, beside the payments really recorded
        in those months. The forecast is never changed by it; a historical cutoff is compared with what
        happened afterwards, a rolling one only with the months that are over."""
        from app.modules.forecast.interface import is_rolling

        await self.project(caller, project_id)
        org = caller.organization_id
        f = (
            await self.session.execute(
                text(
                    "SELECT f.as_of, f.computed_at, p.timezone FROM cashflow_forecasts f"
                    " JOIN projects p ON p.id = f.project_id WHERE f.id = :f AND f.project_id = :p"
                    " AND f.organization_id = :o"
                ),
                {"f": forecast_id, "p": project_id, "o": org},
            )
        ).first()
        if f is None:
            raise NotFoundError("Forecast not found.")
        today = await self.session.scalar(
            text("SELECT (now() AT TIME ZONE :z)::date"), {"z": f.timezone}
        )
        rolling = is_rolling(f.as_of, f.computed_at, f.timezone)
        expected = {
            r.m: r.total
            for r in await self.session.execute(
                text(
                    "SELECT to_char(date_trunc('month', coalesce(expected_on, contract_due_on, actual_on)), 'YYYY-MM') AS m,"
                    " sum(amount) AS total FROM forecast_entries WHERE forecast_id = :f AND direction = 'in'"
                    " AND stage IN ('booking', 'aos', 'clp', 'other_receipts')"
                    " AND coalesce(expected_on, contract_due_on, actual_on) IS NOT NULL GROUP BY 1"
                ),
                {"f": forecast_id},
            )
        }
        actual = {
            r.m: r.total
            for r in await self.session.execute(
                text(
                    "SELECT to_char(date_trunc('month', received_on), 'YYYY-MM') AS m, sum(amount) AS total"
                    " FROM payments WHERE project_id = :p AND organization_id = :o AND status = 'recorded'"
                    " AND received_on >= :a GROUP BY 1"
                ),
                {"p": project_id, "o": org, "a": f.as_of.replace(day=1)},
            )
        }
        months = sorted(expected.keys() | actual.keys())
        if rolling:  # only the months that are over can be compared with what came in
            months = [m for m in months if m < f"{today.year:04d}-{today.month:02d}"]
        return Rc42Comparison(
            forecast_id=forecast_id,
            as_of=f.as_of,
            kind="rolling" if rolling else "historical",
            note=(
                "Actual collections are the payments recorded from the forecast's own month on."
                if not rolling
                else "A rolling forecast is compared only for months that are over."
            ),
            months=[
                Rc42ComparisonMonth(
                    month=m,
                    forecast=calc.text(Decimal(expected.get(m, 0))),
                    actual=calc.text(Decimal(actual.get(m, 0))),
                    difference=calc.text(Decimal(actual.get(m, 0)) - Decimal(expected.get(m, 0))),
                )
                for m in months
            ],
        )

    # --- checks -----------------------------------------------------------------------------------

    async def _locked(self, pid: uuid.UUID, d: date) -> bool:
        from app.modules.fpna.models import FpnaPeriodLock

        return (
            await self.session.scalar(
                select(FpnaPeriodLock.id).where(
                    FpnaPeriodLock.project_id == pid,
                    FpnaPeriodLock.month == _month(d),
                    FpnaPeriodLock.locked.is_(True),
                )
            )
        ) is not None

    async def _issues(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        data: Rc42TransferInput,
        *,
        self_id: uuid.UUID | None = None,
    ) -> list[Rc42Issue]:
        org = caller.organization_id
        out: list[Rc42Issue] = []

        def bad(code: str, message: str) -> None:
            out.append(Rc42Issue(code=code, message=message, blocking=True))

        if data.destination_project_id == project_id:
            bad("same_project", "A transfer goes between two different projects.")
        dest = await self.session.scalar(
            text("SELECT 1 FROM projects WHERE id = :p AND organization_id = :o"),
            {"p": data.destination_project_id, "o": org},
        )
        if dest is None:
            bad("destination_unknown", "The destination project is not in this organization.")
        for pid, account, label in (
            (project_id, data.source_account_id, "source"),
            (data.destination_project_id, data.destination_account_id, "destination"),
        ):
            ok = await self.session.scalar(
                text(
                    "SELECT 1 FROM bank_accounts WHERE id = :a AND project_id = :p AND organization_id = :o AND is_active"
                ),
                {"a": account, "p": pid, "o": org},
            )
            if ok is None:
                bad(
                    f"{label}_account",
                    f"The {label} bank account is not an active account of that project.",
                )
        if calc.dec(data.amount) <= 0:
            bad("amount", "The amount must be above zero.")
        clash = select(FpnaTransfer.id).where(
            FpnaTransfer.organization_id == org,
            func.lower(FpnaTransfer.reference) == data.reference.lower(),
        )
        if self_id is not None:
            clash = clash.where(FpnaTransfer.id != self_id)
        if await self.session.scalar(clash) is not None:
            bad("duplicate_reference", "A transfer with that reference already exists.")
        for pid in (project_id, data.destination_project_id):
            if await self._locked(pid, data.transfer_date):
                out.append(
                    Rc42Issue(
                        code="locked_period",
                        message=f"{calc.month_key(_month(data.transfer_date))} is closed for a project of this transfer.",
                        blocking=True,
                    )
                )
        return out

    # --- preview and create -----------------------------------------------------------------------

    async def rc42_preview_transfer(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc42TransferInput
    ) -> Rc42Preview:
        await self.project(caller, project_id)
        issues = await self._issues(caller, project_id, body)
        month = calc.month_key(_month(body.transfer_date))
        impact = [
            Rc42Impact(
                project_id=pid,
                direction=d,
                bank_account_id=acc,
                amount=body.amount,
                month=month,
                period_locked=await self._locked(pid, body.transfer_date),
            )  # fmt: skip
            for pid, d, acc in (
                (project_id, "out", body.source_account_id),
                (body.destination_project_id, "in", body.destination_account_id),
            )
        ]
        return Rc42Preview(
            valid=not any(i.blocking for i in issues), issues=issues, impact=impact,
            organization_net="0.00",
        )  # fmt: skip

    async def rc42_create_transfer(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc42TransferInput, key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc42Transfer]:
            issues = await self._issues(caller, project_id, body)
            first = next((i for i in issues if i.blocking), None)
            if first is not None:
                if first.code == "locked_period":
                    from app.core.errors import LockedPeriodError

                    raise LockedPeriodError(first.message)
                if first.code == "duplicate_reference":
                    raise ConflictError(first.message)
                raise UnprocessableError(first.message)
            row = FpnaTransfer(
                organization_id=caller.organization_id, project_id=project_id,
                destination_project_id=body.destination_project_id,
                source_account_id=body.source_account_id,
                destination_account_id=body.destination_account_id, amount=calc.dec(body.amount),
                currency="INR", transfer_date=body.transfer_date, reference=body.reference,
                reason=body.reason, evidence_id=body.evidence_id, created_by=caller.context.actor_id,
            )  # fmt: skip
            self.session.add(row)
            await self.session.flush()
            if body.evidence_id is not None:
                await claim_file(
                    self.session, caller.organization_id, project_id, body.evidence_id,
                    ("transfer_evidence",), resource_type=SOURCE, resource_id=row.id,
                )  # fmt: skip
            self.audit(
                caller,
                project_id,
                SOURCE,
                row.id,
                row.version,
                "created",
                body.reason,
                [("amount", None, body.amount)],
            )
            return 201, await self.transfer_dto(row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.transfer.create", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    # --- the lifecycle ----------------------------------------------------------------------------

    async def rc42_act_transfer(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc4Decision,
        key: str,
    ) -> Stored:
        await self.project(caller, project_id)
        needed = (
            "fpna_fundtransfer:create"
            if body.action in ("submit", "cancel")
            else "fpna_fundtransfer:act"
        )
        if body.action == "activate" or not caller.can(needed):
            raise ForbiddenError

        async def work() -> tuple[int, Rc42Transfer]:
            row = await self._xfer(caller, project_id, id, lock=True)
            if row.project_id != project_id:
                raise ForbiddenError("A transfer is decided from its source project.")
            if body.action in ("submit", "approve"):
                for pid in (row.project_id, row.destination_project_id):
                    await self.assert_open(pid, [row.transfer_date])

            async def months(r: FpnaTransfer) -> list[date]:
                return [r.transfer_date]

            await self.act(
                caller, project_id, row, body, source_type=SOURCE, subject=SubjectType.FPNA_TRANSFER,
                action_kind="fpna_transfer_review", reference=f"Transfer {row.reference}"[:160],
                needs_activation=False, locked_months=months,
                policy=pol.for_transfer(row) if body.action == "submit" else None,
            )  # fmt: skip
            return 200, await self.transfer_dto(row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.transfer.act.{id}", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc42_record_transfer(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID, body: Rc42Record, key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc42Transfer]:
            row = await self._xfer(caller, project_id, id, lock=True)
            if row.version != body.expected_version:
                raise StaleVersionError
            if row.status != "approved":
                raise InvalidTransitionError(f"A {row.status} transfer cannot be recorded.")
            for pid in (row.project_id, row.destination_project_id):
                await self.assert_open(pid, [row.transfer_date, body.executed_on])
            legs = await self._legs(row)
            if len(legs) != 2:
                raise ConflictError("The transfer's cash legs are missing.")
            for leg in legs:
                leg.stage, leg.due_on, leg.forecast_on = (
                    "recorded",
                    body.executed_on,
                    body.executed_on,
                )
                leg.bank_ref, leg.version = body.external_reference, leg.version + 1
            before = row.status
            row.status, row.executed_on = "recorded", body.executed_on
            row.external_reference = body.external_reference
            row.recorded_by, row.recorded_at = caller.context.actor_id, func.now()
            row.version += 1
            await self.session.flush()
            await self.session.refresh(row)
            self.audit(
                caller,
                project_id,
                SOURCE,
                row.id,
                row.version,
                "recorded",
                body.reason,
                [
                    ("status", before, "recorded"),
                    ("external_reference", None, body.external_reference),
                ],
            )
            return 200, await self.transfer_dto(row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.transfer.record.{id}", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc42_reverse_transfer(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc42Reverse,
        key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc42Transfer]:
            row = await self._xfer(caller, project_id, id, lock=True)
            if row.version != body.expected_version:
                raise StaleVersionError
            if row.status not in ("approved", "recorded"):
                raise InvalidTransitionError(f"A {row.status} transfer cannot be reversed.")
            if (
                row.recorded_by == caller.context.actor_id
                or row.created_by == caller.context.actor_id
            ):
                raise ForbiddenError("Someone else must reverse a transfer you made or recorded.")
            for pid in (row.project_id, row.destination_project_id):
                await self.assert_open(
                    pid, [row.transfer_date, row.executed_on or row.transfer_date]
                )
            legs = await self._legs(row)
            if any(leg.matched > 0 for leg in legs):
                raise ConflictError(
                    "A leg is already matched to a bank row; reverse those matches first."
                )
            for leg in legs:
                leg.stage, leg.remaining, leg.version = "reversed", Decimal(0), leg.version + 1
            before = row.status
            row.status = "reversed"
            row.reversed_by, row.reversed_at, row.reversal_reason = (
                caller.context.actor_id,
                func.now(),
                body.reason,
            )
            row.version += 1
            await self.session.flush()
            await self.session.refresh(row)
            self.audit(
                caller,
                project_id,
                SOURCE,
                row.id,
                row.version,
                "reversed",
                body.reason,
                [("status", before, "reversed")],
            )
            return 200, await self.transfer_dto(row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.transfer.reverse.{id}", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc42_reconcile_transfer(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc42Reconcile,
        key: str,
    ) -> Stored:
        await self.project(caller, project_id)
        if not caller.can("fpna_bank:match"):
            raise ForbiddenError

        async def work() -> tuple[int, Rc42Reconciled]:
            row = await self._xfer(caller, project_id, id, lock=True)
            if row.status != "recorded":
                raise InvalidTransitionError("Only a recorded transfer can be reconciled.")
            if len({leg.leg for leg in body.legs}) != len(body.legs):
                raise UnprocessableError("Name each leg once.")
            cash = {c.project_id: c for c in await self._legs(row)}
            made: list[Rc42ProposedMatch] = []
            for item in body.legs:
                pid, account = (
                    (row.project_id, row.source_account_id)
                    if item.leg == "source"
                    else (row.destination_project_id, row.destination_account_id)
                )
                leg = cash.get(pid)
                if leg is None:
                    raise ConflictError("The transfer's cash legs are missing.")
                line = await self._bank_line(caller.organization_id, pid, item.bank_row_id)
                if line.bank_account_id != account:
                    raise UnprocessableError(
                        f"That bank row is not on the {item.leg} account of this transfer."
                    )
                amount = calc.dec(item.amount) if item.amount else leg.remaining
                data = Rc4MatchInput(
                    bank_row_id=item.bank_row_id, bank_version=item.bank_version, reason=body.reason,
                    allocations=[Rc4MatchPart(cash_id=leg.id, version=leg.version, amount=calc.text(amount))],
                )  # fmt: skip
                m = await self.propose_match_row(caller, pid, data)
                made.append(
                    Rc42ProposedMatch(
                        leg=item.leg, project_id=pid, match_id=m.id, amount=calc.text(amount)
                    )
                )
            self.audit(
                caller,
                project_id,
                SOURCE,
                row.id,
                row.version,
                "reconcile_proposed",
                body.reason,
                [("matches", None, len(made))],
            )
            return 201, Rc42Reconciled(transfer=await self.transfer_dto(row), matches=made)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.transfer.reconcile.{id}", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip


async def _apply_transfer(
    session: Any,
    auth: AuthContext,
    client: ClientInfo,
    binding: PlanningApprovalBinding,
    outcome: str,
    comment: str | None,
) -> None:
    t = await session.get(FpnaTransfer, binding.source_id, with_for_update=True)
    if t is None or t.version != binding.source_version:
        return
    svc = TransferMixin(session)
    before = t.status
    if outcome == "approved":
        for pid in (t.project_id, t.destination_project_id):  # still open, under the lock
            await svc.assert_open(pid, [t.transfer_date])
        have = await svc._legs(t)
        if have:
            raise ConflictError("The transfer is already posted.")
        for pid, direction in ((t.project_id, "out"), (t.destination_project_id, "in")):
            src = {
                "module": "fpna", "entity_type": "transfer", "entity_id": str(t.id),
                "project_id": str(pid), "version": t.version + 1, "reference": t.reference[:500],
                "hint": "internal_transfer",
            }  # fmt: skip
            session.add(
                FpnaCash(
                    organization_id=t.organization_id,
                    project_id=pid,
                    obligation_key=f"transfer:{t.reference}",
                    source=src,
                    direction=direction,
                    class_="operating",
                    stage="committed",
                    amount=t.amount,
                    remaining=t.amount,
                    due_on=t.transfer_date,
                    forecast_on=t.transfer_date,
                    digest=calc.digest([t.reference, str(t.amount), direction]),
                )
            )
        t.status, t.approved_by = "approved", auth.actor_id
        t.approved_at = datetime.now(__import__("datetime").UTC)
    else:
        t.status = outcome
    t.version += 1
    await session.flush()
    svc.write_audit(
        auth,
        client,
        t.project_id,
        SOURCE,
        t.id,
        t.version,
        outcome,
        comment,
        [("status", before, t.status)],
    )
    await close_action(
        session, organization_id=t.organization_id, project_id=t.project_id,
        kind="fpna_transfer_review", source_id=t.id, actor_id=auth.actor_id,
    )  # fmt: skip


register(SOURCE, _apply_transfer)
__all__ = ["TransferMixin"]
