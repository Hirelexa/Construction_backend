# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Sales plans: create, preview, version, approve, activate and compare with what really sold.

The service is the only place that commits. A keyed write stores its answer in the same transaction
as the change. A plan is never edited in place once it has left draft: a revision is a new draft
that points at the approved baseline, and activating it replaces the old plan's published targets.
"""

import hashlib
import json
import uuid
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import planning_contract as c
from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.core.wording import past
from app.modules.auth.dependencies import AuthContext, ClientInfo, ModuleCaller
from app.modules.automations.models import CRMDomainEventOutbox
from app.modules.finance.interface import PlanStage, payment_plan_stages, stage_release_dates
from app.modules.planhub.actions import close_action, open_action
from app.modules.planhub.interface import (
    ApprovalUnavailableError,
    Idempotency,
    StaleVersionError,
    Stored,
    add_audit,
    has_workflow,
    load_settings,
    register_applier,
    request_approval,
    require_project,
    route_decision,
)
from app.modules.planhub.models import PlanningApprovalBinding
from app.modules.sales import plan_calc as calc
from app.modules.sales.plan_models import (
    SalesPlan,
    SalesPlanFulfilment,
    SalesPlanLine,
    SalesPlanVersion,
)
from app.modules.workflows.interface import SubjectType

SOURCE = "sales_plan"
NAMESPACE = uuid.UUID("5d9c1f0e-6f7a-4c52-9b0a-0b0b5a5a0001")
ACTION_PERMISSION = {
    "submit": "sales_planning:submit",
    "approve": "sales_planning:approve",
    "return": "sales_planning:approve",
    "reject": "sales_planning:approve",
    "activate": "sales_planning:activate",
    "complete": "sales_planning:activate",
    "revise": "sales_planning:edit",
    "cancel": "sales_planning:edit",
}
# status -> the actions its state allows
STATE_ACTIONS = {
    "draft": ("submit", "cancel"),
    "returned": ("submit", "cancel"),
    "submitted": ("approve", "return", "reject", "cancel"),
    "approved": ("activate", "cancel"),
    "active": ("revise", "complete"),
}
EDITABLE = ("draft", "returned")


def issue(
    code: str,
    message: str,
    severity: Literal["info", "warning", "blocking"] = "blocking",
    field: str | None = None,
    source_id: uuid.UUID | None = None,
) -> c.Issue:
    return c.Issue(code=code, message=message, severity=severity, field=field, source_id=source_id)


def _stage(s: PlanStage) -> calc.Stage:
    eligible = s.expected_on if s.trigger in ("on_stage", "on_registration", "on_date") else None
    return calc.Stage(
        seq=s.seq,
        percent=s.percent,
        trigger=s.trigger,
        offset_days=s.due_in_days,
        eligible_on=eligible,
    )


def _priced(line: calc.PlanLine) -> calc.PlanLine:
    """The line as it is shown beside a problem: a discount bigger than the flat's price is shown as
    the whole price, so the line is worth nothing rather than less than nothing. The problem itself
    is reported as a conflict, which stops the plan from being saved."""
    ceiling = line.area_per_unit_sqft * line.rate_per_sqft + line.premium_per_unit
    if line.discount_per_unit <= ceiling:
        return line
    return replace(line, discount_per_unit=ceiling)


def to_calc(line: c.LineDraft | c.PlanLine) -> calc.PlanLine:
    return calc.PlanLine(
        month=line.month,
        tower_id=line.tower_id,
        quantity=line.quantity,
        area_per_unit_sqft=line.area_per_unit_sqft,
        rate_per_sqft=line.rate_per_sqft,
        premium_per_unit=line.premium_per_unit,
        discount_per_unit=line.discount_per_unit,
        payment_plan_id=line.payment_plan_id,
        unit_id=line.unit_id,
        unit_type_id=line.unit_type_id,
        assignee_id=line.assignee_id,
        channel_id=line.channel_id,
    )


def _row_to_calc(row: SalesPlanLine) -> calc.PlanLine:
    return calc.PlanLine(
        month=row.month,
        tower_id=row.tower_id,
        quantity=row.quantity,
        area_per_unit_sqft=row.area_per_unit_sqft,
        rate_per_sqft=row.rate_per_sqft,
        premium_per_unit=row.premium_per_unit,
        discount_per_unit=row.discount_per_unit,
        payment_plan_id=row.payment_plan_id,
        unit_id=row.unit_id,
        unit_type_id=row.unit_type_id,
        assignee_id=row.assignee_id,
        channel_id=row.channel_id,
    )


def _line_dto(row: SalesPlanLine) -> c.PlanLine:
    return c.PlanLine(
        id=row.id,
        month=row.month,
        tower_id=row.tower_id,
        unit_id=row.unit_id,
        unit_type_id=row.unit_type_id,
        quantity=row.quantity,
        area_per_unit_sqft=row.area_per_unit_sqft,
        rate_per_sqft=row.rate_per_sqft,
        premium_per_unit=row.premium_per_unit,
        discount_per_unit=row.discount_per_unit,
        payment_plan_id=row.payment_plan_id,
        assignee_id=row.assignee_id,
        channel_id=row.channel_id,
        sales_value=row.sales_value,
    )


def _totals_dto(lines: list[calc.PlanLine]) -> c.PlanTotals:
    t = calc.totals(lines)
    return c.PlanTotals(units=t.units, area_sqft=t.area_sqft, sales_value=t.sales_value)


def draft_digest(draft: c.PlanDraft | c.PlanUpdate) -> str:
    return hashlib.sha256(
        json.dumps(draft.model_dump(mode="json"), sort_keys=True).encode()
    ).hexdigest()


@dataclass
class Checked:
    lines: list[calc.PlanLine]
    conflicts: list[c.Issue]
    warnings: list[c.Issue]
    stages: dict[uuid.UUID, list[PlanStage]]
    release: dict[tuple[uuid.UUID, int, uuid.UUID | None], date]


class SalesPlanService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.idem = Idempotency(session)

    # --- reading ---------------------------------------------------------------------------

    async def _row(
        self, org: uuid.UUID, project_id: uuid.UUID, plan_id: uuid.UUID, *, lock: bool = False
    ) -> SalesPlan:
        stmt = select(SalesPlan).where(
            SalesPlan.id == plan_id,
            SalesPlan.organization_id == org,
            SalesPlan.project_id == project_id,
        )
        if lock:
            stmt = stmt.with_for_update()
        row = await self.session.scalar(stmt)
        if row is None:
            raise NotFoundError("Sales plan not found.")
        return row

    async def _lines(self, plan_id: uuid.UUID) -> list[SalesPlanLine]:
        rows = await self.session.scalars(
            select(SalesPlanLine)
            .where(SalesPlanLine.plan_id == plan_id)
            .order_by(SalesPlanLine.position)
        )
        return list(rows)

    def allowed(self, row: SalesPlan, caller: ModuleCaller) -> list[str]:
        out: list[str] = []
        for action in STATE_ACTIONS.get(row.status, ()):
            if not caller.can(ACTION_PERMISSION[action]):
                continue
            if (
                action in ("approve", "return", "reject")
                and row.submitted_by == caller.context.actor_id
            ):
                continue  # no self-approval
            out.append(action)
        return out

    async def dto(self, row: SalesPlan, caller: ModuleCaller) -> c.Plan:
        lines = await self._lines(row.id)
        return c.Plan(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            name=row.name,
            date_from=row.date_from,
            date_to=row.date_to,
            currency=row.currency,
            owner_id=row.owner_id,
            method=row.method,
            scenario_id=row.scenario_id,
            status=row.status,
            baseline_id=row.baseline_id,
            approval_id=row.approval_request_id,
            allowed_actions=self.allowed(row, caller),
            lines=[_line_dto(i) for i in lines],
            totals=_totals_dto([_row_to_calc(i) for i in lines]),
        )

    async def list_plans(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        date_from: date | None,
        date_to: date | None,
        status: str | None,
        scenario_id: uuid.UUID | None,
    ) -> c.PlanPage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        stmt = select(SalesPlan).where(
            SalesPlan.organization_id == org, SalesPlan.project_id == project_id
        )
        if date_from:
            stmt = stmt.where(SalesPlan.date_to >= date_from)
        if date_to:
            stmt = stmt.where(SalesPlan.date_from <= date_to)
        if status:
            stmt = stmt.where(SalesPlan.status == status)
        if scenario_id:
            stmt = stmt.where(SalesPlan.scenario_id == scenario_id)
        after = decode_cursor(cursor, 2)
        if after:
            try:
                key = (date.fromisoformat(after[0]), uuid.UUID(after[1]))
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
            stmt = stmt.where(
                (SalesPlan.date_from < key[0])
                | ((SalesPlan.date_from == key[0]) & (SalesPlan.id < key[1]))
            )
        rows = list(
            await self.session.scalars(
                stmt.order_by(SalesPlan.date_from.desc(), SalesPlan.id.desc()).limit(limit + 1)
            )
        )
        page = rows[:limit]
        nxt = (
            encode_cursor(page[-1].date_from.isoformat(), page[-1].id)
            if len(rows) > limit
            else None
        )
        return c.PlanPage(items=[await self.dto(r, caller) for r in page], next_cursor=nxt)

    async def get(self, caller: ModuleCaller, project_id: uuid.UUID, plan_id: uuid.UUID) -> c.Plan:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        return await self.dto(await self._row(org, project_id, plan_id), caller)

    # --- checking a draft --------------------------------------------------------------------

    async def _check(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        draft: c.PlanDraft,
        *,
        exclude_plan: uuid.UUID | None = None,
    ) -> Checked:
        conflicts: list[c.Issue] = []
        warnings: list[c.Issue] = []
        if draft.date_from > draft.date_to:
            conflicts.append(
                issue("range_invalid", "The plan ends before it starts.", field="date_to")
            )
        first, last = calc.month_of(draft.date_from), calc.month_of(draft.date_to)
        settings = await load_settings(self.session, org, project_id)
        if draft.currency != settings.currency:
            conflicts.append(
                issue(
                    "currency_mismatch",
                    f"The project plans in {settings.currency}, not {draft.currency}.",
                    field="currency",
                )
            )
        towers = {
            r.id
            for r in await self.session.execute(
                text("SELECT id FROM towers WHERE project_id = :p AND organization_id = :o"),
                {"p": project_id, "o": org},
            )
        }
        plan_ids = sorted({line.payment_plan_id for line in draft.lines}, key=str)
        stages = await payment_plan_stages(self.session, org, project_id, plan_ids)
        release = await stage_release_dates(self.session, org, project_id, plan_ids)
        unit_rows = {
            r.id: r
            for r in await self.session.execute(
                text(
                    "SELECT u.id, u.tower_id, u.unit_type_id, u.status, u.allocation FROM units u "
                    "WHERE u.project_id = :p AND u.organization_id = :o AND u.id = ANY(:ids)"
                ),
                {
                    "p": project_id,
                    "o": org,
                    "ids": [i.unit_id for i in draft.lines if i.unit_id is not None],
                },
            )
        }
        excluded: dict[uuid.UUID, str] = {}
        if exclude_plan is not None:
            excluded = {
                r.unit_id: r.reason
                for r in await self.session.execute(
                    text("SELECT unit_id, reason FROM sales_plan_exclusions WHERE plan_id = :p"),
                    {"p": exclude_plan},
                )
            }
        type_ids = {
            r.id
            for r in await self.session.execute(
                text("SELECT id FROM unit_types WHERE project_id = :p AND organization_id = :o"),
                {"p": project_id, "o": org},
            )
        }
        sources = {
            r.id
            for r in await self.session.execute(
                text("SELECT id FROM lead_sources WHERE organization_id = :o"), {"o": org}
            )
        }
        users = {
            r.id
            for r in await self.session.execute(
                text("SELECT id FROM users WHERE organization_id = :o"), {"o": org}
            )
        }
        if draft.owner_id not in users:
            conflicts.append(
                issue("owner_unknown", "The owner is not in this organization.", field="owner_id")
            )
        seen_units: set[uuid.UUID] = set()
        for i, line in enumerate(draft.lines):
            where = f"lines[{i}]"
            if calc.unit_value(to_calc(line)) < 0:
                conflicts.append(
                    issue(
                        "discount_too_large",
                        f"Line {i + 1}: the discount per flat is more than the flat's price "
                        "(area x rate plus premium).",
                        field=f"{where}.discount_per_unit",
                    )
                )
            if not first <= line.month <= last:
                conflicts.append(
                    issue(
                        "month_outside_plan",
                        "The month is outside the plan's dates.",
                        field=f"{where}.month",
                    )
                )
            if line.tower_id not in towers:
                conflicts.append(
                    issue(
                        "tower_unknown",
                        "The tower is not in this project.",
                        field=f"{where}.tower_id",
                    )
                )
            if line.payment_plan_id not in stages:
                conflicts.append(
                    issue(
                        "payment_plan_unavailable",
                        "The payment plan is not in this project or is turned off.",
                        field=f"{where}.payment_plan_id",
                    )
                )
            if line.unit_type_id and line.unit_type_id not in type_ids:
                conflicts.append(
                    issue(
                        "unit_type_unknown",
                        "The configuration is not in this project.",
                        field=f"{where}.unit_type_id",
                    )
                )
            if line.channel_id and line.channel_id not in sources:
                conflicts.append(
                    issue(
                        "channel_unknown", "The channel is not known.", field=f"{where}.channel_id"
                    )
                )
            if line.assignee_id and line.assignee_id not in users:
                conflicts.append(
                    issue(
                        "assignee_unknown",
                        "The assignee is not in this organization.",
                        field=f"{where}.assignee_id",
                    )
                )
            if line.unit_id is not None:
                unit = unit_rows.get(line.unit_id)
                if unit is None or unit.tower_id != line.tower_id:
                    conflicts.append(
                        issue(
                            "unit_unknown",
                            "The flat is not in this tower.",
                            field=f"{where}.unit_id",
                        )
                    )
                else:
                    if unit.status in ("booked", "registered"):
                        conflicts.append(
                            issue(
                                "unit_sold", "The flat is already sold.", field=f"{where}.unit_id"
                            )
                        )
                    if line.unit_id in excluded:
                        conflicts.append(
                            issue(
                                "unit_excluded",
                                f"The flat is excluded from this plan ({excluded[line.unit_id]}).",
                                field=f"{where}.unit_id",
                            )
                        )
                    if unit.allocation not in (None, "developer"):
                        conflicts.append(
                            issue(
                                "unit_restricted",
                                "The flat belongs to the landowner or others, not to sale.",
                                field=f"{where}.unit_id",
                            )
                        )
                if line.quantity != 1:
                    conflicts.append(
                        issue(
                            "specific_quantity",
                            "A named flat is planned once.",
                            field=f"{where}.quantity",
                        )
                    )
                if line.unit_id in seen_units:
                    conflicts.append(
                        issue(
                            "unit_repeated", "The flat is planned twice.", field=f"{where}.unit_id"
                        )
                    )
                seen_units.add(line.unit_id)
            elif draft.method == "specific":
                conflicts.append(
                    issue(
                        "unit_required",
                        "A plan by specific flats names each flat.",
                        field=f"{where}.unit_id",
                    )
                )
            if (
                draft.method == "configuration"
                and line.unit_id is None
                and line.unit_type_id is None
            ):
                warnings.append(
                    issue(
                        "configuration_missing",
                        "No configuration is named; any flat of the tower will fulfil it.",
                        "warning",
                        f"{where}.unit_type_id",
                    )
                )
        # Capacity: the plan cannot sell more flats than the tower still has to sell.
        planned: dict[uuid.UUID, int] = defaultdict(int)
        for line in draft.lines:
            planned[line.tower_id] += line.quantity
        free = {
            r.tower_id: int(r.free)
            for r in await self.session.execute(
                text(
                    "SELECT tower_id, count(*) AS free FROM units WHERE project_id = :p "
                    "AND organization_id = :o AND coalesce(allocation, 'developer') = 'developer' "
                    "AND status NOT IN ('booked', 'registered') GROUP BY tower_id"
                ),
                {"p": project_id, "o": org},
            )
        }
        for tower, qty in planned.items():
            if tower in towers and qty > free.get(tower, 0):
                conflicts.append(
                    issue(
                        "capacity_exceeded",
                        f"The plan sells {qty} flats of a tower that has {free.get(tower, 0)} left.",
                        field="lines",
                    )
                )
        overlapping = await self._overlap(
            org, project_id, draft.date_from, draft.date_to, exclude_plan
        )
        if overlapping:
            warnings.append(
                issue(
                    "overlaps_active_plan",
                    "An active plan covers some of these days; only its revision can replace it.",
                    "warning",
                    "date_from",
                )
            )
        for plan_id, found in stages.items():
            if sum((s.percent for s in found), Decimal(0)) != Decimal(100):
                warnings.append(
                    issue(
                        "plan_not_100",
                        "A payment plan's stages do not add up to 100%.",
                        "warning",
                        "payment_plan_id",
                        plan_id,
                    )
                )
        return Checked(
            lines=[_priced(to_calc(i)) for i in draft.lines],
            conflicts=conflicts,
            warnings=warnings,
            stages=stages,
            release=release,
        )

    async def _overlap(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        start: date,
        end: date,
        exclude: uuid.UUID | None,
    ) -> list[SalesPlan]:
        stmt = select(SalesPlan).where(
            SalesPlan.organization_id == org,
            SalesPlan.project_id == project_id,
            SalesPlan.status == "active",
            SalesPlan.date_from <= end,
            SalesPlan.date_to >= start,
        )
        if exclude is not None:
            stmt = stmt.where(SalesPlan.id != exclude)
        return list(await self.session.scalars(stmt))

    def _receipts(self, checked: Checked, draft: c.PlanDraft) -> list[c.ReceiptMonth]:
        plans = {pid: [_stage(s) for s in found] for pid, found in checked.stages.items()}
        plan = calc.receipts(
            checked.lines,
            plans,
            calc.month_of(draft.date_from),
            calc.month_of(draft.date_to),
            tower_plans=calc.tower_terms(
                plans, checked.release, {x.tower_id for x in checked.lines}
            ),
        )
        return [
            c.ReceiptMonth(month=m, booking=r.booking, aos=r.aos, clp=r.clp, total=r.total)
            for m, r in sorted(plan.months.items())
        ]

    # --- preview ---------------------------------------------------------------------------

    async def preview(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        draft: c.PlanDraft,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.PlanPreview]:
            checked = await self._check(org, project_id, draft)
            lines = [
                c.PlanLine(
                    id=uuid.uuid5(
                        NAMESPACE, f"{i}:{json.dumps(line.model_dump(mode='json'), sort_keys=True)}"
                    ),
                    **line.model_dump(),
                    sales_value=calc.line_value(checked.lines[i]),
                )
                for i, line in enumerate(draft.lines)
            ]
            return 200, c.PlanPreview(
                lines=lines,
                totals=_totals_dto(checked.lines),
                currency=draft.currency,
                receipts=self._receipts(checked, draft),
                conflicts=checked.conflicts,
                warnings=checked.warnings,
            )

        # A preview changes nothing: only its answer is kept, for a retry with the same key.
        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="sales_plan.preview",
            key=key,
            payload=draft.model_dump(mode="json"),
            work=work,
        )

    # --- writing ---------------------------------------------------------------------------

    def _snapshot(self, row: SalesPlan, lines: list[SalesPlanLine]) -> dict[str, Any]:
        return {
            "name": row.name,
            "date_from": row.date_from.isoformat(),
            "date_to": row.date_to.isoformat(),
            "currency": row.currency,
            "method": row.method,
            "status": row.status,
            "owner_id": str(row.owner_id),
            "scenario_id": str(row.scenario_id) if row.scenario_id else None,
            "baseline_id": str(row.baseline_id) if row.baseline_id else None,
            "lines": [_line_dto(i).model_dump(mode="json") for i in lines],
        }

    async def _save_version(
        self, caller: ModuleCaller, row: SalesPlan, action: str, reason: str | None
    ) -> None:
        """Every change takes the next version and keeps what the plan said at it."""
        lines = await self._lines(row.id)
        self.session.add(
            SalesPlanVersion(
                organization_id=row.organization_id,
                project_id=row.project_id,
                plan_id=row.id,
                version=row.version,
                status=row.status,
                snapshot=self._snapshot(row, lines),
                created_by=caller.context.actor_id,
            )
        )
        add_audit(
            self.session,
            caller.context,
            caller.client,
            project_id=row.project_id,
            source_type=SOURCE,
            source_id=row.id,
            source_version=row.version,
            action=action,
            reason=reason,
            detail={"status": row.status},
        )

    def _write_lines(self, row: SalesPlan, draft_lines: list[c.LineDraft]) -> None:
        for position, line in enumerate(draft_lines):
            self.session.add(
                SalesPlanLine(
                    organization_id=row.organization_id,
                    project_id=row.project_id,
                    plan_id=row.id,
                    position=position,
                    month=line.month,
                    tower_id=line.tower_id,
                    unit_id=line.unit_id,
                    unit_type_id=line.unit_type_id,
                    quantity=line.quantity,
                    area_per_unit_sqft=line.area_per_unit_sqft,
                    rate_per_sqft=line.rate_per_sqft,
                    premium_per_unit=line.premium_per_unit,
                    discount_per_unit=line.discount_per_unit,
                    payment_plan_id=line.payment_plan_id,
                    assignee_id=line.assignee_id,
                    channel_id=line.channel_id,
                    sales_value=calc.line_value(to_calc(line)),
                )
            )

    def _refuse_blocking(self, checked: Checked) -> None:
        blocking = [i for i in checked.conflicts if i.severity == "blocking"]
        if blocking:
            raise UnprocessableError(
                blocking[0].message,
                details=[i.model_dump(mode="json", exclude_none=True) for i in blocking],
            )

    async def conflicts_of(
        self, caller: ModuleCaller, project_id: uuid.UUID, draft: c.PlanDraft
    ) -> list[c.Issue]:
        """The blocking problems a draft has (capacity, unknown towers, dates), read only."""
        checked = await self._check(caller.organization_id, project_id, draft)
        return [i for i in checked.conflicts if i.severity == "blocking"]

    async def create_draft(
        self, caller: ModuleCaller, project_id: uuid.UUID, draft: c.PlanDraft
    ) -> c.Plan:
        """Check a draft and save it, without committing: the caller's transaction decides."""
        org = caller.organization_id
        checked = await self._check(org, project_id, draft)
        self._refuse_blocking(checked)
        row = SalesPlan(
            organization_id=org,
            project_id=project_id,
            name=draft.name,
            date_from=draft.date_from,
            date_to=draft.date_to,
            currency=draft.currency,
            owner_id=draft.owner_id,
            method=draft.method,
            scenario_id=draft.scenario_id,
            created_by=caller.context.actor_id,
        )
        self.session.add(row)
        await self.session.flush()
        self._write_lines(row, draft.lines)
        await self.session.flush()
        await self._save_version(caller, row, "created", None)
        return await self.dto(row, caller)

    async def create(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        draft: c.PlanDraft,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Plan]:
            return 201, await self.create_draft(caller, project_id, draft)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="sales_plan.create",
            key=key,
            payload=draft.model_dump(mode="json"),
            work=work,
        )

    async def update(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        plan_id: uuid.UUID,
        patch: c.PlanUpdate,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Plan]:
            row = await self._row(org, project_id, plan_id, lock=True)
            if row.version != patch.expected_version:
                raise StaleVersionError
            if row.status not in EDITABLE:
                raise ConflictError(
                    "Only a draft or returned plan can be edited; revise an active plan instead."
                )
            current = await self._lines(row.id)
            merged = c.PlanDraft(
                name=patch.name or row.name,
                date_from=patch.date_from or row.date_from,
                date_to=patch.date_to or row.date_to,
                currency=patch.currency or row.currency,
                owner_id=patch.owner_id or row.owner_id,
                method=patch.method or row.method,
                scenario_id=patch.scenario_id or row.scenario_id,
                lines=patch.lines
                if patch.lines is not None
                else [
                    c.LineDraft(**_line_dto(i).model_dump(exclude={"id", "sales_value"}))
                    for i in current
                ],
            )
            checked = await self._check(org, project_id, merged, exclude_plan=row.id)
            self._refuse_blocking(checked)
            row.name, row.date_from, row.date_to = merged.name, merged.date_from, merged.date_to
            row.currency, row.owner_id, row.method = merged.currency, merged.owner_id, merged.method
            row.scenario_id = merged.scenario_id
            if patch.lines is not None:
                await self.session.execute(
                    text("DELETE FROM sales_plan_lines WHERE plan_id = :p"), {"p": row.id}
                )
                self._write_lines(row, merged.lines)
            row.version += 1
            row.status = "draft"
            row.approval_request_id = None
            await self.session.flush()
            await self._save_version(caller, row, "updated", None)
            return 200, await self.dto(row, caller)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"sales_plan.update.{plan_id}",
            key=key,
            payload=patch.model_dump(mode="json"),
            work=work,
        )

    # --- actions -----------------------------------------------------------------------------

    async def act(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        plan_id: uuid.UUID,
        body: c.PlanAction,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Plan]:
            row = await self._row(org, project_id, plan_id, lock=True)
            if body.action not in ACTION_PERMISSION or not caller.can(
                ACTION_PERMISSION[body.action]
            ):
                raise ForbiddenError
            if row.version != body.expected_version:
                raise StaleVersionError
            if body.action not in STATE_ACTIONS.get(row.status, ()):
                raise ConflictError(f"A {row.status} plan cannot be {past(body.action)}.")
            if body.action in ("return", "reject") and not body.reason:
                raise UnprocessableError("Give a reason for this decision.")
            handler = getattr(self, f"_do_{body.action}")
            result: SalesPlan = await handler(caller, row, body)
            return 200, await self.dto(result, caller)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"sales_plan.act.{plan_id}",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def _bump(
        self, caller: ModuleCaller, row: SalesPlan, action: str, reason: str | None
    ) -> None:
        row.version += 1
        await self.session.flush()
        await self._save_version(caller, row, action, reason)

    async def _do_submit(
        self, caller: ModuleCaller, row: SalesPlan, body: c.PlanAction
    ) -> SalesPlan:
        lines = await self._lines(row.id)
        if not lines:
            raise UnprocessableError("A plan with no lines cannot be submitted.")
        draft = c.PlanDraft(
            name=row.name,
            date_from=row.date_from,
            date_to=row.date_to,
            currency=row.currency,
            owner_id=row.owner_id,
            method=row.method,
            scenario_id=row.scenario_id,
            lines=[
                c.LineDraft(**_line_dto(i).model_dump(exclude={"id", "sales_value"})) for i in lines
            ],
        )
        self._refuse_blocking(
            await self._check(caller.organization_id, row.project_id, draft, exclude_plan=row.id)
        )
        if not await has_workflow(
            self.session, caller.organization_id, row.project_id, SubjectType.SALES_PLAN
        ):
            raise ApprovalUnavailableError
        row.status = "submitted"
        row.submitted_by = caller.context.actor_id
        row.version += 1
        row.approval_request_id = await request_approval(
            self.session,
            caller.context,
            caller.client,
            row.project_id,
            subject=SubjectType.SALES_PLAN,
            source_type=SOURCE,
            source_id=row.id,
            source_version=row.version,
            reference=f"Sales plan: {row.name} (v{row.version})",
            note=body.reason,
        )
        await open_action(
            self.session,
            organization_id=row.organization_id,
            project_id=row.project_id,
            kind="sales_plan_review",
            source_type=SOURCE,
            source_id=row.id,
            message=f"Review the sales plan '{row.name}' (version {row.version}).",
            requested_by=caller.context.actor_id,
        )
        await self.session.flush()
        await self._save_version(caller, row, "submitted", body.reason)
        return row

    async def _decide(
        self, caller: ModuleCaller, row: SalesPlan, body: c.PlanAction, kind: str
    ) -> SalesPlan:
        """Approve, return or reject through the approval engine (assigned level, no
        self-approval); its hook then changes this plan in the same transaction."""
        if row.approval_request_id is None:
            raise ApprovalUnavailableError
        await route_decision(
            self.session,
            caller,
            project_id=row.project_id,
            source_type=SOURCE,
            source_id=row.id,
            version=row.version,
            approval_request_id=row.approval_request_id,
            submitted_by=row.submitted_by,
            kind=kind,
            body_request_id=body.approval_request_id,
            reason=body.reason,
        )
        await self.session.refresh(row)
        return row

    async def _do_approve(
        self, caller: ModuleCaller, row: SalesPlan, body: c.PlanAction
    ) -> SalesPlan:
        return await self._decide(caller, row, body, "approve")

    async def _do_return(
        self, caller: ModuleCaller, row: SalesPlan, body: c.PlanAction
    ) -> SalesPlan:
        return await self._decide(caller, row, body, "return")

    async def _do_reject(
        self, caller: ModuleCaller, row: SalesPlan, body: c.PlanAction
    ) -> SalesPlan:
        return await self._decide(caller, row, body, "reject")

    async def _do_cancel(
        self, caller: ModuleCaller, row: SalesPlan, body: c.PlanAction
    ) -> SalesPlan:
        row.status = "cancelled"
        await self._bump(caller, row, "cancelled", body.reason)
        return row

    async def _do_complete(
        self, caller: ModuleCaller, row: SalesPlan, body: c.PlanAction
    ) -> SalesPlan:
        row.status = "completed"
        await self._bump(caller, row, "completed", body.reason)
        return row

    async def _do_revise(
        self, caller: ModuleCaller, row: SalesPlan, body: c.PlanAction
    ) -> SalesPlan:
        """Copy an active plan into a new draft that points at the approved baseline."""
        if not body.reason or not body.reason.strip():
            raise UnprocessableError("Give the reason for the revision.")
        lines = await self._lines(row.id)
        root = row.baseline_id or row.id
        copy = SalesPlan(
            organization_id=row.organization_id,
            project_id=row.project_id,
            name=row.name,
            date_from=row.date_from,
            date_to=row.date_to,
            currency=row.currency,
            owner_id=row.owner_id,
            method=row.method,
            scenario_id=row.scenario_id,
            baseline_id=root,
            created_by=caller.context.actor_id,
        )
        self.session.add(copy)
        await self.session.flush()
        self._write_lines(
            copy,
            [c.LineDraft(**_line_dto(i).model_dump(exclude={"id", "sales_value"})) for i in lines],
        )
        await self.session.flush()
        await self._save_version(caller, copy, "revised_from", body.reason)
        add_audit(
            self.session,
            caller.context,
            caller.client,
            project_id=row.project_id,
            source_type=SOURCE,
            source_id=row.id,
            source_version=row.version,
            action="revision_started",
            reason=body.reason,
            detail={"revision_id": str(copy.id)},
        )
        return copy

    async def _do_activate(
        self, caller: ModuleCaller, row: SalesPlan, body: c.PlanAction
    ) -> SalesPlan:
        org, project_id = row.organization_id, row.project_id
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 1))"),
            {"k": f"sales-plan-activate:{org}:{project_id}"},
        )
        family = row.baseline_id or row.id
        for other in await self._overlap(org, project_id, row.date_from, row.date_to, row.id):
            if (other.baseline_id or other.id) != family:
                raise ConflictError("Another active plan covers some of these days.")
            other.status = "superseded"
            await self.session.flush()
            await self.session.execute(
                text("DELETE FROM sales_targets WHERE plan_id = :p"), {"p": other.id}
            )
            other.version += 1
            await self.session.flush()
            await self._save_version(caller, other, "superseded", f"replaced by {row.id}")
        row.status = "active"
        row.activated_at = datetime.now(UTC)
        try:
            await self.session.flush()
        except IntegrityError as exc:
            raise ConflictError("Another active plan covers some of these days.") from exc
        await self._publish(caller, row)
        await self._bump(caller, row, "activated", body.reason)
        await self.rematch(org, project_id, row.id)
        return row

    async def _publish(self, caller: ModuleCaller, row: SalesPlan) -> None:
        """Write the plan's tower and month totals to the legacy ``sales_targets`` and take
        ownership of those cells. A cell edited by hand before is overwritten, and said so in the
        audit trail."""
        lines = await self._lines(row.id)
        cells: dict[tuple[uuid.UUID, date], list[SalesPlanLine]] = defaultdict(list)
        for line in lines:
            cells[(line.tower_id, line.month)].append(line)
        replaced: list[str] = []
        for (tower, month), items in cells.items():
            units = sum(i.quantity for i in items)
            base = sum(
                (i.quantity * i.area_per_unit_sqft * i.rate_per_sqft for i in items), Decimal(0)
            )
            area = sum((i.quantity * i.area_per_unit_sqft for i in items), Decimal(0))
            rate = calc.weighted_rate(base, area)
            old = (
                await self.session.execute(
                    text(
                        "SELECT target_units, avg_price, plan_id FROM sales_targets "
                        "WHERE tower_id = :t AND month = :m"
                    ),
                    {"t": tower, "m": month},
                )
            ).first()
            if old is not None and old.plan_id is None:
                replaced.append(f"{tower}:{month:%Y-%m}={old.target_units}")
            await self.session.execute(
                text(
                    "INSERT INTO sales_targets (id, organization_id, project_id, tower_id, month,"
                    " target_units, avg_price, plan_id, updated_by) VALUES (gen_random_uuid(), :o,"
                    " :p, :t, :m, :u, :r, :plan, :by) ON CONFLICT (tower_id, month) DO UPDATE SET"
                    " target_units = EXCLUDED.target_units, avg_price = EXCLUDED.avg_price,"
                    " plan_id = EXCLUDED.plan_id, updated_by = EXCLUDED.updated_by,"
                    " updated_at = now()"
                ),
                {
                    "o": row.organization_id,
                    "p": row.project_id,
                    "t": tower,
                    "m": month,
                    "u": units,
                    "r": rate,
                    "plan": row.id,
                    "by": caller.context.actor_id,
                },
            )
        if replaced:
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=row.project_id,
                source_type=SOURCE,
                source_id=row.id,
                source_version=row.version,
                action="targets_took_over_legacy",
                detail={"cells": ", ".join(replaced)[:190]},
            )

    # --- fulfilment and performance ---------------------------------------------------------

    async def _bookings(
        self, org: uuid.UUID, project_id: uuid.UUID, first: date, last: date
    ) -> list[calc.Booking]:
        rows = await self.session.execute(
            text(
                "SELECT b.id, u.tower_id, b.unit_id, u.unit_type_id, b.status, b.agreement_value,"
                " b.booked_on, b.sales_executive_id FROM bookings b"
                " JOIN units u ON u.id = b.unit_id"
                " WHERE b.project_id = :p AND b.organization_id = :o"
                " AND b.booked_on >= :a AND b.booked_on < :z"
            ),
            {"p": project_id, "o": org, "a": first, "z": calc.add_months(calc.month_of(last), 1)},
        )
        return [
            calc.Booking(
                id=r.id,
                tower_id=r.tower_id,
                month=calc.month_of(r.booked_on),
                unit_id=r.unit_id,
                unit_type_id=r.unit_type_id,
                cancelled=r.status == "cancelled",
                agreement_value=r.agreement_value,
                assignee_id=r.sales_executive_id,
            )
            for r in rows
        ]

    async def rematch(self, org: uuid.UUID, project_id: uuid.UUID, plan_id: uuid.UUID) -> int:
        """Record which booking fulfils which plan line. Safe to run again: the same bookings give
        the same links, and a cancelled booking's link stays, marked cancelled."""
        plan = await self._row(org, project_id, plan_id)
        rows = await self._lines(plan.id)
        lines = [_row_to_calc(i) for i in rows]
        bookings = await self._bookings(
            org, project_id, calc.month_of(plan.date_from), plan.date_to
        )
        links = calc.match_bookings(lines, bookings)
        by_id = {b.id: b for b in bookings}
        for link in links:
            b = by_id[link.booking_id]
            line = rows[link.line_index] if link.line_index is not None else None
            await self.session.execute(
                text(
                    "INSERT INTO sales_plan_fulfilments (id, organization_id, project_id, plan_id,"
                    " booking_id, line_id, tower_id, month, match_kind, state, agreement_value,"
                    " assignee_id, channel_id) VALUES (gen_random_uuid(), :o, :p, :plan, :b, :l,"
                    " :t, :m, :k, :s, :v, :a, :c) ON CONFLICT (plan_id, booking_id) DO UPDATE SET"
                    " line_id = EXCLUDED.line_id, match_kind = EXCLUDED.match_kind,"
                    " state = EXCLUDED.state, agreement_value = EXCLUDED.agreement_value,"
                    " assignee_id = EXCLUDED.assignee_id, channel_id = EXCLUDED.channel_id,"
                    " updated_at = now()"
                ),
                {
                    "o": org,
                    "p": project_id,
                    "plan": plan.id,
                    "b": b.id,
                    "l": line.id if line else None,
                    "t": link.tower_id,
                    "m": link.month,
                    "k": link.match_kind,
                    "s": link.state,
                    "v": b.agreement_value,
                    "a": (line.assignee_id if line and line.assignee_id else b.assignee_id),
                    "c": line.channel_id if line else None,
                },
            )
        return len(links)

    async def performance(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        plan_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        tower_id: uuid.UUID | None,
        month: date | None,
        assignee_id: uuid.UUID | None,
        channel_id: uuid.UUID | None,
    ) -> c.PerformancePage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        plan = await self._row(org, project_id, plan_id)
        current = [_row_to_calc(i) for i in await self._lines(plan.id)]
        base_lines = current
        if plan.baseline_id is not None:
            base_lines = [_row_to_calc(i) for i in await self._lines(plan.baseline_id)]
        first, last = calc.month_of(plan.date_from), calc.month_of(plan.date_to)
        bookings = await self._bookings(org, project_id, first, last)
        if assignee_id is not None or channel_id is not None:
            allowed = await self._credited(plan.id, assignee_id, channel_id)
            bookings = [b for b in bookings if b.id in allowed]
        rows = calc.performance(
            baseline=base_lines, current=current, bookings=bookings, first=first, last=last
        )
        rows = [
            r
            for r in rows
            if (tower_id is None or r.tower_id == tower_id)
            and (month is None or r.month == calc.month_of(month))
        ]
        rows.sort(key=lambda r: (r.month, str(r.tower_id)))
        after = decode_cursor(cursor, 2)
        if after:
            rows = [
                r for r in rows if (r.month.isoformat(), str(r.tower_id)) > (after[0], after[1])
            ]
        page = rows[:limit]
        nxt = (
            encode_cursor(page[-1].month.isoformat(), page[-1].tower_id)
            if len(rows) > limit
            else None
        )
        return c.PerformancePage(
            items=[
                c.SalesPlanPerformance(
                    tower_id=r.tower_id,
                    month=r.month,
                    baseline=r.baseline,
                    carry=r.carry,
                    revised=r.revised,
                    actual=r.actual,
                    variance=r.variance,
                    currency=plan.currency,
                    sales_target=r.sales_target,
                    sales_actual=r.sales_actual,
                    booking_ids=list(r.booking_ids),
                )
                for r in page
            ],
            next_cursor=nxt,
        )

    async def _credited(
        self, plan_id: uuid.UUID, assignee: uuid.UUID | None, channel: uuid.UUID | None
    ) -> set[uuid.UUID]:
        """Bookings credited to one salesperson or channel. Each booking is linked once, so it is
        never credited twice."""
        stmt = select(SalesPlanFulfilment.booking_id).where(
            SalesPlanFulfilment.plan_id == plan_id, SalesPlanFulfilment.state == "matched"
        )
        if assignee is not None:
            stmt = stmt.where(SalesPlanFulfilment.assignee_id == assignee)
        if channel is not None:
            stmt = stmt.where(SalesPlanFulfilment.channel_id == channel)
        return set(await self.session.scalars(stmt))


