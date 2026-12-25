"""RC4.3.2 reads: the caller's exports (D-12), collections with their original planned dates and overdue
days (D-02), and cash with its classification (D-07, D-15).

None of these changes a number anywhere; they say what the existing records already mean:

* A **demand** (an invoice) past its contractual due date is *overdue*.
* A **plan projection** (a planned receipt nobody has demanded yet) past its date is *behind plan*,
  never overdue customer debt.
* The **planned date** never changes. The expected date may move on a rolling forecast; each move is kept.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from sqlalchemy import func, select

from app.core.errors import ForbiddenError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.fpna import calc
from app.modules.fpna.models import FpnaCash, FpnaCollectionRevision, FpnaExportFile
from app.modules.fpna.rc432 import Rc432
from app.modules.fpna.rc432_access import AccessMixin
from app.modules.fpna.scope import export_covered
from app.modules.planhub.models import PlanningFile

LIMITED_EXPORT = (
    "This saved file holds departments outside your current access (or does not record which it holds), "
    "so it is not offered to you. Prepare the report again to read your departments' figures."
)


class Rc432Export(Rc432):
    id: uuid.UUID
    report: str
    scope: str
    format: str
    status: Literal["ready", "expired", "revoked"]
    created_by: uuid.UUID | None
    created_at: datetime
    expires_at: datetime | None
    file_id: uuid.UUID | None
    can_download: bool
    reason: str | None
    # The department scope the file was prepared under: its departments for a limited person, null for
    # every department (or not recorded). ``scope_recorded`` is false on files made before RC4 final.2.
    departments: list[uuid.UUID] | None = None
    scope_recorded: bool = False


class Rc432ExportPage(Rc432):
    items: list[Rc432Export]
    next_cursor: str | None


class Rc432Revision(Rc432):
    at: datetime
    expected_on: date
    reason: str


class Rc432Collection(Rc432):
    id: uuid.UUID
    project_id: uuid.UUID
    kind: Literal["demand", "plan_projection", "receipt"]
    reference: str
    stage: str
    amount: str
    remaining: str
    planned_on: date | None
    planned_on_basis: Literal["plan", "contract", "unavailable"]
    contractual_due_on: date | None
    expected_on: date | None
    actual_received_on: date | None
    bank_cleared_on: date | None
    overdue_days: int
    behind_plan_days: int
    status: Literal["open", "overdue", "behind_plan", "cleared"]
    revisions: list[Rc432Revision]


class Rc432CollectionPage(Rc432):
    items: list[Rc432Collection]
    next_cursor: str | None


class Rc432ClassifiedCash(Rc432):
    id: uuid.UUID
    project_id: uuid.UUID
    direction: Literal["in", "out"]
    amount: str
    remaining: str
    stage: str
    due_on: date | None
    reference: str
    classification: Literal["external", "internal_transfer", "financing", "unclassified"]
    transfer_reference: str | None
    counterpart_project_id: uuid.UUID | None
    excluded_from_consolidated: bool


class Rc432ClassifiedCashPage(Rc432):
    items: list[Rc432ClassifiedCash]
    next_cursor: str | None


CUSTOMER_KINDS = ("booking", "aos", "clp", "other_receipts")


class ReadsMixin(AccessMixin):
    async def rc432_list_exports(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        status: str | None,
        cursor: str | None,
        limit: int,
    ) -> Rc432ExportPage:
        await self.project(caller, project_id)
        stmt = select(FpnaExportFile).where(
            FpnaExportFile.organization_id == caller.organization_id,
            FpnaExportFile.project_id == project_id,
            FpnaExportFile.requested_by == caller.context.actor_id,
        )
        rows = list(
            await self.session.scalars(
                self.keyset(
                    stmt,
                    FpnaExportFile.created_at,
                    FpnaExportFile.id,
                    cursor,
                    limit,
                    newest_first=True,
                )
            )
        )
        files = {
            f.id: f
            for f in await self.session.scalars(
                select(PlanningFile).where(PlanningFile.id.in_([r.document_id for r in rows]))
            )
        }
        now = datetime.now().astimezone()
        # A saved file is offered to a department-limited person only while every department it holds is
        # still theirs; a file with no reliable record of its departments fails closed (D-09).
        current = await self.dept_scope(caller, project_id)
        out: list[Rc432Export] = []
        for e in rows[:limit]:
            f = files[e.document_id]
            state: Literal["ready", "expired", "revoked"] = "ready"
            why: str | None = None
            if e.expires_at < now:
                state, why = "expired", "The file expired."
            elif not caller.can("fpna_report:export") or (
                e.view_grant and not caller.can(e.view_grant)
            ):
                state, why = "revoked", "You no longer hold the grant this report needs."
            elif not export_covered(
                current, scope=e.scope, report=e.report, scope_recorded=e.scope_recorded,
                departments=e.departments,
            ):  # fmt: skip
                state, why = "revoked", LIMITED_EXPORT
            if status and state != status:
                continue
            out.append(
                Rc432Export(
                    id=e.id,
                    report=e.report,
                    scope=e.scope or "project",
                    format=e.format or f.file_name.rsplit(".", 1)[-1],
                    status=state,
                    created_by=e.requested_by,
                    created_at=e.created_at,
                    expires_at=e.expires_at,
                    file_id=f.id,
                    can_download=state == "ready",
                    reason=why,
                    departments=[uuid.UUID(d) for d in e.departments] if e.departments else None,
                    scope_recorded=e.scope_recorded,
                )  # fmt: skip
            )
        return Rc432ExportPage(items=out, next_cursor=self.next_cursor(rows, limit))

    async def rc432_list_collections(
        self, caller: ModuleCaller, project_id: uuid.UUID, *, as_of: date, status: str | None, scope: str,
        cursor: str | None, limit: int,
    ) -> Rc432CollectionPage:  # fmt: skip
        projects = await self.scope_projects(caller, project_id, scope)
        limit_to = await self.dept_scope(caller, project_id)
        if limit_to is not None and scope != "project":
            raise ForbiddenError("The organization view covers every department.")
        stmt = select(FpnaCash).where(
            FpnaCash.project_id.in_(projects), FpnaCash.direction == "in", FpnaCash.stage != "reversed",
            FpnaCash.obligation_key.notlike("transfer:%"), FpnaCash.class_ == "operating",
            FpnaCash.source["hint"].astext.in_(CUSTOMER_KINDS),
        )  # fmt: skip
        if limit_to is not None:
            stmt = stmt.where(
                FpnaCash.dimensions["department_id"].astext.in_([str(d) for d in limit_to])
            )
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaCash.created_at, FpnaCash.id, cursor, limit)
            )
        )
        revs: dict[uuid.UUID, list[FpnaCollectionRevision]] = {}
        ids = [r.id for r in rows[:limit]]
        if ids:
            for rv in await self.session.scalars(
                select(FpnaCollectionRevision)
                .where(FpnaCollectionRevision.cash_id.in_(ids))
                .order_by(FpnaCollectionRevision.created_at, FpnaCollectionRevision.id)
            ):
                revs.setdefault(rv.cash_id, []).append(rv)
        banked: dict[uuid.UUID, date] = {}
        if ids:
            from sqlalchemy import text

            for r in await self.session.execute(
                text(
                    "SELECT p.cash_id, min(l.txn_date) AS d FROM fpna_match_parts p "
                    "JOIN fpna_matches m ON m.id = p.match_id AND m.status = 'approved' AND m.reversal_of IS NULL "
                    "JOIN bank_statement_lines l ON l.id = m.bank_row_id WHERE p.cash_id = ANY(CAST(:ids AS uuid[])) "
                    "AND NOT EXISTS (SELECT 1 FROM fpna_matches x WHERE x.reversal_of = m.id AND x.status = 'approved') "
                    "GROUP BY p.cash_id"
                ),
                {"ids": [str(i) for i in ids]},
            ):
                banked[r.cash_id] = r.d
        out: list[Rc432Collection] = []
        for c in rows[:limit]:
            # The original date is reported only when it was recorded from the plan or the contract; a value a
            # migration backfilled from a date that may since have moved is "unavailable", never invented.
            basis: Literal["plan", "contract", "unavailable"] = (
                "plan"
                if c.planned_on_basis == "plan"
                else "contract"
                if c.planned_on_basis == "contract"
                else "unavailable"
            )
            original = c.planned_on if basis != "unavailable" else None
            etype = (c.source or {}).get("entity_type", "")
            cleared = c.stage == "cleared" or c.remaining <= 0
            kind: Literal["demand", "plan_projection", "receipt"] = (
                "receipt"
                if c.stage == "cleared"
                else "demand"
                if etype == "invoice"
                else "plan_projection"
            )
            overdue = behind = 0
            if not cleared:
                if kind == "demand" and c.due_on is not None:
                    overdue = max(0, (as_of - c.due_on).days)
                if kind == "plan_projection" and original is not None:
                    behind = max(0, (as_of - original).days)
            state: Literal["open", "overdue", "behind_plan", "cleared"] = (
                "cleared"
                if cleared
                else "overdue"
                if overdue
                else "behind_plan"
                if behind
                else "open"
            )
            if status and state != status:
                continue
            out.append(
                Rc432Collection(
                    id=c.id,
                    project_id=c.project_id,
                    kind=kind,
                    reference=str((c.source or {}).get("reference", "")),
                    stage=str((c.source or {}).get("hint", c.stage)),
                    amount=calc.text(c.amount),
                    remaining=calc.text(c.remaining),
                    planned_on=original,
                    planned_on_basis=basis,
                    contractual_due_on=c.due_on if etype == "invoice" else None,
                    expected_on=c.forecast_on,
                    actual_received_on=c.cleared_on if c.stage == "cleared" else None,
                    bank_cleared_on=banked.get(c.id),
                    overdue_days=overdue,
                    behind_plan_days=behind,
                    status=state,
                    revisions=[
                        Rc432Revision(at=x.created_at, expected_on=x.expected_on, reason=x.reason)
                        for x in revs.get(c.id, [])
                    ],
                )  # fmt: skip
            )
        return Rc432CollectionPage(items=out, next_cursor=self.next_cursor(rows, limit))

    async def rc432_list_classified_cash(
        self, caller: ModuleCaller, project_id: uuid.UUID, *, start: date, end: date, scope: str, direction: str | None,
        classification: str | None, include_internal: bool, cursor: str | None, limit: int,
    ) -> Rc432ClassifiedCashPage:  # fmt: skip
        projects = await self.scope_projects(caller, project_id, scope)
        limit_to = await self.dept_scope(caller, project_id)
        if limit_to is not None and scope != "project":
            raise ForbiddenError("The organization view covers every department.")
        when = func.coalesce(FpnaCash.cleared_on, FpnaCash.due_on, FpnaCash.forecast_on)
        stmt = select(FpnaCash).where(
            FpnaCash.project_id.in_(projects),
            FpnaCash.stage != "reversed",
            when >= start,
            when <= end,
        )
        if direction:
            stmt = stmt.where(FpnaCash.direction == direction)
        if limit_to is not None:
            stmt = stmt.where(
                FpnaCash.dimensions["department_id"].astext.in_([str(d) for d in limit_to])
            )
        internal = await self.internal_transfer_legs(projects)
        if internal and not include_internal and classification != "internal_transfer":
            stmt = stmt.where(FpnaCash.id.not_in(internal))
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaCash.created_at, FpnaCash.id, cursor, limit)
            )
        )
        out: list[Rc432ClassifiedCash] = []
        for c in rows[:limit]:
            is_xfer = c.obligation_key.startswith("transfer:")
            kind: Literal["external", "internal_transfer", "financing", "unclassified"] = (
                "internal_transfer"
                if is_xfer
                else "financing"
                if c.class_ == "financing"
                else "external"
                if c.class_ in ("operating", "investing")
                else "unclassified"
            )
            if classification and kind != classification:
                continue
            counterpart = None
            if is_xfer:
                counterpart = await self.session.scalar(
                    select(FpnaCash.project_id)
                    .where(
                        FpnaCash.obligation_key == c.obligation_key,
                        FpnaCash.id != c.id,
                        FpnaCash.stage != "reversed",
                    )
                    .limit(1)
                )
            out.append(
                Rc432ClassifiedCash(
                    id=c.id,
                    project_id=c.project_id,
                    direction=c.direction,
                    amount=calc.text(c.amount),
                    remaining=calc.text(c.remaining),
                    stage=c.stage,
                    due_on=c.due_on,
                    reference=str((c.source or {}).get("reference", "")),
                    classification=kind,
                    transfer_reference=c.obligation_key.split(":", 1)[1] if is_xfer else None,
                    counterpart_project_id=counterpart,
                    excluded_from_consolidated=c.id in internal,
                )  # fmt: skip
            )
        return Rc432ClassifiedCashPage(items=out, next_cursor=self.next_cursor(rows, limit))


_ = Decimal  # amounts stay strings on the wire (two places)
