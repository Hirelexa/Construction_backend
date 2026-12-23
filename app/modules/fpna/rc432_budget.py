"""RC4.3.2: unused-budget policies, month-end recommendations and the annual reconciliation (D-14).

Policies are enforced inside every budget movement (``budget_policy.check``); nothing here moves money.
A recommendation is a suggestion with its figures, an owner and an expiry; converting it makes a **draft**
request that goes through the ordinary approval. Retain and surrender are the existing reserve and lapse
movements under a policy; the preview here builds that movement and the ordinary operations carry it.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import Field
from sqlalchemy import func, select

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.fpna import budget_policy as bp
from app.modules.fpna import calc
from app.modules.fpna.contract import Rc4Leg, Rc4MoveInput
from app.modules.fpna.models import (
    FpnaAdjustment,
    FpnaAdjustmentLeg,
    FpnaBudgetPolicy,
    FpnaBudgetRecommendation,
    FpnaPlan,
    FpnaPlanLine,
)
from app.modules.fpna.rc432 import Money, Rc432, Rc432PolicyAction, Reason
from app.modules.fpna.rc432_reads import ReadsMixin
from app.modules.planhub.errors import StaleVersionError
from app.modules.planhub.idempotency import Stored

Action = Literal["carry_forward", "redistribute", "transfer", "retain", "surrender", "lapse"]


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
    kind: Literal["unused_budget", "overspend", "projected_overrun", "month_end"]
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
    kind: Literal["retain", "surrender"]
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
    data: Rc4MoveInput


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


class BudgetMixin2(ReadsMixin):
    # --- policies ---------------------------------------------------------------------------------

    def bp_dto(self, caller: ModuleCaller, p: FpnaBudgetPolicy) -> Rc432BudgetPolicy:
        acts: list[Literal["activate", "retire"]] = []
        if caller.can("fpna_policy:manage"):
            if p.status == "draft" and (p.edited_by or p.created_by) != caller.context.actor_id:
                acts.append("activate")
            if p.status in ("draft", "active"):
                acts.append("retire")  # on a draft: a rejection or the editor's withdrawal
        return Rc432BudgetPolicy(
            id=p.id, version=p.version, status=p.status, name=p.name, project_id=p.project_id, department_id=p.department_id,
            eligible_category_ids=[uuid.UUID(str(x)) for x in p.eligible_category_ids], actions_allowed=list(p.actions_allowed),
            carry_cap_percent=None if p.carry_cap_percent is None else str(p.carry_cap_percent.normalize()),
            carry_cap_amount=None if p.carry_cap_amount is None else calc.text(p.carry_cap_amount), expiry_months=p.expiry_months,
            same_year_only=p.same_year_only, max_months_ahead=p.max_months_ahead, effective_from=p.effective_from,
            expires_on=p.expires_on, created_by=p.created_by, actions=acts,
        )  # fmt: skip

    async def _bpolicy(
        self, caller: ModuleCaller, pid: uuid.UUID, *, lock: bool = False
    ) -> FpnaBudgetPolicy:
        stmt = select(FpnaBudgetPolicy).where(
            FpnaBudgetPolicy.id == pid, FpnaBudgetPolicy.organization_id == caller.organization_id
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
        stmt = select(FpnaBudgetPolicy).where(
            FpnaBudgetPolicy.organization_id == caller.organization_id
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
            items=[self.bp_dto(caller, r) for r in rows[:limit]],
            next_cursor=self.next_cursor(rows, limit),
        )

    async def rc432_create_budget_policy(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: Rc432BudgetPolicyInput, key: str
    ) -> Stored:
        await self.project(caller, project_id)

        async def work() -> tuple[int, Rc432BudgetPolicy]:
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
            row = await self._bpolicy(caller, pid, lock=True)
            if row.status != "draft":
                raise ConflictError(
                    "Only a draft policy is changed; retire an active one and make a new one."
                )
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
            row = await self._bpolicy(caller, pid, lock=True)
            if row.version != body.expected_version:
                raise StaleVersionError
            if body.action == "activate":
                if row.status != "draft":
                    raise ConflictError(f"A {row.status} policy cannot be activated.")
                if (row.edited_by or row.created_by) == caller.context.actor_id:
                    raise ForbiddenError(
                        "A policy is activated by someone other than the person who last changed it."
                    )
                row.status = "active"
            else:
                if row.status not in ("draft", "active"):
                    raise ConflictError(f"A {row.status} policy cannot be retired.")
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
                data = _move_for(
                    body.target_action, plan, line_key, month, r.amount, body.reason, dest=dest
                )
                await self.guard_leg_departments(caller, project_id, data.legs)
                await self._check_move(caller, project_id, data)
                adj = FpnaAdjustment(
                    organization_id=caller.organization_id, project_id=project_id, kind=data.kind, reason=body.reason,
                    reserve_delta=calc.dec(data.reserve_delta), authority_delta=calc.dec(data.authority_delta), created_by=caller.context.actor_id,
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
                min(date.today(), calc.month_end(month)),
            )
            if r[1].key == body.line_key
        ]
        if not rows:
            raise NotFoundError("That budget line and month are not found.")
        use = rows[0][3]
        data = _move_for(
            "retain" if body.kind == "retain" else "surrender",
            plan,
            body.line_key,
            body.month,
            amount,
            body.reason,
        )
        blockers: list[str] = []
        if amount <= 0:
            blockers.append("The amount must be above zero.")
        if amount > use.transferable:
            blockers.append(
                f"Only {calc.text(use.transferable)} is free: consumed, committed or reserved amounts never move."
            )
        policy_id = None
        try:
            await self.guard_leg_departments(caller, project_id, data.legs)
            applied = await bp.check(
                self.session, caller.organization_id, project_id, data, {plan.id: plan}
            )
            policy_id = applied.id if applied else None
        except Exception as exc:  # the reason is the answer, not an error
            blockers.append(str(getattr(exc, "message", exc)))
        return Rc432UnusedPreview(
            valid=not blockers, available_before=calc.text(use.available), available_after=calc.text(use.available - amount),
            transferable=calc.text(use.transferable), policy_id=policy_id, blockers=blockers, no_cash_effect=True, data=data,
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
            min(date.today(), calc.month_end(months[-1])),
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
        diffs = []
        if held:
            diffs.append(
                f"{calc.text(held)} is held in reserve: not spent, not lost, still part of the annual authority."
            )
        if net != 0:
            diffs.append(
                f"The annual authority moved by {calc.text(net)} through approved supplements or lapses."
            )
        if totals["o"] != plan.total:
            diffs.append(
                f"The months add up to {calc.text(totals['o'])} but the budget's annual total is {calc.text(plan.total)}."
            )
        return Rc432Reconciliation(
            plan_id=plan.id, original_total=calc.text(totals["o"]), revised_total=calc.text(totals["r"]),
            adjustments_net=calc.text(net), annual_unchanged=net == 0, months=out, differences=diffs,
        )  # fmt: skip


_ = FpnaPlanLine
