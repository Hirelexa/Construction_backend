"""Company debt (S13-S14): facilities, their schedules and the draws, repayments, prepayments, fees and
reversals recorded against them.

Company debt is kept apart from customer loans: a sanction is permission to borrow and is never a
receipt. Money moves only when a recorded event is independently approved, and the bank clearance of that
event goes through the one matching service (``svc_bank``), once.
"""

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text

from app.core.errors import NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo, ModuleCaller
from app.modules.fpna import calc
from app.modules.fpna import policy as pol
from app.modules.fpna.base import Stored, register
from app.modules.fpna.contract import (
    Rc4Decision,
    Rc4Facility,
    Rc4FacilityInput,
    Rc4FacilityPage,
    Rc4Instalment,
    Rc4LoanEvent,
    Rc4LoanEventInput,
    Rc4LoanEventPage,
    Rc4Schedule,
    Rc4Simulation,
)
from app.modules.fpna.errors import (
    DuplicateSourceError,
    FeedUnavailableError,
    InvalidTransitionError,
    OverAllocatedError,
    PolicyMissingError,
)
from app.modules.fpna.models import FpnaCash, FpnaDebtEvent, FpnaFacility
from app.modules.fpna.svc_budget import allowed_actions
from app.modules.fpna.svc_move import MoveMixin
from app.modules.planhub.actions import close_action
from app.modules.planhub.errors import StaleVersionError
from app.modules.planhub.files import claim_file
from app.modules.planhub.models import PlanningApprovalBinding
from app.modules.workflows.choices import SubjectType

FACILITY = "fpna_facility"
EVENT = "fpna_debt_event"
ASSUMPTIONS = [
    "Monthly rate is the annual rate divided by 12.",
    "The term includes the moratorium; the first due date anchors the monthly dates, clamped to the month end.",
    "Draws are treated as paid out before the first due date: no broken-period interest is invented.",
    "A lender's contractual schedule, once entered, takes precedence over this one.",
]


def _row(r: calc.Row, settled: Decimal = Decimal(0)) -> Rc4Instalment:
    return Rc4Instalment(
        sequence=r.sequence, due_on=r.due_on, opening=calc.text(r.opening), principal=calc.text(r.principal),
        interest=calc.text(r.interest), fees=calc.text(r.fees), capitalized=calc.text(r.capitalized),
        closing=calc.text(r.closing), due=calc.text(r.due), settled=calc.text(settled),
    )  # fmt: skip


def _rows_from_json(rows: list[dict[str, Any]]) -> list[calc.Row]:
    return [
        calc.Row(
            int(x["sequence"]),
            date.fromisoformat(x["due_on"]),
            calc.dec(x["opening"]),
            calc.dec(x["principal"]),
            calc.dec(x["interest"]),
            calc.dec(x["fees"]),
            calc.dec(x["capitalized"]),
            calc.dec(x["closing"]),
        )
        for x in rows
    ]


def _rows_to_json(rows: list[calc.Row]) -> list[dict[str, Any]]:
    return [
        {
            "sequence": r.sequence,
            "due_on": r.due_on.isoformat(),
            "opening": calc.text(r.opening),
            "principal": calc.text(r.principal),
            "interest": calc.text(r.interest),
            "fees": calc.text(r.fees),
            "capitalized": calc.text(r.capitalized),
            "closing": calc.text(r.closing),
        }
        for r in rows
    ]


