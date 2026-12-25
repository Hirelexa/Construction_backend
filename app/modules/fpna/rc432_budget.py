"""RC4.3.2: unused-budget policies, month-end recommendations and the annual reconciliation (D-14).

Policies are enforced inside every budget movement (``budget_policy.check``); nothing here moves money.
A recommendation is a suggestion with its figures, an owner and an expiry; converting it makes a **draft**
request that goes through the ordinary approval. Retain and surrender are the existing reserve and lapse
movements under a policy; the preview here builds that movement and the ordinary operations carry it.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import Field
from sqlalchemy import case, func, select

from app.core.errors import (
    AppError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    UnprocessableError,
)
from app.modules.auth.dependencies import ModuleCaller
from app.modules.fpna import authority as ledger
from app.modules.fpna import budget_policy as bp
from app.modules.fpna import calc
from app.modules.fpna.contract import Rc4Leg, Rc4MoveInput, Rc4Plan, Rc4PlanPage
from app.modules.fpna.models import (
    FpnaAdjustment,
    FpnaAdjustmentLeg,
    FpnaAuthorityLedger,
    FpnaBudgetPolicy,
    FpnaBudgetRecommendation,
    FpnaCarryExtension,
    FpnaPlan,
    FpnaPlanLine,
)
from app.modules.fpna.rc432 import Money, Rc432, Rc432PolicyAction, Reason
from app.modules.fpna.rc432_reads import ReadsMixin
from app.modules.planhub.errors import StaleVersionError
from app.modules.planhub.idempotency import Stored

Action = Literal[
    "carry_forward", "redistribute", "transfer", "retain", "reserve", "surrender", "lapse"
]


class Rc432BudgetPolicyInput(Rc432):
    name: str = Field(min_length=3, max_length=120)
    project_id: uuid.UUID | None = None
    department_id: uuid.UUID | None = None
    eligible_category_ids: list[uuid.UUID] = Field(default_factory=list, max_length=200)
    actions_allowed: list[Action] = Field(min_length=1)
    carry_cap_percent: str | None = Field(
        default=None, pattern=r"^(0|[1-9][0-9]{0,2})(\.[0-9]{1,4})?$"
    )
    carry_cap_amount: Money | None = None
    expiry_months: int | None = Field(default=None, ge=1, le=60)
    same_year_only: bool = True
    max_months_ahead: int | None = Field(default=None, ge=0, le=36)
    effective_from: date
    expires_on: date | None = None
    reason: Reason


class Rc432BudgetPolicy(Rc432):
    id: uuid.UUID
    version: int
    status: Literal["draft", "active", "retired"]
    name: str
    project_id: uuid.UUID | None
    department_id: uuid.UUID | None
    eligible_category_ids: list[uuid.UUID]
    actions_allowed: list[Action]
    carry_cap_percent: str | None
    carry_cap_amount: str | None
    expiry_months: int | None
    same_year_only: bool
    max_months_ahead: int | None
    effective_from: date
    expires_on: date | None
    created_by: uuid.UUID | None
    actions: list[Literal["activate", "retire"]]


class Rc432BudgetPolicyPage(Rc432):
    items: list[Rc432BudgetPolicy]
    next_cursor: str | None


class Rc432Evidence(Rc432):
    metric: str
    value: str
    unit: str
    period: str


class Rc432Recommendation(Rc432):
    id: uuid.UUID
    version: int
    kind: Literal["unused_budget", "overspend", "projected_overrun", "month_end", "carry_expiry"]
    project_id: uuid.UUID
    plan_id: uuid.UUID | None
    department_id: uuid.UUID | None
    month: str
    amount: str
    suggested_action: Literal[
        "carry_forward", "redistribute", "transfer", "retain", "surrender", "lapse", "review"
    ]
    explanation: str
    evidence: list[Rc432Evidence]
    assigned_role: str
    status: Literal["open", "converted", "dismissed", "expired"]
    expires_at: datetime
    linked_request_id: uuid.UUID | None
    actions: list[Literal["convert", "dismiss"]]


class Rc432RecommendationPage(Rc432):
    items: list[Rc432Recommendation]
    next_cursor: str | None


class Rc432RecommendationAction(Rc432):
    expected_version: int = Field(ge=1)
    action: Literal["convert", "dismiss"]
    target_action: Literal["carry_forward", "retain", "surrender", "lapse", "none"]
    reason: Reason


class Rc432UnusedInput(Rc432):
    plan_id: uuid.UUID
    line_key: uuid.UUID
    month: str = Field(pattern="^[0-9]{4}-(0[1-9]|1[0-2])$")
    kind: Literal["retain", "reserve", "surrender", "lapse"]
    amount: Money
    reason: Reason
    recommendation_id: uuid.UUID | None = None


class Rc432UnusedPreview(Rc432):
    valid: bool
    available_before: str
    available_after: str
    transferable: str
    policy_id: uuid.UUID | None
    blockers: list[str]
    no_cash_effect: bool
    data: Rc4MoveInput | None
    label: Literal["retain", "reserve", "surrender", "lapse", "pool_release"] = "retain"
    effect: Literal["record_only", "movement"] = "movement"
    pool_after: str | None = None
    # Deprecated, removed in a later release: the pool-release preview used to report ``label="surrender"``.
    # It now reports ``pool_release`` (the ledger's name for it); this carries the old value for clients that
    # still read it, and is None on every other preview. Marked deprecated in the schema only: Field(deprecated=...)
    # would warn on attribute access, which the suite turns into an error.
    legacy_label: Literal["surrender"] | None = Field(
        default=None,
        description="Deprecated, removed in a later release: the old label of a pool-release preview. Read `label`.",
        json_schema_extra={"deprecated": True},
    )


def _bp_scope(body: Rc432BudgetPolicyInput, project_id: uuid.UUID) -> None:
    """A budget policy is the organization's or this project's: it is listed and acted on only from there, so
    another project (of any organization) is refused before it can be stored out of everyone's reach."""
    if body.project_id is not None and body.project_id != project_id:
        raise UnprocessableError("A budget policy is organization-wide or for this project.")


class Rc432PoolReleaseInput(Rc432):
    plan_id: uuid.UUID
    line_key: uuid.UUID
    month: str = Field(pattern="^[0-9]{4}-(0[1-9]|1[0-2])$")
    amount: Money
    reason: Reason


class Rc432LedgerEntry(Rc432):
    id: uuid.UUID
    entry: Literal[
        "retain", "reserve", "surrender", "lapse", "pool_release", "carry_forward", "redistribute"
    ]
    amount: str
    pool_effect: str
    adjustment_id: uuid.UUID | None
    plan_id: uuid.UUID | None
    line_key: uuid.UUID | None
    month: str | None
    department_id: uuid.UUID | None
    reason: str
    on: date
    created_by: uuid.UUID | None