async def _apply_decision(
    session: AsyncSession,
    auth: AuthContext,
    client: ClientInfo,
    binding: PlanningApprovalBinding,
    outcome: str,
    comment: str | None,
) -> None:
    """The approval engine decided a sales plan: change the plan in the same transaction."""
    row = await session.scalar(
        select(SalesPlan)
        .where(
            SalesPlan.id == binding.source_id,
            SalesPlan.organization_id == binding.organization_id,
        )
        .with_for_update()
    )
    if row is None or row.status != "submitted" or row.version != binding.source_version:
        raise ConflictError("The plan changed after it was submitted for approval.")
    if row.approval_request_id != binding.approval_request_id:
        raise ConflictError("This approval request is no longer the plan's.")
    row.status = outcome
    if outcome == "approved":
        row.approved_by = auth.actor_id
    row.version += 1
    binding.applied_at = datetime.now(UTC)
    await session.flush()
    lines = list(
        await session.scalars(
            select(SalesPlanLine)
            .where(SalesPlanLine.plan_id == row.id)
            .order_by(SalesPlanLine.position)
        )
    )
    snapshot = {
        "status": row.status,
        "name": row.name,
        "lines": [_line_dto(i).model_dump(mode="json") for i in lines],
    }
    session.add(
        SalesPlanVersion(
            organization_id=row.organization_id,
            project_id=row.project_id,
            plan_id=row.id,
            version=row.version,
            status=row.status,
            snapshot=snapshot,
            created_by=auth.actor_id,
        )
    )
    add_audit(
        session,
        auth,
        client,
        project_id=row.project_id,
        source_type=SOURCE,
        source_id=row.id,
        source_version=row.version,
        action=f"approval_{outcome}",
        reason=comment,
    )
    await close_action(
        session,
        organization_id=row.organization_id,
        project_id=row.project_id,
        kind="sales_plan_review",
        source_id=row.id,
        actor_id=auth.actor_id,
    )
    if outcome == "approved":
        # Final approval: the marketing budget is drafted from it, in this same transaction's outbox.
        session.add(
            CRMDomainEventOutbox(
                organization_id=row.organization_id,
                project_id=row.project_id,
                event_type="sales_plan.approved",
                entity_type="sales_plan",
                entity_id=row.id,
                payload={"version": row.version, "actor_id": str(auth.actor_id)},
                status="pending",
                next_attempt_at=datetime.now(UTC),
            )
        )


register_applier(SOURCE, _apply_decision)
