# ruff: noqa: E501, S608 - long prose lines and fixed SQL fragments
"""RC3 additions to sales plans (additive to RC2; the RC2 operations are unchanged).

* allocations: how a draft plan's monthly target is split between salespeople and channel partners
  (never more than the plan's own month total, per kind);
* exclusions: flats the plan does not count on selling, each with a reason;
* revisions: the history of a plan and its revisions with the reason each change was made for.

Allocations and exclusions are part of a draft: changing them takes the plan's next version, returns
it to draft and drops any approval request, exactly as editing the lines does.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select, text

from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import ConflictError, UnprocessableError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.planhub.idempotency import Stored
from app.modules.planhub.interface import StaleVersionError
from app.modules.planhub.support import require_project
from app.modules.sales.plan_models import (
    ALLOCATION_KINDS,
    EXCLUSION_REASONS,
    SalesPlan,
    SalesPlanAllocation,
    SalesPlanExclusion,
)
from app.modules.sales.plan_service import EDITABLE, SalesPlanService

Money = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=2)]
Kind = Literal["salesperson", "channel_partner"]
Reason = Literal[
    "owner_reserved",
    "litigation",
    "design_hold",
    "management_hold",
    "handed_over",
    "not_for_sale",
    "other",
]
Note = Annotated[str, StringConstraints(max_length=300)]


class Rc3(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AllocationInput(Rc3):
    month: date
    party_kind: Kind
    party_id: uuid.UUID
    units: int = Field(ge=0, le=100000)
    value: Money


class AllocationSet(Rc3):
    expected_version: int = Field(ge=1)
    allocations: list[AllocationInput] = Field(max_length=2000)


class AllocationOut(Rc3):
    month: date
    party_kind: Kind
    party_id: uuid.UUID
    party_name: str | None
    units: int
    value: Money


class MonthCover(Rc3):
    month: date
    planned_units: int
    planned_value: Money
    salesperson_units: int
    salesperson_value: Money
    channel_partner_units: int
    channel_partner_value: Money
    unallocated_salesperson_units: int
    unallocated_channel_partner_units: int


class PlanAllocations(Rc3):
    plan_id: uuid.UUID
    version: int
    status: str
    editable: bool
    items: list[AllocationOut]
    months: list[MonthCover]


class ExclusionInput(Rc3):
    unit_id: uuid.UUID
    reason: Reason
    note: Note | None = None


class ExclusionSet(Rc3):
    expected_version: int = Field(ge=1)
    exclusions: list[ExclusionInput] = Field(max_length=5000)


class ExclusionOut(Rc3):
    unit_id: uuid.UUID
    unit_number: str
    tower_id: uuid.UUID
    reason: Reason
    note: str | None


class PlanExclusions(Rc3):
    plan_id: uuid.UUID
    version: int
    status: str
    editable: bool
    reasons: list[str]
    items: list[ExclusionOut]


class RevisionEntry(Rc3):
    plan_id: uuid.UUID
    version: int
    status: str | None
    action: str
    reason: str | None
    actor_id: uuid.UUID | None
    occurred_at: datetime
    units: int | None
    sales_value: Money | None
    units_delta: int | None
    value_delta: Decimal | None


class RevisionHistory(Rc3):
    family_id: uuid.UUID
    plan_ids: list[uuid.UUID]
    items: list[RevisionEntry]
    next_cursor: str | None


class PlanExtras:
    def __init__(self, plans: SalesPlanService) -> None:
        self.plans = plans
        self.session = plans.session
        self.idem = plans.idem

    async def _plan(
        self, org: uuid.UUID, project_id: uuid.UUID, plan_id: uuid.UUID, *, lock: bool = False
    ) -> SalesPlan:
        await require_project(self.session, org, project_id)
        return await self.plans._row(org, project_id, plan_id, lock=lock)

    async def _months(self, plan_id: uuid.UUID) -> dict[date, tuple[int, Decimal]]:
        rows = await self.session.execute(
            text(
                "SELECT month, sum(quantity) AS units, sum(sales_value) AS value"
                " FROM sales_plan_lines WHERE plan_id = :p GROUP BY month ORDER BY month"
            ),
            {"p": plan_id},
        )
        return {r.month: (int(r.units), Decimal(r.value)) for r in rows}

    # --- allocations -----------------------------------------------------------------------

    async def allocations(
        self, caller: ModuleCaller, project_id: uuid.UUID, plan_id: uuid.UUID
    ) -> PlanAllocations:
        org = caller.organization_id
        plan = await self._plan(org, project_id, plan_id)
        rows = list(
            await self.session.scalars(
                select(SalesPlanAllocation)
                .where(SalesPlanAllocation.plan_id == plan.id)
                .order_by(
                    SalesPlanAllocation.month,
                    SalesPlanAllocation.party_kind,
                    SalesPlanAllocation.party_id,
                )
            )
        )
        names = await self._names(org, rows)
        months = await self._months(plan.id)
        cover: list[MonthCover] = []
        for month, (units, value) in months.items():
            by = {
                k: (
                    sum(r.units for r in rows if r.month == month and r.party_kind == k),
                    sum(
                        (r.value for r in rows if r.month == month and r.party_kind == k),
                        Decimal(0),
                    ),
                )
                for k in ALLOCATION_KINDS
            }
            cover.append(
                MonthCover(
                    month=month,
                    planned_units=units,
                    planned_value=value,
                    salesperson_units=by["salesperson"][0],
                    salesperson_value=by["salesperson"][1],
                    channel_partner_units=by["channel_partner"][0],
                    channel_partner_value=by["channel_partner"][1],
                    unallocated_salesperson_units=units - by["salesperson"][0],
                    unallocated_channel_partner_units=units - by["channel_partner"][0],
                )
            )
        return PlanAllocations(
            plan_id=plan.id,
            version=plan.version,
            status=plan.status,
            editable=plan.status in EDITABLE,
            items=[
                AllocationOut(
                    month=r.month,
                    party_kind=r.party_kind,
                    party_id=r.party_id,
                    party_name=names.get((r.party_kind, r.party_id)),
                    units=r.units,
                    value=r.value,
                )
                for r in rows
            ],
            months=cover,
        )

    async def _names(
        self, org: uuid.UUID, rows: list[SalesPlanAllocation]
    ) -> dict[tuple[str, uuid.UUID], str]:
        out: dict[tuple[str, uuid.UUID], str] = {}
        users = [r.party_id for r in rows if r.party_kind == "salesperson"]
        partners = [r.party_id for r in rows if r.party_kind == "channel_partner"]
        if users:
            for r in await self.session.execute(
                text("SELECT id, name FROM users WHERE organization_id = :o AND id = ANY(:i)"),
                {"o": org, "i": users},
            ):
                out[("salesperson", r.id)] = r.name
        if partners:
            for r in await self.session.execute(
                text("SELECT id, name FROM partners WHERE organization_id = :o AND id = ANY(:i)"),
                {"o": org, "i": partners},
            ):
                out[("channel_partner", r.id)] = r.name
        return out

    async def set_allocations(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        plan_id: uuid.UUID,
        body: AllocationSet,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, Any]:
            plan = await self._plan(org, project_id, plan_id, lock=True)
            if plan.version != body.expected_version:
                raise StaleVersionError
            if plan.status not in EDITABLE:
                raise ConflictError(
                    "Only a draft or returned plan can be changed; revise it first."
                )
            months = await self._months(plan.id)
            seen: set[tuple[date, str, uuid.UUID]] = set()
            totals: dict[tuple[date, str], list[Decimal]] = {}
            for i, a in enumerate(body.allocations):
                if a.month.day != 1 or a.month not in months:
                    raise UnprocessableError(
                        f"allocations[{i}]: the plan has no sales in that month."
                    )
                ident = (a.month, a.party_kind, a.party_id)
                if ident in seen:
                    raise UnprocessableError(
                        f"allocations[{i}]: the same party and month appear twice."
                    )
                seen.add(ident)
                t = totals.setdefault((a.month, a.party_kind), [Decimal(0), Decimal(0)])
                t[0] += a.units
                t[1] += a.value
            for (month, kind), (units, value) in totals.items():
                planned_units, planned_value = months[month]
                if units > planned_units or value > planned_value:
                    raise UnprocessableError(
                        f"The {kind} allocations of {month:%b %Y} exceed the plan's {planned_units} units"
                        f" / {planned_value}."
                    )
            await self._check_parties(org, body.allocations)
            await self.session.execute(
                text("DELETE FROM sales_plan_allocations WHERE plan_id = :p"), {"p": plan.id}
            )
            for a in body.allocations:
                self.session.add(
                    SalesPlanAllocation(
                        organization_id=org,
                        project_id=project_id,
                        plan_id=plan.id,
                        month=a.month,
                        party_kind=a.party_kind,
                        party_id=a.party_id,
                        units=a.units,
                        value=a.value,
                        created_by=caller.context.actor_id,
                    )
                )
            await self._bump_draft(
                caller, plan, "allocations_set", f"{len(body.allocations)} allocation(s)"
            )
            return 200, await self.allocations(caller, project_id, plan.id)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"sales_plan.allocations.{plan_id}",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def _check_parties(self, org: uuid.UUID, items: list[AllocationInput]) -> None:
        for kind, table in (("salesperson", "users"), ("channel_partner", "partners")):
            ids = sorted({a.party_id for a in items if a.party_kind == kind}, key=str)
            if not ids:
                continue
            found = {
                r.id
                for r in await self.session.execute(
                    text(f"SELECT id FROM {table} WHERE organization_id = :o AND id = ANY(:i)"),
                    {"o": org, "i": ids},
                )
            }
            if missing := [i for i in ids if i not in found]:
                raise UnprocessableError(f"{kind} {missing[0]} is not in this organization.")

    async def _bump_draft(
        self, caller: ModuleCaller, plan: SalesPlan, action: str, reason: str | None
    ) -> None:
        plan.version += 1
        plan.status = "draft"
        plan.approval_request_id = None
        await self.session.flush()
        await self.plans._save_version(caller, plan, action, reason)

    # --- exclusions ------------------------------------------------------------------------

    async def exclusions(
        self, caller: ModuleCaller, project_id: uuid.UUID, plan_id: uuid.UUID
    ) -> PlanExclusions:
        plan = await self._plan(caller.organization_id, project_id, plan_id)
        rows = await self.session.execute(
            text(
                "SELECT e.unit_id, u.number, u.tower_id, e.reason, e.note"
                " FROM sales_plan_exclusions e JOIN units u ON u.id = e.unit_id"
                " AND u.organization_id = e.organization_id WHERE e.plan_id = :p ORDER BY u.number"
            ),
            {"p": plan.id},
        )
        return PlanExclusions(
            plan_id=plan.id,
            version=plan.version,
            status=plan.status,
            editable=plan.status in EDITABLE,
            reasons=list(EXCLUSION_REASONS),
            items=[
                ExclusionOut(
                    unit_id=r.unit_id,
                    unit_number=r.number,
                    tower_id=r.tower_id,
                    reason=r.reason,
                    note=r.note,
                )
                for r in rows
            ],
        )

    async def set_exclusions(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        plan_id: uuid.UUID,
        body: ExclusionSet,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, Any]:
            plan = await self._plan(org, project_id, plan_id, lock=True)
            if plan.version != body.expected_version:
                raise StaleVersionError
            if plan.status not in EDITABLE:
                raise ConflictError(
                    "Only a draft or returned plan can be changed; revise it first."
                )
            ids = [e.unit_id for e in body.exclusions]
            if len(set(ids)) != len(ids):
                raise UnprocessableError("A flat is listed twice.")
            if ids:
                known = {
                    r.id
                    for r in await self.session.execute(
                        text(
                            "SELECT id FROM units WHERE project_id = :p AND organization_id = :o"
                            " AND id = ANY(:i)"
                        ),
                        {"p": project_id, "o": org, "i": ids},
                    )
                }
                if missing := [i for i in ids if i not in known]:
                    raise UnprocessableError(f"Flat {missing[0]} is not in this project.")
                planned = await self.session.scalar(
                    text(
                        "SELECT unit_id FROM sales_plan_lines WHERE plan_id = :p"
                        " AND unit_id = ANY(:i) LIMIT 1"
                    ),
                    {"p": plan.id, "i": ids},
                )
                if planned is not None:
                    raise UnprocessableError(
                        f"Flat {planned} is planned by a line; remove the line before excluding it."
                    )
            for e in body.exclusions:
                if e.reason == "other" and not (e.note and e.note.strip()):
                    raise UnprocessableError(
                        "Say why the flat is excluded (a note is required for 'other')."
                    )
            await self.session.execute(
                text("DELETE FROM sales_plan_exclusions WHERE plan_id = :p"), {"p": plan.id}
            )
            for e in body.exclusions:
                self.session.add(
                    SalesPlanExclusion(
                        organization_id=org,
                        project_id=project_id,
                        plan_id=plan.id,
                        unit_id=e.unit_id,
                        reason=e.reason,
                        note=e.note,
                        created_by=caller.context.actor_id,
                    )
                )
            await self._bump_draft(caller, plan, "exclusions_set", f"{len(ids)} flat(s) excluded")
            return 200, await self.exclusions(caller, project_id, plan.id)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"sales_plan.exclusions.{plan_id}",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    # --- revision history ------------------------------------------------------------------

    async def revisions(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        plan_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
    ) -> RevisionHistory:
        org = caller.organization_id
        plan = await self._plan(org, project_id, plan_id)
        family = plan.baseline_id or plan.id
        ids = list(
            await self.session.scalars(
                select(SalesPlan.id).where(
                    SalesPlan.organization_id == org,
                    SalesPlan.project_id == project_id,
                    (SalesPlan.id == family) | (SalesPlan.baseline_id == family),
                )
            )
        )
        after = decode_cursor(cursor, 2)
        params: dict[str, Any] = {"o": org, "p": project_id, "ids": ids, "n": limit + 1}
        paging = ""
        if after:
            try:
                params["t"] = datetime.fromisoformat(after[0])
                params["i"] = uuid.UUID(after[1])
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
            paging = " AND (a.occurred_at, a.id) > (:t, :i)"
        rows = list(
            await self.session.execute(
                text(
                    "SELECT a.id, a.source_id, a.source_version, a.action, a.reason, a.actor_id,"
                    " a.occurred_at, v.status, v.snapshot"
                    " FROM planning_audit a LEFT JOIN sales_plan_versions v"
                    " ON v.plan_id = a.source_id AND v.version = a.source_version"
                    " AND v.organization_id = a.organization_id"
                    " WHERE a.organization_id = :o AND a.project_id = :p AND a.source_type = 'sales_plan'"
                    " AND a.source_id = ANY(:ids)"
                    + paging
                    + " ORDER BY a.occurred_at, a.id LIMIT :n"
                ),
                params,
            )
        )
        page = rows[:limit]
        previous: dict[uuid.UUID, tuple[int, Decimal]] = {}
        items: list[RevisionEntry] = []
        for r in page:
            units: int | None = None
            value: Decimal | None = None
            if r.snapshot is not None:
                lines = r.snapshot.get("lines", [])
                units = sum(int(x["quantity"]) for x in lines)
                value = sum((Decimal(str(x["sales_value"])) for x in lines), Decimal(0))
            before = previous.get(r.source_id)
            items.append(
                RevisionEntry(
                    plan_id=r.source_id,
                    version=r.source_version,
                    status=r.status,
                    action=r.action,
                    reason=r.reason,
                    actor_id=r.actor_id,
                    occurred_at=r.occurred_at,
                    units=units,
                    sales_value=value,
                    units_delta=None if units is None or before is None else units - before[0],
                    value_delta=None if value is None or before is None else value - before[1],
                )
            )
            if units is not None and value is not None:
                previous[r.source_id] = (units, value)
        nxt = (
            encode_cursor(page[-1].occurred_at.isoformat(), page[-1].id)
            if len(rows) > limit
            else None
        )
        return RevisionHistory(family_id=family, plan_ids=ids, items=items, next_cursor=nxt)