class Rc432BudgetPool(Rc432):
    balance: str
    asked_for: str
    available: str
    entries: list[Rc432LedgerEntry]
    next_cursor: str | None


class Rc432CarryEvent(Rc432):
    event: Literal["created", "warned", "expired", "released", "closed", "extended"]
    amount: str
    on: date
    detail: str | None


class Rc432CarryBalance(Rc432):
    id: uuid.UUID
    plan_id: uuid.UUID
    line_key: uuid.UUID
    department_id: uuid.UUID | None
    source_month: str
    destination_month: str
    original_allocation: str
    carried_amount: str
    consumed_amount: str
    reserved_amount: str
    remaining_carried_balance: str
    frozen_amount: str
    expiry_date: date
    original_expiry_date: date
    expiry_status: Literal["active", "expiring_soon", "expired", "closed"]
    policy_id: uuid.UUID | None
    policy_version: int | None
    events: list[Rc432CarryEvent]
    extensions: list["Rc432CarryExtension"] = []


class Rc432CarryExtension(Rc432):
    id: uuid.UUID
    balance_id: uuid.UUID
    status: Literal["pending", "approved", "rejected"]
    from_expires_on: date
    to_expires_on: date
    reason: str
    requested_by: uuid.UUID | None
    decided_by: uuid.UUID | None
    decision_reason: str | None
    decided_on: date | None


class Rc432ExtensionRequest(Rc432):
    to_expires_on: date
    reason: Reason


class Rc432ExtensionDecision(Rc432):
    action: Literal["approve", "reject"]
    reason: Reason


class Rc432CarryBalancePage(Rc432):
    items: list[Rc432CarryBalance]
    next_cursor: str | None


class Rc432ReconMonth(Rc432):
    month: str
    original: str
    revised: str
    consumed: str
    committed: str
    available: str
    pending_adjustments: str


class Rc432Reconciliation(Rc432):
    plan_id: uuid.UUID
    original_total: str
    revised_total: str
    adjustments_net: str
    annual_unchanged: bool
    pool_balance: str = "0.00"
    external_change: str = "0.00"
    months: list[Rc432ReconMonth]
    differences: list[str]


def _move_for(
    kind: str,
    plan: FpnaPlan,
    line_key: uuid.UUID,
    month: str,
    amount: Decimal,
    reason: str,
    *,
    dest: str | None = None,
) -> Rc4MoveInput:
    neg = Rc4Leg(
        plan_id=plan.id,
        line_key=line_key,
        month=month,
        delta=calc.text(-amount),
        expected_version=plan.version,
    )
    if kind == "carry_forward":
        assert dest is not None
        pos = Rc4Leg(
            plan_id=plan.id,
            line_key=line_key,
            month=dest,
            delta=calc.text(amount),
            expected_version=plan.version,
        )
        return Rc4MoveInput(
            kind="carry_next",
            reason=reason,
            legs=[neg, pos],
            reserve_delta="0.00",
            authority_delta="0.00",
        )
    if kind == "retain":
        return Rc4MoveInput(
            kind="reserve",
            reason=reason,
            legs=[neg],
            reserve_delta=calc.text(amount),
            authority_delta="0.00",
        )
    return Rc4MoveInput(
        kind="lapse",
        reason=reason,
        legs=[neg],
        reserve_delta="0.00",
        authority_delta=calc.text(-amount),
    )


def may_approve_policy(caller: ModuleCaller) -> bool:
    """Decision (4): a Policy Administrator prepares unused-budget policies (fpna_policy:manage); the
    Finance Head approves and activates them with the budget decision grant, never their own draft."""
    return caller.can("fpna_budget:act")


def _has_line_in(allowed: frozenset[uuid.UUID]) -> Any:
    """The budget has at least one line of these departments (none for an empty set)."""
    return (
        select(FpnaPlanLine.id)
        .where(FpnaPlanLine.plan_id == FpnaPlan.id, FpnaPlanLine.department_id.in_(list(allowed)))
        .exists()
    )