class DebtMixin(MoveMixin):
    # --- terms and schedule -----------------------------------------------------------------------

    async def _lender(self, caller: ModuleCaller, lender_id: uuid.UUID) -> None:
        found = await self.session.scalar(
            text("SELECT 1 FROM fpna_lenders WHERE id = :i AND organization_id = :o AND active"),
            {"i": lender_id, "o": caller.organization_id},
        )
        if found is None:
            raise UnprocessableError("The lender is not one of this organization's lenders.")

    def _build(self, terms: Rc4FacilityInput, principal: Decimal) -> list[calc.Row]:
        try:
            if terms.method == "custom":
                return calc.validate_custom(
                    [x.model_dump(mode="json") for x in terms.schedule or []], principal
                )
            if terms.schedule:
                raise PolicyMissingError("Lender rows are accepted only for a custom schedule.")
            return calc.schedule(
                principal, calc.dec(terms.annual_rate), terms.term_months, terms.first_due, terms.method,
                terms.moratorium_months, terms.interest_treatment, calc.dec(terms.fees),
            )  # fmt: skip
        except calc.ScheduleError as exc:
            raise PolicyMissingError(str(exc)) from exc

    def _check_terms(self, terms: Rc4FacilityInput) -> None:
        if calc.dec(terms.sanctioned) <= 0:
            raise UnprocessableError("The sanctioned amount must be positive.")
        if terms.moratorium_months >= terms.term_months:
            raise UnprocessableError("The term must be longer than the moratorium.")
        if calc.dec(terms.annual_rate) > 1:
            raise UnprocessableError("The annual rate is a fraction (0.10 is ten percent).")

    async def rc4_simulate_debt(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc4Simulation, idempotency_key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Schedule]:
            self._check_terms(body.terms)
            drawn = sum((calc.dec(d.amount) for d in body.draws), Decimal(0)) or calc.dec(
                body.terms.sanctioned
            )
            if drawn > calc.dec(body.terms.sanctioned):
                raise OverAllocatedError("The draws are more than the sanction.")
            if any(d.on > body.terms.first_due for d in body.draws):
                raise PolicyMissingError(
                    "A draw after the first due date needs a broken-period convention the lender must supply."
                )
            rows = self._build(body.terms, drawn)
            return 200, self._schedule_dto(None, "indicative", rows, {})

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.debt.simulate", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    def _schedule_dto(
        self,
        facility_id: uuid.UUID | None,
        basis: str,
        rows: list[calc.Row],
        settled: dict[int, Decimal],
    ) -> Rc4Schedule:
        return Rc4Schedule(
            facility_id=facility_id, basis=basis,
            rows=[_row(r, settled.get(r.sequence, Decimal(0))) for r in rows],
            total_principal=calc.text(sum((r.principal for r in rows), Decimal(0))),
            total_interest=calc.text(sum((r.interest for r in rows), Decimal(0))),
            total_fees=calc.text(sum((r.fees for r in rows), Decimal(0))),
            assumptions=ASSUMPTIONS if basis == "indicative" else ASSUMPTIONS[:2],
        )  # fmt: skip

    # --- facilities -------------------------------------------------------------------------------

    async def _facility(
        self, caller: ModuleCaller, project_id: uuid.UUID, fid: uuid.UUID, *, lock: bool = False
    ) -> FpnaFacility:
        stmt = select(FpnaFacility).where(
            FpnaFacility.id == fid,
            FpnaFacility.project_id == project_id,
            FpnaFacility.organization_id == caller.organization_id,
        )
        row = await self.session.scalar(stmt.with_for_update() if lock else stmt)
        if row is None:
            raise NotFoundError("Facility not found.")
        return row

    async def _events(self, facility_id: uuid.UUID, *, applied: bool = True) -> list[FpnaDebtEvent]:
        stmt = select(FpnaDebtEvent).where(FpnaDebtEvent.facility_id == facility_id)
        if applied:
            stmt = stmt.where(FpnaDebtEvent.status == "approved")
        return list(
            await self.session.scalars(
                stmt.order_by(FpnaDebtEvent.event_on, FpnaDebtEvent.created_at, FpnaDebtEvent.id)
            )
        )

    async def balances(self, facility: FpnaFacility) -> dict[str, Decimal]:
        """Drawn, repaid and outstanding from the approved events (a reversal undoes its original)."""
        events = await self._events(facility.id)
        reversed_ids = {e.reverses_id for e in events if e.reverses_id}
        drawn = repaid = capitalized = Decimal(0)
        interest_paid = Decimal(0)
        for e in events:
            if e.kind == "reversal" or e.id in reversed_ids:
                continue
            if e.kind == "draw":
                drawn += e.principal
            elif e.kind in ("repayment", "prepayment"):
                repaid += e.principal
                interest_paid += e.interest
        rows = _rows_from_json(facility.schedule or [])
        today = await self.today(facility.organization_id, facility.project_id)
        capitalized = sum((r.capitalized for r in rows if r.due_on <= today), Decimal(0))
        due_interest = sum((r.interest for r in rows if r.due_on <= today), Decimal(0))
        return {
            "drawn": drawn, "undrawn": facility.sanctioned - drawn,
            "outstanding": max(Decimal(0), drawn + (capitalized if drawn else Decimal(0)) - repaid),
            "accrued_interest": max(Decimal(0), due_interest - interest_paid) if drawn else Decimal(0),
        }  # fmt: skip

    async def facility_dto(self, caller: ModuleCaller, f: FpnaFacility) -> Rc4Facility:
        b = await self.balances(f)
        return Rc4Facility(
            id=f.id, project_id=f.project_id, version=f.version, status=f.status,
            approval_id=f.approval_id,
            terms=Rc4FacilityInput(
                lender_id=f.lender_id, reference=f.reference, purpose=f.purpose, sanctioned=calc.text(f.sanctioned), currency="INR",
                annual_rate=format(f.annual_rate, "f"), term_months=f.term_months, first_due=f.first_due,
                method=f.method, moratorium_months=f.moratorium_months, interest_treatment=f.interest_treatment,
                fees=calc.text(f.fees),
                schedule=[_row(r) for r in _rows_from_json(f.schedule or [])] if f.method == "custom" else None,
            ),
            drawn=calc.text(b["drawn"]), undrawn=calc.text(b["undrawn"]), principal_outstanding=calc.text(b["outstanding"]),
            accrued_interest=calc.text(b["accrued_interest"]), actions=allowed_actions(f.status, caller.can("fpna_debt:act"), submitted_by=f.submitted_by, actor=caller.context.actor_id),
        )  # fmt: skip

    async def rc4_create_facility(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        body: Rc4FacilityInput,
        idempotency_key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Facility]:
            self._check_terms(body)
            await self._lender(caller, body.lender_id)
            rows = self._build(
                body, calc.dec(body.sanctioned)
            )  # a complete proposed schedule before any sanction
            taken = await self.session.scalar(
                select(FpnaFacility.id)
                .where(
                    FpnaFacility.project_id == project_id, FpnaFacility.reference == body.reference
                )
                .limit(1)
            )
            if taken is not None:
                raise DuplicateSourceError("A facility with that reference already exists.")
            f = FpnaFacility(
                organization_id=caller.organization_id, project_id=project_id, lender_id=body.lender_id, reference=body.reference,
                purpose=body.purpose, sanctioned=calc.dec(body.sanctioned), annual_rate=calc.dec(body.annual_rate),
                term_months=body.term_months, first_due=body.first_due, method=body.method,
                moratorium_months=body.moratorium_months, interest_treatment=body.interest_treatment,
                fees=calc.dec(body.fees), schedule=_rows_to_json(rows), schedule_history=[], created_by=caller.context.actor_id,
            )  # fmt: skip
            self.session.add(f)
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                FACILITY,
                f.id,
                f.version,
                "created",
                None,
                [("sanctioned", None, calc.text(f.sanctioned)), ("method", None, f.method)],
            )
            return 201, await self.facility_dto(caller, f)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.facility.create", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc4_get_facility(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc4Facility:
        await self.project(caller, project_id)
        return await self.facility_dto(caller, await self._facility(caller, project_id, id))

    async def rc4_list_facilities(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4FacilityPage:
        await self.project(caller, project_id)
        stmt = select(FpnaFacility).where(
            FpnaFacility.project_id == project_id,
            FpnaFacility.organization_id == caller.organization_id,
        )
        if status:
            stmt = stmt.where(FpnaFacility.status == status)
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaFacility.created_at, FpnaFacility.id, cursor, limit)
            )
        )
        return Rc4FacilityPage(
            items=[await self.facility_dto(caller, r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def rc4_act_facility(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc4Decision,
        idempotency_key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4Facility]:
            row = await self._facility(caller, project_id, id, lock=True)
            await self.act(
                caller, project_id, row, body, source_type=FACILITY, subject=SubjectType.FPNA_FACILITY,
                action_kind="fpna_facility_review", reference=f"Facility {row.reference}"[:160], needs_activation=True,
                policy=pol.for_facility(row) if body.action == "submit" else None,
            )  # fmt: skip
            return 200, await self.facility_dto(caller, row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.facility.act.{id}", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc4_get_schedule(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID, *, as_of: date
    ) -> Rc4Schedule:
        await self.project(caller, project_id)
        f = await self._facility(caller, project_id, id)
        rows = _rows_from_json(f.schedule or [])
        events = [
            e
            for e in await self._events(f.id)
            if e.event_on <= as_of and e.kind in ("repayment", "prepayment")
        ]
        reversed_ids = {e.reverses_id for e in await self._events(f.id) if e.reverses_id}
        pool = sum(
            (e.principal + e.interest + e.fees for e in events if e.id not in reversed_ids),
            Decimal(0),
        )
        settled: dict[int, Decimal] = {}
        for r in rows:  # money paid is applied to the earliest instalments first
            take = min(pool, r.due)
            settled[r.sequence] = take
            pool -= take
        basis = (
            "actual"
            if events
            else (
                "contractual"
                if f.status in ("approved", "active") or f.method == "custom"
                else "indicative"
            )
        )
        return self._schedule_dto(f.id, basis, rows, settled)

    # --- events -----------------------------------------------------------------------------------

    async def _event(
        self, caller: ModuleCaller, project_id: uuid.UUID, eid: uuid.UUID, *, lock: bool = False
    ) -> FpnaDebtEvent:
        stmt = select(FpnaDebtEvent).where(
            FpnaDebtEvent.id == eid,
            FpnaDebtEvent.project_id == project_id,
            FpnaDebtEvent.organization_id == caller.organization_id,
        )
        row = await self.session.scalar(stmt.with_for_update() if lock else stmt)
        if row is None:
            raise NotFoundError("Debt event not found.")
        return row

    def event_dto(self, caller: ModuleCaller, e: FpnaDebtEvent) -> Rc4LoanEvent:
        return Rc4LoanEvent(
            id=e.id, project_id=e.project_id, version=e.version, status=e.status,
            approval_id=e.approval_id, facility_id=e.facility_id,
            data=Rc4LoanEventInput(
                expected_version=1, kind=e.kind, on=e.event_on, principal=calc.text(e.principal), interest=calc.text(e.interest),
                fees=calc.text(e.fees), reference=e.reference, evidence_id=e.evidence_id, reverses_id=e.reverses_id, reason=e.reason,
            ),
            cash_id=e.cash_id, actions=[a for a in allowed_actions(e.status, caller.can("fpna_debt:act"), submitted_by=e.submitted_by, actor=caller.context.actor_id) if a != "activate"],
        )  # fmt: skip

    async def _check_event(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        f: FpnaFacility,
        data: Rc4LoanEventInput,
        *,
        self_id: uuid.UUID | None = None,
    ) -> None:
        if f.status != "active":
            raise InvalidTransitionError("Only an active facility takes draws and repayments.")
        principal, interest, fees = (
            calc.dec(data.principal),
            calc.dec(data.interest),
            calc.dec(data.fees),
        )
        await self.assert_open(project_id, [data.on])
        b = await self.balances(f)
        if data.kind == "draw":
            if principal <= 0 or interest != 0 or fees != 0:
                raise UnprocessableError("A draw is principal only.")
            if principal > b["undrawn"]:
                raise OverAllocatedError(
                    f"Only {calc.text(b['undrawn'])} of the sanction is undrawn."
                )
        elif data.kind in ("repayment", "prepayment"):
            if principal + interest + fees <= 0:
                raise UnprocessableError("A repayment moves some amount.")
            if principal > b["outstanding"]:
                raise OverAllocatedError(f"Only {calc.text(b['outstanding'])} is outstanding.")
            if data.kind == "prepayment" and principal <= 0:
                raise UnprocessableError("A prepayment reduces the principal.")
        elif data.kind == "fee":
            if fees <= 0 or principal != 0 or interest != 0:
                raise UnprocessableError("A fee event is a fee only.")
        elif data.kind == "reversal":
            if data.reverses_id is None:
                raise UnprocessableError("A reversal names the event it reverses.")
            orig = await self.session.scalar(
                select(FpnaDebtEvent).where(
                    FpnaDebtEvent.id == data.reverses_id, FpnaDebtEvent.facility_id == f.id
                )
            )
            if orig is None or orig.status != "approved" or orig.kind == "reversal":
                raise InvalidTransitionError(
                    "Only an approved event of this facility can be reversed."
                )
            if (orig.principal, orig.interest, orig.fees) != (principal, interest, fees):
                raise UnprocessableError("A reversal restores exactly the amounts of the original.")
            taken = await self.session.scalar(
                select(FpnaDebtEvent.id)
                .where(
                    FpnaDebtEvent.reverses_id == orig.id,
                    FpnaDebtEvent.status.notin_(("cancelled", "rejected")),
                    FpnaDebtEvent.id != (self_id or uuid.UUID(int=0)),
                )
                .limit(1)
            )
            if taken is not None:
                raise DuplicateSourceError("That event already has a reversal.")
        if data.kind != "reversal" and data.reverses_id is not None:
            raise UnprocessableError("Only a reversal names an original.")
        file = await self.session.execute(
            text(
                "SELECT purpose, scan_status FROM planning_files WHERE id = :i AND project_id = :p AND organization_id = :o"
            ),
            {"i": data.evidence_id, "p": project_id, "o": caller.organization_id},
        )
        f_row = file.first()
        if f_row is None or f_row.purpose not in (
            "debt_evidence",
            "settlement_evidence",
            "payment_proof",
        ):
            raise FeedUnavailableError(
                "Evidence for company debt must be a scanned debt_evidence file (or, for older records, a settlement statement)."
            )
        if f_row.scan_status != "clean":
            raise UnprocessableError("The evidence has not passed the file scan.")

    async def rc4_create_debt_event(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc4LoanEventInput,
        idempotency_key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4LoanEvent]:
            f = await self._facility(caller, project_id, id, lock=True)
            if f.version != body.expected_version:
                raise StaleVersionError
            await self._check_event(caller, project_id, f, body)
            e = FpnaDebtEvent(
                organization_id=caller.organization_id, project_id=project_id, facility_id=f.id, kind=body.kind,
                event_on=body.on, principal=calc.dec(body.principal), interest=calc.dec(body.interest), fees=calc.dec(body.fees),
                reference=body.reference, evidence_id=body.evidence_id, reverses_id=body.reverses_id, reason=body.reason,
                created_by=caller.context.actor_id,
            )  # fmt: skip
            self.session.add(e)
            await self.session.flush()
            await claim_file(
                self.session,
                caller.organization_id,
                project_id,
                body.evidence_id,
                ("debt_evidence", "settlement_evidence", "payment_proof"),
                resource_type=EVENT,
                resource_id=e.id,
            )
            self.audit(
                caller,
                project_id,
                EVENT,
                e.id,
                e.version,
                "recorded",
                body.reason,
                [("kind", None, e.kind), ("principal", None, calc.text(e.principal))],
            )
            return 201, self.event_dto(caller, e)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.facility.event.{id}", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc4_list_debt_events(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4LoanEventPage:
        await self.project(caller, project_id)
        await self._facility(caller, project_id, id)
        stmt = select(FpnaDebtEvent).where(
            FpnaDebtEvent.facility_id == id, FpnaDebtEvent.project_id == project_id
        )
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaDebtEvent.created_at, FpnaDebtEvent.id, cursor, limit)
            )
        )
        return Rc4LoanEventPage(
            items=[self.event_dto(caller, r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def rc4_get_debt_event(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc4LoanEvent:
        await self.project(caller, project_id)
        return self.event_dto(caller, await self._event(caller, project_id, id))

    async def rc4_act_debt_event(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        id: uuid.UUID,
        body: Rc4Decision,
        idempotency_key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc4LoanEvent]:
            e = await self._event(caller, project_id, id, lock=True)

            async def months(r: FpnaDebtEvent) -> list[date]:
                return [r.event_on]

            await self.act(
                caller, project_id, e, body, source_type=EVENT, subject=SubjectType.FPNA_DEBT_EVENT,
                action_kind="fpna_debt_event_review", reference=f"{e.kind} {e.reference}"[:160], needs_activation=False, locked_months=months,
                policy=pol.for_event(e) if body.action == "submit" else None,
            )  # fmt: skip
            return 200, self.event_dto(caller, e)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.debt.event.act.{id}", key=idempotency_key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip


def _cash_row(
    e: FpnaDebtEvent, facility: FpnaFacility, key: str, direction: str, amount: Decimal
) -> FpnaCash:
    return FpnaCash(
        organization_id=e.organization_id, project_id=e.project_id, obligation_key=key,
        source={"module": "fpna", "entity_type": "debt_event", "entity_id": str(e.id), "project_id": str(e.project_id), "version": e.version, "reference": e.reference},
        direction=direction, class_="financing", stage="recorded", amount=amount, remaining=amount,
        due_on=e.event_on, forecast_on=e.event_on, digest=calc.digest([key, str(amount)]),
    )  # fmt: skip


async def _apply_facility(
    session: Any,
    auth: AuthContext,
    client: ClientInfo,
    binding: PlanningApprovalBinding,
    outcome: str,
    comment: str | None,
) -> None:
    f = await session.get(FpnaFacility, binding.source_id, with_for_update=True)
    if f is None or f.version != binding.source_version:
        return
    before = f.status
    f.status = {"approved": "approved", "returned": "returned", "rejected": "rejected"}[outcome]
    f.version += 1
    if outcome == "approved":  # the schedule that was approved is the contractual version
        f.schedule_history = [
            *(f.schedule_history or []),
            {"version": f.schedule_version, "rows": f.schedule},
        ]
    await session.flush()
    DebtMixin(session).write_audit(
        auth,
        client,
        f.project_id,
        FACILITY,
        f.id,
        f.version,
        outcome,
        comment,
        [("status", before, f.status)],
    )
    await close_action(
        session,
        organization_id=f.organization_id,
        project_id=f.project_id,
        kind="fpna_facility_review",
        source_id=f.id,
        actor_id=auth.actor_id,
    )


async def _apply_event(
    session: Any,
    auth: AuthContext,
    client: ClientInfo,
    binding: PlanningApprovalBinding,
    outcome: str,
    comment: str | None,
) -> None:
    e = await session.get(FpnaDebtEvent, binding.source_id, with_for_update=True)
    if e is None or e.version != binding.source_version:
        return
    svc = DebtMixin(session)
    before = e.status
    if outcome == "approved":
        f = await session.get(FpnaFacility, e.facility_id, with_for_update=True)
        from app.modules.auth.dependencies import ModuleCaller as MC

        caller = MC(context=auth, account_id=auth.actor_id, permissions=frozenset(), client=client)
        data = Rc4LoanEventInput(
            expected_version=1, kind=e.kind, on=e.event_on, principal=calc.text(e.principal), interest=calc.text(e.interest),
            fees=calc.text(e.fees), reference=e.reference, evidence_id=e.evidence_id, reverses_id=e.reverses_id, reason=e.reason,
        )  # fmt: skip
        await svc._check_event(caller, e.project_id, f, data, self_id=e.id)
        e.status = "approved"
        total = e.principal + e.interest + e.fees
        direction = "in" if e.kind == "draw" else "out"
        if e.kind == "reversal":
            orig = await session.get(FpnaDebtEvent, e.reverses_id)
            cash = (
                await session.scalar(
                    select(FpnaCash).where(FpnaCash.id == orig.cash_id).with_for_update()
                )
                if orig and orig.cash_id
                else None
            )
            if cash is not None:
                cash.stage, cash.remaining, cash.version = "reversed", Decimal(0), cash.version + 1
        else:
            row = _cash_row(e, f, f"debt:{e.id}", direction, total)
            session.add(row)
            await session.flush()
            e.cash_id = row.id
        if (
            e.kind == "prepayment"
        ):  # the remaining instalments are worked out again on the lower balance
            rows = _rows_from_json(f.schedule or [])
            settled_through = sum(1 for r in rows if r.due_on <= e.event_on)
            bal = await svc.balances(f)
            if f.method != "custom":
                new_rows = calc.reamortize(
                    rows,
                    settled_through,
                    max(Decimal(0), bal["outstanding"] - e.principal),
                    f.annual_rate,
                    f.method if f.method != "custom" else "emi",
                )
                f.schedule_history = [
                    *(f.schedule_history or []),
                    {"version": f.schedule_version, "rows": f.schedule},
                ]
                f.schedule, f.schedule_version = _rows_to_json(new_rows), f.schedule_version + 1
    else:
        e.status = outcome
    e.version += 1
    await session.flush()
    svc.write_audit(
        auth,
        client,
        e.project_id,
        EVENT,
        e.id,
        e.version,
        outcome,
        comment,
        [("status", before, e.status)],
    )
    await close_action(
        session,
        organization_id=e.organization_id,
        project_id=e.project_id,
        kind="fpna_debt_event_review",
        source_id=e.id,
        actor_id=auth.actor_id,
    )


register(FACILITY, _apply_facility)
register(EVENT, _apply_event)