class BudgetMixin2(ReadsMixin):
    # --- D-09: a department person's slice of a budget that spans departments -------------------
    #
    # The approved rule is "separate departmental budgets with consolidated management reporting;
    # protect mixed-department records", and a department person's overview and budget register must
    # agree. A budget whose lines span departments is therefore *read* by a limited person as their
    # slice only: the lines of their departments, the total of those lines and no actions. The other
    # departments' lines and amounts are never returned, and every write (act, revise, versions,
    # movements, retain, reconciliation) keeps closing the whole record (``_plan`` is unchanged), so a
    # limited person can neither see nor change another department's money. The same slice feeds the
    # overview and the use of budget, which already count only the person's departments' lines, so the
    # list, the detail, the overview and the utilization give the same figure for the same filters.

    async def _plans_for(
        self,
        caller: ModuleCaller,
        project_ids: list[uuid.UUID],
        plan_id: uuid.UUID | None,
        start: date,
        end: date,
    ) -> list[FpnaPlan]:
        allowed = await self.dept_scope(caller, project_ids[0])
        if allowed is None:
            return await super()._plans_for(caller, project_ids, plan_id, start, end)
        stmt = select(FpnaPlan).where(
            FpnaPlan.project_id.in_(project_ids),
            FpnaPlan.organization_id == caller.organization_id,
            _has_line_in(allowed),  # a budget with none of their lines is not theirs at all
        )
        if plan_id is not None:
            stmt = stmt.where(
                FpnaPlan.id == plan_id,
                FpnaPlan.status.in_(
                    ("draft", "submitted", "returned", "approved", "active", "superseded", "closed")
                ),
            )
        else:
            stmt = stmt.where(FpnaPlan.status == "active")
        rows = [
            p
            for p in await self.session.scalars(stmt.order_by(FpnaPlan.fiscal_start, FpnaPlan.id))
            if calc.add_months(p.fiscal_start, 12) > start and p.fiscal_start <= end
        ]
        if plan_id is not None and not rows:
            raise NotFoundError("Budget not found.")
        return (
            rows  # every caller keeps only the lines of ``allowed`` (overview, utilization, export)
        )

    async def slice_dto(
        self, caller: ModuleCaller, row: FpnaPlan, allowed: frozenset[uuid.UUID]
    ) -> Rc4Plan:
        """The budget as a limited person may read it: their departments' lines only."""
        dto = await self.plan_dto(caller, row)
        mine = [ln for ln in dto.data.lines if ln.dimensions.department_id in allowed]
        if len(mine) == len(dto.data.lines):
            return dto
        total = sum((Decimal(ln.annual) for ln in mine), Decimal(0))
        return dto.model_copy(
            update={
                "data": dto.data.model_copy(update={"lines": mine}),
                "total": calc.text(total),
                "actions": [],  # read only: deciding it would decide the other departments' lines
            }
        )

    async def rc4_get_budget(
        self, caller: ModuleCaller, project_id: uuid.UUID, id: uuid.UUID
    ) -> Rc4Plan:
        allowed = await self.dept_scope(caller, project_id)
        if allowed is None:
            return await super().rc4_get_budget(caller, project_id, id)
        await self.project(caller, project_id)
        row = await self.session.scalar(
            select(FpnaPlan).where(
                FpnaPlan.id == id,
                FpnaPlan.project_id == project_id,
                FpnaPlan.organization_id == caller.organization_id,
                _has_line_in(allowed),
            )
        )
        if row is None:
            raise NotFoundError("Budget not found.")
        return await self.slice_dto(caller, row, allowed)

    async def rc4_list_budgets(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        fiscal_start: date,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> Rc4PlanPage:
        allowed = await self.dept_scope(caller, project_id)
        if allowed is None:
            return await super().rc4_list_budgets(
                caller, project_id, fiscal_start=fiscal_start, status=status, cursor=cursor, limit=limit
            )  # fmt: skip
        await self.project(caller, project_id)
        stmt = select(FpnaPlan).where(
            FpnaPlan.project_id == project_id,
            FpnaPlan.organization_id == caller.organization_id,
            FpnaPlan.fiscal_start == fiscal_start,
            _has_line_in(allowed),
        )
        if status:
            stmt = stmt.where(FpnaPlan.status == status)
        rows = list(
            await self.session.scalars(
                self.keyset(stmt, FpnaPlan.created_at, FpnaPlan.id, cursor, limit)
            )
        )
        return Rc4PlanPage(
            items=[await self.slice_dto(caller, r, allowed) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    # --- policies ---------------------------------------------------------------------------------

    def bp_dto(
        self, caller: ModuleCaller, p: FpnaBudgetPolicy, *, limited: bool = False
    ) -> Rc432BudgetPolicy:
        """``limited``: a department-limited reader sees the policy's rules only, with no actions and no
        preparer (who made a policy is not theirs to read)."""
        acts: list[Literal["activate", "retire"]] = []
        preparer = (p.edited_by or p.created_by) == caller.context.actor_id
        if p.status == "draft" and may_approve_policy(caller) and not preparer:
            acts.append("activate")
        if (
            p.status == "draft" and (caller.can("fpna_policy:manage") or may_approve_policy(caller))
        ) or (p.status == "active" and may_approve_policy(caller)):
            acts.append(
                "retire"
            )  # a draft: the preparer's withdrawal or a rejection; an active one: the approver
        return Rc432BudgetPolicy(
            id=p.id, version=p.version, status=p.status, name=p.name, project_id=p.project_id, department_id=p.department_id,
            eligible_category_ids=[uuid.UUID(str(x)) for x in p.eligible_category_ids], actions_allowed=list(p.actions_allowed),
            carry_cap_percent=None if p.carry_cap_percent is None else str(p.carry_cap_percent.normalize()),
            carry_cap_amount=None if p.carry_cap_amount is None else calc.text(p.carry_cap_amount), expiry_months=p.expiry_months,
            same_year_only=p.same_year_only, max_months_ahead=p.max_months_ahead, effective_from=p.effective_from,
            expires_on=p.expires_on, created_by=None if limited else p.created_by, actions=[] if limited else acts,
        )  # fmt: skip

    async def _bpolicy(
        self, caller: ModuleCaller, project_id: uuid.UUID, pid: uuid.UUID, *, lock: bool = False
    ) -> FpnaBudgetPolicy:
        """A policy that applies on this project: organization-wide or this project's own."""
        stmt = select(FpnaBudgetPolicy).where(
            FpnaBudgetPolicy.id == pid,
            FpnaBudgetPolicy.organization_id == caller.organization_id,
            FpnaBudgetPolicy.project_id.is_(None) | (FpnaBudgetPolicy.project_id == project_id),
        )
        row = await self.session.scalar(stmt.with_for_update() if lock else stmt)
        if row is None:
            raise NotFoundError("Budget policy not found.")
        return row

    async def _bp_conflicts(
        self, caller: ModuleCaller, body: Rc432BudgetPolicyInput, exclude: uuid.UUID | None
    ) -> None:
        if body.expires_on is not None and body.expires_on < body.effective_from:
            raise UnprocessableError("The policy cannot expire before it starts.")
        if body.carry_cap_percent is not None and Decimal(body.carry_cap_percent) > 100:
            raise UnprocessableError("A percentage cap cannot be above 100.")
        if "carry_forward" not in body.actions_allowed and (
            body.carry_cap_percent or body.carry_cap_amount or body.expiry_months
        ):
            raise UnprocessableError(
                "A carry-forward cap or expiry needs carry_forward among the allowed actions."
            )
        for o in await self.session.scalars(
            select(FpnaBudgetPolicy).where(
                FpnaBudgetPolicy.organization_id == caller.organization_id,
                FpnaBudgetPolicy.status.in_(("active", "draft")),
                FpnaBudgetPolicy.project_id.is_(None)
                if body.project_id is None
                else FpnaBudgetPolicy.project_id == body.project_id,
                FpnaBudgetPolicy.department_id.is_(None)
                if body.department_id is None
                else FpnaBudgetPolicy.department_id == body.department_id,
            )
        ):
            if (
                o.id != exclude
                and (o.expires_on is None or o.expires_on >= body.effective_from)
                and (body.expires_on is None or o.effective_from <= body.expires_on)
            ):
                raise UnprocessableError(
                    f"Overlaps the policy '{o.name}' for the same scope and period."
                )

    def _bp_fill(
        self, p: FpnaBudgetPolicy, body: Rc432BudgetPolicyInput, actor: uuid.UUID | None
    ) -> None:
        p.name, p.project_id, p.department_id = body.name, body.project_id, body.department_id
        p.eligible_category_ids = [str(x) for x in body.eligible_category_ids]
        p.actions_allowed = list(body.actions_allowed)
        p.carry_cap_percent = (
            None if body.carry_cap_percent is None else Decimal(body.carry_cap_percent)
        )
        p.carry_cap_amount = (
            None if body.carry_cap_amount is None else Decimal(body.carry_cap_amount)
        )
        p.expiry_months, p.same_year_only, p.max_months_ahead = (
            body.expiry_months,
            body.same_year_only,
            body.max_months_ahead,
        )
        p.effective_from, p.expires_on, p.reason, p.edited_by = (
            body.effective_from,
            body.expires_on,
            body.reason,
            actor,
        )

    async def rc432_list_budget_policies(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        status: str | None,
        cursor: str | None,
        limit: int,
    ) -> Rc432BudgetPolicyPage:
        await self.project(caller, project_id)
        # the policies that apply on this project: organization-wide ones and this project's own
        stmt = select(FpnaBudgetPolicy).where(
            FpnaBudgetPolicy.organization_id == caller.organization_id,
            (FpnaBudgetPolicy.project_id.is_(None)) | (FpnaBudgetPolicy.project_id == project_id),
        )
        limit_to = await self.dept_scope(caller, project_id)
        if limit_to is not None:
            # a limited person reads the policies that apply to them: active, for every department or
            # for one of theirs; drafts and retired versions are the preparers' and approvers' work
            stmt = stmt.where(
                FpnaBudgetPolicy.status == "active",
                FpnaBudgetPolicy.department_id.is_(None)
                | FpnaBudgetPolicy.department_id.in_(list(limit_to)),
            )
        if status:
            stmt = stmt.where(FpnaBudgetPolicy.status == status)
        rows = list(
            await self.session.scalars(
                self.keyset(
                    stmt,
                    FpnaBudgetPolicy.created_at,
                    FpnaBudgetPolicy.id,
                    cursor,
                    limit,
                    newest_first=True,
                )
            )
        )
        return Rc432BudgetPolicyPage(
            items=[self.bp_dto(caller, r, limited=limit_to is not None) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def rc432_get_budget_policy(
        self, caller: ModuleCaller, project_id: uuid.UUID, pid: uuid.UUID
    ) -> Rc432BudgetPolicy:
        await self.project(caller, project_id)
        row = await self._bpolicy(caller, project_id, pid)
        limit_to = await self.dept_scope(caller, project_id)
        if limit_to is not None and (
            row.status != "active"
            or (row.department_id is not None and row.department_id not in limit_to)
        ):
            raise NotFoundError("Budget policy not found.")
        return self.bp_dto(caller, row, limited=limit_to is not None)

    async def rc432_create_budget_policy(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc432BudgetPolicyInput, key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc432BudgetPolicy]:
            _bp_scope(body, project_id)
            await self._bp_conflicts(caller, body, None)
            row = FpnaBudgetPolicy(
                organization_id=caller.organization_id,
                version=1,
                status="draft",
                created_by=caller.context.actor_id,
            )
            self._bp_fill(row, body, caller.context.actor_id)
            self.session.add(row)
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                "fpna_budget_policy",
                row.id,
                1,
                "created",
                body.reason,
                [("name", None, body.name)],
            )
            return 201, self.bp_dto(caller, row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.budgetpolicy.create", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc432_update_budget_policy(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        pid: uuid.UUID,
        body: Rc432BudgetPolicyInput,
        key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc432BudgetPolicy]:
            row = await self._bpolicy(caller, project_id, pid, lock=True)
            if row.status != "draft":
                raise ConflictError(
                    "Only a draft policy is changed; retire an active one and make a new one."
                )
            _bp_scope(body, project_id)
            await self._bp_conflicts(caller, body, row.id)
            self._bp_fill(row, body, caller.context.actor_id)
            row.version += 1
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                "fpna_budget_policy",
                row.id,
                row.version,
                "edited",
                body.reason,
                [("name", None, body.name)],
            )
            return 200, self.bp_dto(caller, row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.budgetpolicy.update.{pid}", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc432_act_budget_policy(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        pid: uuid.UUID,
        body: Rc432PolicyAction,
        key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc432BudgetPolicy]:
            row = await self._bpolicy(caller, project_id, pid, lock=True)
            if row.version != body.expected_version:
                raise StaleVersionError
            if body.action == "activate":
                if row.status != "draft":
                    raise ConflictError(f"A {row.status} policy cannot be activated.")
                if not may_approve_policy(caller):
                    raise ForbiddenError(
                        "A budget policy is approved and activated by a budget approver (fpna_budget:act)."
                    )
                if (row.edited_by or row.created_by) == caller.context.actor_id:
                    raise ForbiddenError(
                        "A policy is activated by someone other than the person who last changed it."
                    )
                row.status = "active"
            else:
                if row.status not in ("draft", "active"):
                    raise ConflictError(f"A {row.status} policy cannot be retired.")
                if not may_approve_policy(caller) and not (
                    row.status == "draft" and caller.can("fpna_policy:manage")
                ):
                    raise ForbiddenError(
                        "An active budget policy is retired by a budget approver (fpna_budget:act)."
                    )
                row.status = "retired"
            row.version += 1
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                "fpna_budget_policy",
                row.id,
                row.version,
                body.action,
                body.reason,
                [("status", "", row.status)],
            )
            return 200, self.bp_dto(caller, row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.budgetpolicy.act.{pid}", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    # --- recommendations --------------------------------------------------------------------------

    def rec_dto(self, caller: ModuleCaller, r: FpnaBudgetRecommendation) -> Rc432Recommendation:
        expired = r.status == "open" and r.expires_at < datetime.now().astimezone()
        acts: list[Literal["convert", "dismiss"]] = (
            ["convert", "dismiss"]
            if (r.status == "open" and not expired and caller.can("fpna_budget:edit"))
            else []
        )
        return Rc432Recommendation(
            id=r.id, version=r.version, kind=r.kind, project_id=r.project_id, plan_id=r.plan_id, department_id=r.department_id,
            month=calc.month_key(r.month), amount=calc.text(r.amount), suggested_action=r.suggested_action,
            explanation=r.explanation, evidence=[Rc432Evidence(metric=x['metric'], value=x['value'], unit=x['unit'], period=x['period']) for x in r.evidence], assigned_role=r.assigned_role,
            status="expired" if expired else r.status, expires_at=r.expires_at, linked_request_id=r.linked_request_id, actions=acts,
        )  # fmt: skip

    async def rc432_list_recommendations(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        status: str | None,
        month: str | None,
        cursor: str | None,
        limit: int,
    ) -> Rc432RecommendationPage:
        await self.project(caller, project_id)
        limit_to = await self.dept_scope(caller, project_id)
        stmt = select(FpnaBudgetRecommendation).where(
            FpnaBudgetRecommendation.project_id == project_id,
            FpnaBudgetRecommendation.organization_id == caller.organization_id,
        )
        if limit_to is not None:
            stmt = stmt.where(FpnaBudgetRecommendation.department_id.in_(list(limit_to)))
        if month:
            stmt = stmt.where(FpnaBudgetRecommendation.month == calc.first_of(month))
        rows = list(
            await self.session.scalars(
                self.keyset(
                    stmt,
                    FpnaBudgetRecommendation.created_at,
                    FpnaBudgetRecommendation.id,
                    cursor,
                    limit,
                    newest_first=True,
                )
            )
        )
        items = [self.rec_dto(caller, r) for r in rows[:limit]]
        if status:
            items = [i for i in items if i.status == status]
        return Rc432RecommendationPage(items=items, next_cursor=self.next_cursor(rows, limit))

    async def rc432_act_recommendation(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        rid: uuid.UUID,
        body: Rc432RecommendationAction,
        key: str,
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc432Recommendation]:
            r = await self.session.scalar(
                select(FpnaBudgetRecommendation)
                .where(
                    FpnaBudgetRecommendation.id == rid,
                    FpnaBudgetRecommendation.project_id == project_id,
                    FpnaBudgetRecommendation.organization_id == caller.organization_id,
                )
                .with_for_update()
            )
            if r is None:
                raise NotFoundError("Recommendation not found.")
            limit_to = await self.dept_scope(caller, project_id)
            if limit_to is not None and r.department_id not in limit_to:
                raise NotFoundError("Recommendation not found.")
            if r.version != body.expected_version:
                raise StaleVersionError
            if r.status != "open":
                raise ConflictError(f"A {r.status} recommendation cannot be acted on.")
            if r.expires_at < datetime.now().astimezone():
                r.status = "expired"
                r.version += 1
                await self.session.flush()
                raise ConflictError("That recommendation has expired.")
            if body.action == "dismiss":
                r.status = "dismissed"
            else:
                if body.target_action == "none" or r.plan_id is None or r.kind != "unused_budget":
                    raise UnprocessableError(
                        "Name what to do with the unused budget (carry_forward, retain, surrender or lapse)."
                    )
                plan = await self.session.scalar(
                    select(FpnaPlan).where(
                        FpnaPlan.id == r.plan_id, FpnaPlan.project_id == project_id
                    )
                )
                line_key = (
                    uuid.UUID(str(r.evidence[0].get("line_key")))
                    if r.evidence and r.evidence[0].get("line_key")
                    else None
                )
                if plan is None or line_key is None:
                    raise UnprocessableError(
                        "The recommendation no longer points at a budget line."
                    )
                month = calc.month_key(r.month)
                dest = (
                    calc.month_key(calc.add_months(r.month, 1))
                    if body.target_action == "carry_forward"
                    else None
                )
                if body.target_action == "retain":  # nothing moves: the decision is recorded
                    done = await self._retain(
                        caller, project_id, Rc432UnusedInput(plan_id=plan.id, line_key=line_key, month=month, kind="retain", amount=calc.text(r.amount), reason=body.reason)
                    )  # fmt: skip
                    r.status = "converted"
                    r.version += 1
                    await self.session.flush()
                    self.audit(caller, project_id, "fpna_budget_recommendation", r.id, r.version, body.action, body.reason, [("status", "open", r.status)])  # fmt: skip
                    return 200, self.rec_dto(caller, r)
                data = _move_for(
                    body.target_action, plan, line_key, month, r.amount,
                    ledger.tag(body.target_action, body.reason) if body.target_action in ("surrender", "lapse") else body.reason,
                    dest=dest,
                )  # fmt: skip
                await self.guard_leg_departments(caller, project_id, data.legs)
                await self._check_move(caller, project_id, data, lock=True)
                adj = FpnaAdjustment(
                    organization_id=caller.organization_id, project_id=project_id, kind=data.kind, reason=data.reason,
                    reserve_delta=calc.dec(data.reserve_delta), authority_delta=calc.dec(data.authority_delta), created_by=caller.context.actor_id,
                    action_label=ledger.label_of(data.kind, data.reason),
                )  # fmt: skip
                self.session.add(adj)
                await self.session.flush()
                for i, leg in enumerate(data.legs):
                    self.session.add(
                        FpnaAdjustmentLeg(
                            organization_id=caller.organization_id,
                            project_id=project_id,
                            adjustment_id=adj.id,
                            position=i,
                            plan_id=leg.plan_id,
                            line_key=leg.line_key,
                            month=calc.first_of(leg.month),
                            delta=calc.dec(leg.delta),
                            expected_version=leg.expected_version,
                        )  # fmt: skip
                    )
                r.status, r.linked_request_id = "converted", adj.id
            r.version += 1
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                "fpna_budget_recommendation",
                r.id,
                r.version,
                body.action,
                body.reason,
                [("status", "open", r.status)],
            )
            return 200, self.rec_dto(caller, r)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.recommendation.act.{rid}", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    # --- retain and surrender ---------------------------------------------------------------------

    async def rc432_preview_unused(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc432UnusedInput
    ) -> Rc432UnusedPreview:
        await self.project(caller, project_id)
        plan = await self._plan(caller, project_id, body.plan_id)
        month = calc.first_of(body.month)
        amount = calc.dec(body.amount)
        rows = [
            r
            for r in await self.use_rows(
                project_id,
                caller.organization_id,
                [plan],
                {month},
                min(await self.today(caller.organization_id, project_id), calc.month_end(month)),
            )
            if r[1].key == body.line_key
        ]
        if not rows:
            raise NotFoundError("That budget line and month are not found.")
        use = rows[0][3]
        shape = {
            "retain": "retain",
            "reserve": "retain",
            "surrender": "surrender",
            "lapse": "surrender",
        }[body.kind]
        data = _move_for(
            shape,
            plan,
            body.line_key,
            body.month,
            amount,
            ledger.tag(body.kind, body.reason) if body.kind != "retain" else body.reason,
        )
        blockers: list[str] = []
        if amount <= 0:
            blockers.append("The amount must be above zero.")
        from app.modules.fpna import carry

        frozen = (await carry.frozen_by_key(self.session, project_id)).get(
            (plan.root_id, body.line_key, month), Decimal(0)
        )
        free = use.transferable + (
            frozen if body.kind in ("surrender", "lapse") else Decimal(0)
        )  # expired authority may be surrendered or lapsed
        if amount > free:
            blockers.append(
                f"Only {calc.text(free)} is free: consumed, committed, reserved or expired-and-frozen amounts never move (expired authority can only be surrendered)."
            )
        policy_id = None
        try:
            await self.guard_leg_departments(caller, project_id, data.legs)
            applied = await bp.check(
                self.session,
                caller.organization_id,
                project_id,
                data,
                {plan.id: plan},
                await self.today(caller.organization_id, project_id),
                action=body.kind,
            )
            policy_id = applied.id if applied else None
        except AppError as exc:  # the reason is the answer, not an error
            blockers.append(str(getattr(exc, "message", exc)))
        return Rc432UnusedPreview(
            valid=not blockers, available_before=calc.text(use.available), available_after=calc.text(use.available if body.kind == "retain" else use.available - amount),
            transferable=calc.text(free), policy_id=policy_id, blockers=blockers, no_cash_effect=True,
            data=None if body.kind == "retain" else data, label=body.kind,
            effect="record_only" if body.kind == "retain" else "movement",
            pool_after=calc.text(await ledger.pool_balance(self.session, project_id) + (amount if body.kind == "surrender" else Decimal(0))),
        )  # fmt: skip

    async def _retain(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc432UnusedInput
    ) -> uuid.UUID:
        """Record that eligible authority is kept where it is. Nothing moves and nothing needs a second person;
        the policy must allow ``retain`` and the amount must be free. The decision is in the ledger for good."""
        if body.kind != "retain":
            raise UnprocessableError("Only a retain is recorded without a movement.")
        pv = await self.rc432_preview_unused(caller, project_id, body)
        if not pv.valid:
            raise ConflictError("; ".join(pv.blockers))
        plan = await self._plan(caller, project_id, body.plan_id)
        month = calc.first_of(body.month)
        line = await self.session.scalar(
            select(FpnaPlanLine).where(
                FpnaPlanLine.plan_id == plan.id, FpnaPlanLine.key == body.line_key
            )
        )
        today = await self.today(caller.organization_id, project_id)
        row = FpnaAuthorityLedger(
            organization_id=caller.organization_id, project_id=project_id, entry="retain", amount=calc.dec(body.amount),
            pool_effect=Decimal(0), plan_id=plan.id, line_key=body.line_key, month=month,
            department_id=line.department_id if line else None, reason=body.reason, business_date=today,
            created_by=caller.context.actor_id,
        )  # fmt: skip
        self.session.add(row)
        await self.session.flush()
        self.audit(
            caller,
            project_id,
            "fpna_authority_ledger",
            row.id,
            1,
            "retained",
            body.reason,
            [("amount", None, body.amount)],
        )
        return row.id

    async def rc432_retain_unused(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc432UnusedInput, key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc432LedgerEntry]:
            rid = await self._retain(caller, project_id, body)
            row = await self.session.get(FpnaAuthorityLedger, rid)
            assert row is not None
            return 201, self.ledger_dto(row)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope="fpna.unused.retain", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    def ledger_dto(self, r: FpnaAuthorityLedger) -> Rc432LedgerEntry:
        return Rc432LedgerEntry(
            id=r.id, entry=r.entry, amount=calc.text(r.amount), pool_effect=calc.text(r.pool_effect), adjustment_id=r.adjustment_id,
            plan_id=r.plan_id, line_key=r.line_key, month=None if r.month is None else calc.month_key(r.month),
            department_id=r.department_id, reason=r.reason, on=r.business_date, created_by=r.created_by,
        )  # fmt: skip

    async def rc432_get_budget_pool(
        self, caller: ModuleCaller, project_id: uuid.UUID, *, cursor: str | None, limit: int
    ) -> Rc432BudgetPool:
        """The project's central budget pool and the ledger behind it. The pool is project-wide, so it is for
        people who see every department."""
        await self.project(caller, project_id)
        if await self.dept_scope(caller, project_id) is not None:
            raise ForbiddenError("The central pool is shown to people who see every department.")
        stmt = select(FpnaAuthorityLedger).where(
            FpnaAuthorityLedger.project_id == project_id,
            FpnaAuthorityLedger.organization_id == caller.organization_id,
        )
        rows = list(
            await self.session.scalars(
                self.keyset(
                    stmt,
                    FpnaAuthorityLedger.created_at,
                    FpnaAuthorityLedger.id,
                    cursor,
                    limit,
                    newest_first=True,
                )
            )
        )
        bal = await ledger.pool_balance(self.session, project_id)
        held = await ledger.pool_held(self.session, project_id)
        return Rc432BudgetPool(
            balance=calc.text(bal), asked_for=calc.text(held), available=calc.text(bal - held),
            entries=[self.ledger_dto(r) for r in rows[:limit]], next_cursor=self.next_cursor(rows, limit),
        )  # fmt: skip

    async def rc432_preview_pool_release(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc432PoolReleaseInput
    ) -> Rc432UnusedPreview:
        """What redistributing pooled authority to a line and month would do. The movement it returns is created and
        approved like any supplement (a second person decides it)."""
        await self.project(caller, project_id)
        plan = await self._plan(caller, project_id, body.plan_id)
        amount = calc.dec(body.amount)
        blockers: list[str] = []
        free = await ledger.pool_balance(self.session, project_id) - await ledger.pool_held(
            self.session, project_id
        )
        if amount <= 0:
            blockers.append("The amount must be above zero.")
        if amount > free:
            blockers.append(
                f"The central pool has only {calc.text(free)} that is not already asked for."
            )
        data = Rc4MoveInput(
            kind="supplement", reason=ledger.tag("pool_release", body.reason),
            legs=[Rc4Leg(plan_id=plan.id, line_key=body.line_key, month=body.month, delta=calc.text(amount), expected_version=plan.version)],
            reserve_delta="0.00", authority_delta=calc.text(amount),
        )  # fmt: skip
        try:
            await self.guard_leg_departments(caller, project_id, data.legs)
        except AppError as exc:
            blockers.append(str(getattr(exc, "message", exc)))
        return Rc432UnusedPreview(
            valid=not blockers, available_before=calc.text(free), available_after=calc.text(free - amount), transferable=calc.text(free),
            policy_id=None, blockers=blockers, no_cash_effect=True, data=data, label="pool_release", effect="movement",
            pool_after=calc.text(free - amount), legacy_label="surrender",
        )  # fmt: skip

    # --- carried authority and its validity ------------------------------------------------------

    async def rc432_list_carry_balances(
        self, caller: ModuleCaller, project_id: uuid.UUID, *, status: str | None, month: str | None, cursor: str | None, limit: int
    ) -> Rc432CarryBalancePage:  # fmt: skip
        from app.modules.fpna import carry
        from app.modules.fpna.models import FpnaCarryBalance, FpnaCarryEvent

        await self.project(caller, project_id)
        limit_to = await self.dept_scope(caller, project_id)
        stmt = select(FpnaCarryBalance).where(
            FpnaCarryBalance.project_id == project_id,
            FpnaCarryBalance.organization_id == caller.organization_id,
        )
        if limit_to is not None:
            stmt = stmt.where(FpnaCarryBalance.department_id.in_(list(limit_to)))
        if month:
            stmt = stmt.where(FpnaCarryBalance.destination_month == calc.first_of(month))
        rows = list(
            await self.session.scalars(
                self.keyset(
                    stmt,
                    FpnaCarryBalance.created_at,
                    FpnaCarryBalance.id,
                    cursor,
                    limit,
                    newest_first=True,
                )
            )
        )
        today = await self.today(caller.organization_id, project_id)
        info = await carry.remaining_by_balance(
            self.session,
            self,
            project_id,
            caller.organization_id,
            [r for r in rows[:limit] if r.status != "closed"],
            today,
        )
        items: list[Rc432CarryBalance] = []
        for b in rows[:limit]:
            d = info.get(b.id, {})
            state: Literal["active", "expiring_soon", "expired", "closed"] = (
                "closed" if b.status == "closed" else "expired" if b.status == "expired"
                else "expiring_soon" if (b.expires_on - today).days <= carry.WARN_DAYS else "active"
            )  # fmt: skip
            if status and state != status:
                continue
            ev = list(
                await self.session.scalars(
                    select(FpnaCarryEvent)
                    .where(FpnaCarryEvent.balance_id == b.id)
                    .order_by(
                        FpnaCarryEvent.business_date,
                        case(
                            {"created": 0, "warned": 1, "expired": 2, "released": 3, "closed": 4},
                            value=FpnaCarryEvent.event,
                            else_=5,
                        ),
                        FpnaCarryEvent.created_at,
                    )
                )
            )
            zero = Decimal(0)
            items.append(
                Rc432CarryBalance(
                    id=b.id,
                    plan_id=b.plan_id,
                    line_key=b.line_key,
                    department_id=b.department_id,
                    source_month=calc.month_key(b.source_month),
                    destination_month=calc.month_key(b.destination_month),
                    original_allocation=calc.text(d.get("baseline", zero)),
                    carried_amount=calc.text(b.original_amount),
                    consumed_amount=calc.text(d.get("used", zero)),
                    reserved_amount=calc.text(d.get("reserved", zero)),
                    remaining_carried_balance=calc.text(
                        d.get("remaining", b.original_amount if b.status != "closed" else zero)
                    ),
                    frozen_amount=calc.text(b.frozen_amount),
                    expiry_date=b.expires_on,
                    original_expiry_date=b.original_expires_on or b.expires_on,
                    expiry_status=state,
                    policy_id=b.policy_id,
                    policy_version=b.policy_version,
                    events=[
                        Rc432CarryEvent(
                            event=e.event,
                            amount=calc.text(e.amount),
                            on=e.business_date,
                            detail=e.detail,
                        )
                        for e in ev
                    ],
                    extensions=[
                        self.ext_dto(x)
                        for x in await self.session.scalars(
                            select(FpnaCarryExtension)
                            .where(FpnaCarryExtension.balance_id == b.id)
                            .order_by(FpnaCarryExtension.created_at, FpnaCarryExtension.id)
                        )
                    ],
                )  # fmt: skip
            )
        return Rc432CarryBalancePage(items=items, next_cursor=self.next_cursor(rows, limit))

    # --- extending the validity of carried authority (needs a second person) -----------------------

    def ext_dto(self, x: FpnaCarryExtension) -> Rc432CarryExtension:
        return Rc432CarryExtension(
            id=x.id, balance_id=x.balance_id, status=x.status, from_expires_on=x.from_expires_on, to_expires_on=x.to_expires_on,
            reason=x.reason, requested_by=x.requested_by, decided_by=x.decided_by, decision_reason=x.decision_reason, decided_on=x.decided_on,
        )  # fmt: skip

    async def _locked_balance(
        self, caller: ModuleCaller, project_id: uuid.UUID, balance_id: uuid.UUID
    ) -> Any:
        from app.modules.fpna.models import FpnaCarryBalance

        b = await self.session.scalar(
            select(FpnaCarryBalance)
            .where(FpnaCarryBalance.id == balance_id, FpnaCarryBalance.project_id == project_id, FpnaCarryBalance.organization_id == caller.organization_id)
            .with_for_update()
        )  # fmt: skip
        limit_to = await self.dept_scope(caller, project_id)
        if b is None or (limit_to is not None and b.department_id not in limit_to):
            raise NotFoundError("That carried balance is not found.")
        return b

    async def rc432_request_carry_extension(
        self, caller: ModuleCaller, project_id: uuid.UUID, balance_id: uuid.UUID, body: Rc432ExtensionRequest, key: str
    ) -> Stored:  # fmt: skip
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc432CarryExtension]:
            from app.modules.fpna import carry

            b = await self._locked_balance(
                caller, project_id, balance_id
            )  # the row lock serialises requests
            today = await self.today(caller.organization_id, project_id)
            if b.status != "active" or b.expires_on < today:
                raise ConflictError(
                    "A balance that has expired cannot be extended: expired authority is never revived."
                )
            left = (
                (
                    await carry.remaining_by_balance(
                        self.session, self, project_id, caller.organization_id, [b], today
                    )
                )
                .get(b.id, {})
                .get("remaining", Decimal(0))
            )
            if left <= 0:
                raise ConflictError("Nothing is left of that carried balance to extend.")
            cap = calc.month_end(
                calc.add_months(b.original_expires_on or b.expires_on, carry.MAX_EXTENSION_MONTHS)
            )
            if body.to_expires_on <= b.expires_on:
                raise UnprocessableError("An extension moves the expiry later.")
            if body.to_expires_on > cap:
                raise UnprocessableError(
                    f"An expiry can be moved at most {carry.MAX_EXTENSION_MONTHS} months beyond its original date ({cap})."
                )
            if await self.session.scalar(
                select(FpnaCarryExtension.id).where(
                    FpnaCarryExtension.balance_id == b.id, FpnaCarryExtension.status == "pending"
                )
            ):
                raise ConflictError(
                    "An extension of this balance is already waiting for a decision."
                )
            x = FpnaCarryExtension(
                organization_id=caller.organization_id, project_id=project_id, balance_id=b.id, status="pending",
                from_expires_on=b.expires_on, to_expires_on=body.to_expires_on, reason=body.reason, requested_by=caller.context.actor_id,
            )  # fmt: skip
            self.session.add(x)
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                "fpna_carry_extension",
                x.id,
                1,
                "requested",
                body.reason,
                [("expires_on", str(b.expires_on), str(body.to_expires_on))],
            )
            return 201, self.ext_dto(x)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.carry.extend.{balance_id}", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    async def rc432_decide_carry_extension(
        self, caller: ModuleCaller, project_id: uuid.UUID, extension_id: uuid.UUID, body: Rc432ExtensionDecision, key: str
    ) -> Stored:  # fmt: skip
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc432CarryExtension]:
            from app.modules.fpna import carry

            probe = await self.session.scalar(
                select(FpnaCarryExtension).where(FpnaCarryExtension.id == extension_id, FpnaCarryExtension.project_id == project_id, FpnaCarryExtension.organization_id == caller.organization_id)
            )  # fmt: skip
            if probe is None:
                raise NotFoundError("That extension request is not found.")
            b = await self._locked_balance(
                caller, project_id, probe.balance_id
            )  # balance first, as on a request
            x = await self.session.scalar(
                select(FpnaCarryExtension)
                .where(FpnaCarryExtension.id == extension_id)
                .with_for_update()
            )
            assert x is not None
            if x.status != "pending":
                raise ConflictError(f"That request was already {x.status}.")
            if x.requested_by == caller.context.actor_id:
                raise ForbiddenError(
                    "A request for an extension is decided by someone other than the person who asked."
                )
            today = await self.today(caller.organization_id, project_id)
            if body.action == "approve":
                if (
                    b.status != "active"
                    or b.expires_on < today
                    or b.expires_on != x.from_expires_on
                ):
                    raise ConflictError(
                        "The balance expired or changed after the request: expired authority is never revived. Reject the request."
                    )
                b.expires_on = x.to_expires_on
                b.warned_on = None  # a new warning is raised before the new expiry
                await carry.event(
                    self.session,
                    b,
                    "extended",
                    Decimal(0),
                    today,
                    f"valid through {x.to_expires_on} instead of {x.from_expires_on}: {x.reason}"[
                        :300
                    ],
                )
            x.status = "approved" if body.action == "approve" else "rejected"
            x.decided_by, x.decision_reason, x.decided_on = (
                caller.context.actor_id,
                body.reason,
                today,
            )
            await self.session.flush()
            self.audit(
                caller,
                project_id,
                "fpna_carry_extension",
                x.id,
                2,
                x.status,
                body.reason,
                [("status", "pending", x.status)],
            )
            return 200, self.ext_dto(x)

        return await self.idem.run(
            organization_id=caller.organization_id, project_id=project_id, actor_id=caller.context.actor_id,
            scope=f"fpna.carry.extension.decide.{extension_id}", key=key, payload=body.model_dump(mode="json"), work=work,
        )  # fmt: skip

    # --- annual reconciliation --------------------------------------------------------------------

    async def rc432_annual_reconciliation(
        self, caller: ModuleCaller, project_id: uuid.UUID, plan_id: uuid.UUID
    ) -> Rc432Reconciliation:
        await self.project(caller, project_id)
        plan = await self._plan(caller, project_id, plan_id)
        months = calc.fiscal_months(plan.fiscal_start)
        rows = await self.use_rows(
            project_id,
            caller.organization_id,
            [plan],
            set(months),
            min(await self.today(caller.organization_id, project_id), calc.month_end(months[-1])),
        )
        pending: dict[date, Decimal] = {}
        for leg in await self.session.scalars(
            select(FpnaAdjustmentLeg)
            .join(FpnaAdjustment, FpnaAdjustment.id == FpnaAdjustmentLeg.adjustment_id)
            .where(FpnaAdjustmentLeg.plan_id == plan.id, FpnaAdjustment.status == "submitted")
        ):
            pending[leg.month] = pending.get(leg.month, Decimal(0)) + leg.delta
        out: list[Rc432ReconMonth] = []
        totals = {"o": Decimal(0), "r": Decimal(0)}
        for m in months:
            mine = [r[3] for r in rows if r[2] == m]
            o, rv = (
                sum((u.baseline for u in mine), Decimal(0)),
                sum((u.revised for u in mine), Decimal(0)),
            )
            totals["o"] += o
            totals["r"] += rv
            out.append(
                Rc432ReconMonth(
                    month=calc.month_key(m),
                    original=calc.text(o),
                    revised=calc.text(rv),
                    consumed=calc.text(sum((u.consumed for u in mine), Decimal(0))),
                    committed=calc.text(sum((u.open_commitments for u in mine), Decimal(0))),
                    available=calc.text(sum((u.available for u in mine), Decimal(0))),
                    pending_adjustments=calc.text(pending.get(m, Decimal(0))),
                )  # fmt: skip
            )
        held = Decimal(
            await self.session.scalar(
                select(func.coalesce(func.sum(FpnaAdjustment.reserve_delta), 0)).where(
                    FpnaAdjustment.project_id == project_id,
                    FpnaAdjustment.status.in_(("approved", "active")),
                    FpnaAdjustment.id.in_(
                        select(FpnaAdjustmentLeg.adjustment_id).where(
                            FpnaAdjustmentLeg.plan_id == plan.id
                        )
                    ),
                )
            )
            or 0
        )
        net = totals["r"] + held - totals["o"]
        # What this budget put into the central pool (surrenders) or took out of it (releases) is not a change of
        # the organisation's authority: net + pool effect = supplements - lapses, the one identity that must hold.
        pooled = Decimal(
            await self.session.scalar(
                select(func.coalesce(func.sum(FpnaAuthorityLedger.pool_effect), 0)).where(
                    FpnaAuthorityLedger.project_id == project_id,
                    FpnaAuthorityLedger.plan_id.in_(
                        select(FpnaPlan.id).where(FpnaPlan.root_id == plan.root_id)
                    ),
                )
            )
            or 0
        )
        external = net + pooled
        diffs = []
        if held:
            diffs.append(
                f"{calc.text(held)} is held in reserve: not spent, not lost, still part of the annual authority."
            )
        if pooled != 0:
            diffs.append(
                f"{calc.text(pooled)} of this budget's authority sits in the central pool (surrendered, not lost)."
            )
        if external != 0:
            diffs.append(
                f"The annual authority moved by {calc.text(external)} through approved supplements or lapses."
            )
        if totals["o"] != plan.total:
            diffs.append(
                f"The months add up to {calc.text(totals['o'])} but the budget's annual total is {calc.text(plan.total)}."
            )
        return Rc432Reconciliation(
            plan_id=plan.id, original_total=calc.text(totals["o"]), revised_total=calc.text(totals["r"]),
            adjustments_net=calc.text(net), annual_unchanged=external == 0, pool_balance=calc.text(pooled),
            external_change=calc.text(external), months=out, differences=diffs,
        )  # fmt: skip


_ = FpnaPlanLine
