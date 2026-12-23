# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Marketing plans: the funnel for a month's net bookings, its versions, approval and results.

The funnel is computed by the pure calculator in ``funnel`` and stored with each version; nothing
here buys advertising. Results come from the CRM facts (leads, visits, bookings) and from the
marketing spend log, each counted once per channel.
"""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import planning_contract as c
from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.core.wording import past
from app.modules.auth.dependencies import AuthContext, ClientInfo, ModuleCaller
from app.modules.marketing import funnel as fn
from app.modules.marketing.plan_models import (
    MarketingPlan,
    MarketingPlanChannel,
    MarketingPlanVersion,
)
from app.modules.notifications.interface import notify
from app.modules.planhub.actions import close_action, open_action
from app.modules.planhub.interface import (
    ApprovalUnavailableError,
    Idempotency,
    StaleVersionError,
    Stored,
    add_audit,
    has_workflow,
    raise_issue,
    register_applier,
    request_approval,
    require_project,
    resolve_issue,
    route_decision,
)
from app.modules.planhub.models import PlanningApprovalBinding
from app.modules.workflows.interface import SubjectType

SOURCE = "marketing_plan"
ACTION_PERMISSION = {
    "submit": "marketing_planning:submit",
    "approve": "marketing_planning:approve",
    "return": "marketing_planning:approve",
    "reject": "marketing_planning:approve",
    "activate": "marketing_planning:approve",
    "complete": "marketing_planning:approve",
    "revise": "marketing_planning:edit",
    "cancel": "marketing_planning:edit",
}
STATE_ACTIONS = {
    "draft": ("submit", "cancel"),
    "returned": ("submit", "cancel"),
    "submitted": ("approve", "return", "reject", "cancel"),
    "approved": ("activate", "cancel"),
    "active": ("revise", "complete"),
}
EDITABLE = ("draft", "returned")


def _rates(r: c.Rates) -> fn.Rates:
    def ratio(x: c.Ratio) -> fn.Ratio:
        return fn.Ratio(x.numerator, x.denominator)

    return fn.Rates(
        qualification=ratio(r.qualification),
        visit=ratio(r.visit),
        attendance=ratio(r.attendance),
        negotiation=ratio(r.negotiation),
        closing=ratio(r.closing),
        cancellation=r.cancellation,
    )


def compute(
    month: date,
    currency: str,
    target: int,
    rates: c.Rates,
    pipeline: c.Pipeline,
    cycle_days: int,
    channels: list[c.Channel],
) -> c.Funnel:
    result = fn.build_funnel(
        month=month,
        target=target,
        rates=_rates(rates),
        pipeline=fn.Pipeline(pipeline.qualified, pipeline.completed_visits, pipeline.negotiations),
        cycle_days=cycle_days,
        channels=[fn.Channel(i.channel_id, i.share, i.cpl, i.paid) for i in channels],
    )
    return c.Funnel(
        gross_bookings=result.gross_bookings,
        negotiations=result.negotiations,
        completed_visits=result.completed_visits,
        scheduled_visits=result.scheduled_visits,
        qualified=result.qualified,
        leads=result.leads,
        paid_leads=result.paid_leads,
        budget=result.budget,
        currency=currency,
        activity_start=result.activity_start,
        breakdown=[
            c.ChannelBudget(channel_id=b.channel_id, leads=b.leads, budget=b.budget)
            for b in result.breakdown
        ],
        warnings=[
            c.Issue(code=i.code, message=i.message, severity=i.severity, field=i.field)
            for i in result.issues
        ],
    )


def _blocking(funnel: c.Funnel) -> list[c.Issue]:
    return [w for w in funnel.warnings if w.severity == "blocking"]


class MarketingPlanService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.idem = Idempotency(session)

    # --- reading ---------------------------------------------------------------------------

    async def _row(
        self, org: uuid.UUID, project_id: uuid.UUID, plan_id: uuid.UUID, *, lock: bool = False
    ) -> MarketingPlan:
        stmt = select(MarketingPlan).where(
            MarketingPlan.id == plan_id,
            MarketingPlan.organization_id == org,
            MarketingPlan.project_id == project_id,
        )
        if lock:
            stmt = stmt.with_for_update()
        row = await self.session.scalar(stmt)
        if row is None:
            raise NotFoundError("Marketing plan not found.")
        return row

    async def _channels(self, plan_id: uuid.UUID) -> list[MarketingPlanChannel]:
        rows = await self.session.scalars(
            select(MarketingPlanChannel)
            .where(MarketingPlanChannel.plan_id == plan_id)
            .order_by(MarketingPlanChannel.channel_id)
        )
        return list(rows)

    def allowed(self, row: MarketingPlan, caller: ModuleCaller) -> list[str]:
        out: list[str] = []
        for action in STATE_ACTIONS.get(row.status, ()):
            if not caller.can(ACTION_PERMISSION[action]):
                continue
            if (
                action in ("approve", "return", "reject")
                and row.submitted_by == caller.context.actor_id
            ):
                continue
            out.append(action)
        return out

    def _channel_dto(self, row: MarketingPlanChannel) -> c.Channel:
        return c.Channel(
            channel_id=row.channel_id,
            share=row.share,
            cpl=row.cpl,
            paid=row.paid,
            campaign_id=row.campaign_id,
        )

    async def dto(self, row: MarketingPlan, caller: ModuleCaller) -> c.MarketingPlan:
        return c.MarketingPlan(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            status=row.status,
            baseline_id=row.baseline_id,
            approval_id=row.approval_request_id,
            allowed_actions=self.allowed(row, caller),
            sales_plan_id=row.sales_plan_id,
            month=row.month,
            currency=row.currency,
            target=row.target,
            rates=c.Rates.model_validate(row.rates),
            pipeline=c.Pipeline.model_validate(row.pipeline),
            cycle_days=row.cycle_days,
            channels=[self._channel_dto(i) for i in await self._channels(row.id)],
            funnel=c.Funnel.model_validate(row.funnel),
        )

    async def list_plans(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        sales_plan_id: uuid.UUID | None,
        month: date | None,
        status: str | None,
    ) -> c.MarketingPlanPage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        stmt = select(MarketingPlan).where(
            MarketingPlan.organization_id == org, MarketingPlan.project_id == project_id
        )
        if sales_plan_id:
            stmt = stmt.where(MarketingPlan.sales_plan_id == sales_plan_id)
        if month:
            stmt = stmt.where(MarketingPlan.month == date(month.year, month.month, 1))
        if status:
            stmt = stmt.where(MarketingPlan.status == status)
        after = decode_cursor(cursor, 2)
        if after:
            try:
                key = (date.fromisoformat(after[0]), uuid.UUID(after[1]))
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
            stmt = stmt.where(
                (MarketingPlan.month < key[0])
                | ((MarketingPlan.month == key[0]) & (MarketingPlan.id < key[1]))
            )
        rows = list(
            await self.session.scalars(
                stmt.order_by(MarketingPlan.month.desc(), MarketingPlan.id.desc()).limit(limit + 1)
            )
        )
        page = rows[:limit]
        nxt = encode_cursor(page[-1].month.isoformat(), page[-1].id) if len(rows) > limit else None
        return c.MarketingPlanPage(items=[await self.dto(r, caller) for r in page], next_cursor=nxt)

    async def get(
        self, caller: ModuleCaller, project_id: uuid.UUID, plan_id: uuid.UUID
    ) -> c.MarketingPlan:
        await require_project(self.session, caller.organization_id, project_id)
        return await self.dto(await self._row(caller.organization_id, project_id, plan_id), caller)

    # --- checking ----------------------------------------------------------------------------

    async def _check(
        self, org: uuid.UUID, project_id: uuid.UUID, draft: c.MarketingDraft
    ) -> c.Funnel:
        """The funnel, with every problem of the draft added to its warnings (blocking ones stop a
        save)."""
        funnel = compute(
            draft.month,
            draft.currency,
            draft.target,
            draft.rates,
            draft.pipeline,
            draft.cycle_days,
            draft.channels,
        )
        extra: list[c.Issue] = []
        plan = (
            await self.session.execute(
                text(
                    "SELECT date_from, date_to FROM sales_plans WHERE id = :i AND project_id = :p"
                    " AND organization_id = :o"
                ),
                {"i": draft.sales_plan_id, "p": project_id, "o": org},
            )
        ).first()
        if plan is None:
            extra.append(
                c.Issue(
                    code="sales_plan_unknown",
                    message="The sales plan is not in this project.",
                    severity="blocking",
                    field="sales_plan_id",
                )
            )
        elif not date(plan.date_from.year, plan.date_from.month, 1) <= draft.month <= plan.date_to:
            extra.append(
                c.Issue(
                    code="month_outside_plan",
                    message="The month is outside the sales plan's dates.",
                    severity="blocking",
                    field="month",
                )
            )
        sources = {
            r.id
            for r in await self.session.execute(
                text("SELECT id FROM lead_sources WHERE organization_id = :o"), {"o": org}
            )
        }
        campaigns = {
            r.id
            for r in await self.session.execute(
                text(
                    "SELECT id FROM lead_campaigns WHERE project_id = :p AND organization_id = :o"
                ),
                {"p": project_id, "o": org},
            )
        }
        for i, ch in enumerate(draft.channels):
            if ch.channel_id not in sources:
                extra.append(
                    c.Issue(
                        code="channel_unknown",
                        message="The channel is not a lead source of this organization.",
                        severity="blocking",
                        field=f"channels[{i}].channel_id",
                    )
                )
            if ch.campaign_id is not None and ch.campaign_id not in campaigns:
                extra.append(
                    c.Issue(
                        code="campaign_unknown",
                        message="The campaign is not in this project.",
                        severity="blocking",
                        field=f"channels[{i}].campaign_id",
                    )
                )
        if extra:
            funnel = funnel.model_copy(update={"warnings": [*funnel.warnings, *extra]})
        return funnel

    async def preview(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        draft: c.MarketingDraft,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Funnel]:
            return 200, await self._check(org, project_id, draft)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="marketing_plan.preview",
            key=key,
            payload=draft.model_dump(mode="json"),
            work=work,
        )

    # --- writing ---------------------------------------------------------------------------

    def _refuse(self, funnel: c.Funnel) -> None:
        blocking = _blocking(funnel)
        if blocking:
            raise UnprocessableError(
                blocking[0].message,
                details=[i.model_dump(mode="json", exclude_none=True) for i in blocking],
            )

    def _write_channels(self, row: MarketingPlan, channels: list[c.Channel]) -> None:
        for ch in channels:
            self.session.add(
                MarketingPlanChannel(
                    organization_id=row.organization_id,
                    project_id=row.project_id,
                    plan_id=row.id,
                    channel_id=ch.channel_id,
                    share=ch.share,
                    cpl=ch.cpl,
                    paid=ch.paid,
                    campaign_id=ch.campaign_id,
                )
            )

    async def _save_version(
        self, caller: ModuleCaller, row: MarketingPlan, action: str, reason: str | None
    ) -> None:
        channels = await self._channels(row.id)
        self.session.add(
            MarketingPlanVersion(
                organization_id=row.organization_id,
                project_id=row.project_id,
                plan_id=row.id,
                version=row.version,
                status=row.status,
                snapshot={
                    "sales_plan_id": str(row.sales_plan_id),
                    "month": row.month.isoformat(),
                    "target": row.target,
                    "rates": row.rates,
                    "pipeline": row.pipeline,
                    "cycle_days": row.cycle_days,
                    "channels": [self._channel_dto(i).model_dump(mode="json") for i in channels],
                    "funnel": row.funnel,
                },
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

    async def create_row(
        self, caller: ModuleCaller, project_id: uuid.UUID, draft: c.MarketingDraft
    ) -> MarketingPlan:
        """A draft plan inside the caller's transaction (also used by the workbook import)."""
        org = caller.organization_id
        funnel = await self._check(org, project_id, draft)
        self._refuse(funnel)
        row = MarketingPlan(
            organization_id=org,
            project_id=project_id,
            sales_plan_id=draft.sales_plan_id,
            month=draft.month,
            currency=draft.currency,
            target=draft.target,
            rates=draft.rates.model_dump(mode="json"),
            pipeline=draft.pipeline.model_dump(mode="json"),
            cycle_days=draft.cycle_days,
            funnel=funnel.model_dump(mode="json"),
            created_by=caller.context.actor_id,
        )
        self.session.add(row)
        await self.session.flush()
        self._write_channels(row, draft.channels)
        await self.session.flush()
        await self._save_version(caller, row, "created", None)
        return row

    async def create(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        draft: c.MarketingDraft,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.MarketingPlan]:
            return 201, await self.dto(await self.create_row(caller, project_id, draft), caller)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="marketing_plan.create",
            key=key,
            payload=draft.model_dump(mode="json"),
            work=work,
        )

    async def update(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        plan_id: uuid.UUID,
        patch: c.MarketingUpdate,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.MarketingPlan]:
            row = await self._row(org, project_id, plan_id, lock=True)
            if row.version != patch.expected_version:
                raise StaleVersionError
            if row.status not in EDITABLE:
                raise ConflictError(
                    "Only a draft or returned plan can be edited; revise an active one."
                )
            channels = patch.channels
            if channels is None:
                channels = [self._channel_dto(i) for i in await self._channels(row.id)]
            merged = c.MarketingDraft(
                sales_plan_id=patch.sales_plan_id or row.sales_plan_id,
                month=patch.month or row.month,
                currency=patch.currency or row.currency,
                target=patch.target if patch.target is not None else row.target,
                rates=patch.rates or c.Rates.model_validate(row.rates),
                pipeline=patch.pipeline or c.Pipeline.model_validate(row.pipeline),
                cycle_days=patch.cycle_days if patch.cycle_days is not None else row.cycle_days,
                channels=channels,
            )
            funnel = await self._check(org, project_id, merged)
            self._refuse(funnel)
            row.sales_plan_id, row.month, row.currency = (
                merged.sales_plan_id,
                merged.month,
                merged.currency,
            )
            row.target, row.cycle_days = merged.target, merged.cycle_days
            row.rates = merged.rates.model_dump(mode="json")
            row.pipeline = merged.pipeline.model_dump(mode="json")
            row.funnel = funnel.model_dump(mode="json")
            if patch.channels is not None:
                await self.session.execute(
                    text("DELETE FROM marketing_plan_channels WHERE plan_id = :p"), {"p": row.id}
                )
                self._write_channels(row, merged.channels)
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
            scope=f"marketing_plan.update.{plan_id}",
            key=key,
            payload=patch.model_dump(mode="json"),
            work=work,
        )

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

        async def work() -> tuple[int, c.MarketingPlan]:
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
            result: MarketingPlan = await handler(caller, row, body)
            return 200, await self.dto(result, caller)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"marketing_plan.act.{plan_id}",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def _bump(
        self, caller: ModuleCaller, row: MarketingPlan, action: str, reason: str | None
    ) -> None:
        row.version += 1
        await self.session.flush()
        await self._save_version(caller, row, action, reason)

    async def _do_submit(
        self, caller: ModuleCaller, row: MarketingPlan, body: c.PlanAction
    ) -> MarketingPlan:
        funnel = c.Funnel.model_validate(row.funnel)
        if _blocking(funnel):
            raise UnprocessableError("The funnel has problems that must be fixed first.")
        if not await has_workflow(
            self.session, caller.organization_id, row.project_id, SubjectType.MARKETING_PLAN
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
            subject=SubjectType.MARKETING_PLAN,
            source_type=SOURCE,
            source_id=row.id,
            source_version=row.version,
            reference=f"Marketing plan {row.month:%Y-%m} (v{row.version})",
            note=body.reason,
        )
        await open_action(
            self.session,
            organization_id=row.organization_id,
            project_id=row.project_id,
            kind="marketing_plan_review",
            source_type=SOURCE,
            source_id=row.id,
            message=f"Review the marketing plan for {row.month:%b %Y} (version {row.version}).",
            requested_by=caller.context.actor_id,
        )
        await self.session.flush()
        await self._save_version(caller, row, "submitted", body.reason)
        return row

    async def _decide(
        self, caller: ModuleCaller, row: MarketingPlan, body: c.PlanAction, kind: str
    ) -> MarketingPlan:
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
        self, caller: ModuleCaller, row: MarketingPlan, body: c.PlanAction
    ) -> MarketingPlan:
        return await self._decide(caller, row, body, "approve")

    async def _do_return(
        self, caller: ModuleCaller, row: MarketingPlan, body: c.PlanAction
    ) -> MarketingPlan:
        return await self._decide(caller, row, body, "return")

    async def _do_reject(
        self, caller: ModuleCaller, row: MarketingPlan, body: c.PlanAction
    ) -> MarketingPlan:
        return await self._decide(caller, row, body, "reject")

    async def _do_cancel(
        self, caller: ModuleCaller, row: MarketingPlan, body: c.PlanAction
    ) -> MarketingPlan:
        row.status = "cancelled"
        await self._bump(caller, row, "cancelled", body.reason)
        return row

    async def _do_complete(
        self, caller: ModuleCaller, row: MarketingPlan, body: c.PlanAction
    ) -> MarketingPlan:
        row.status = "completed"
        await self._bump(caller, row, "completed", body.reason)
        return row

    async def _do_activate(
        self, caller: ModuleCaller, row: MarketingPlan, body: c.PlanAction
    ) -> MarketingPlan:
        live = await self.session.scalar(
            select(MarketingPlan).where(
                MarketingPlan.organization_id == row.organization_id,
                MarketingPlan.sales_plan_id == row.sales_plan_id,
                MarketingPlan.month == row.month,
                MarketingPlan.status == "active",
                MarketingPlan.id != row.id,
            )
        )
        if live is not None:
            if (live.baseline_id or live.id) != (row.baseline_id or row.id):
                raise ConflictError("Another plan is active for this sales plan and month.")
            live.status = "superseded"
            await self._bump(caller, live, "superseded", f"replaced by {row.id}")
        row.status = "active"
        await self._bump(caller, row, "activated", body.reason)
        return row

    async def _do_revise(
        self, caller: ModuleCaller, row: MarketingPlan, body: c.PlanAction
    ) -> MarketingPlan:
        if not body.reason or not body.reason.strip():
            raise UnprocessableError("Give the reason for the revision.")
        copy = MarketingPlan(
            organization_id=row.organization_id,
            project_id=row.project_id,
            sales_plan_id=row.sales_plan_id,
            month=row.month,
            currency=row.currency,
            target=row.target,
            rates=row.rates,
            pipeline=row.pipeline,
            cycle_days=row.cycle_days,
            funnel=row.funnel,
            baseline_id=row.baseline_id or row.id,
            created_by=caller.context.actor_id,
        )
        self.session.add(copy)
        await self.session.flush()
        self._write_channels(copy, [self._channel_dto(i) for i in await self._channels(row.id)])
        await self.session.flush()
        await self._save_version(caller, copy, "revised_from", body.reason)
        return copy

    # --- results -----------------------------------------------------------------------------

    async def performance(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        plan_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        date_from: date | None,
        date_to: date | None,
        channel_id: uuid.UUID | None,
    ) -> c.MarketingResultPage:
        """What each channel really did: spend from the marketing log, and unique leads, qualified,
        completed visits, bookings and cancellations from the CRM. A lead has one source and a
        booking one lead, so nothing is counted for two channels."""
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        row = await self._row(org, project_id, plan_id)
        start = date_from or row.month
        end = date_to or date(row.month.year + (row.month.month // 12), row.month.month % 12 + 1, 1)
        planned = {i.channel_id: i for i in await self._channels(row.id)}
        funnel = c.Funnel.model_validate(row.funnel)
        budget = {b.channel_id: b.budget for b in funnel.breakdown}
        wanted = [k for k in sorted(planned, key=str) if channel_id in (None, k)]
        after = decode_cursor(cursor, 1)
        if after:
            wanted = [k for k in wanted if str(k) > after[0]]
        page_ids = wanted[:limit]
        results: list[c.MarketingResult] = []
        for ch in page_ids:
            facts = await self._facts(org, project_id, ch, start, end)
            spend: Decimal = facts["spend"]
            leads: int = facts["leads"]
            net: int = facts["bookings"]
            issues: list[c.Issue] = []
            cpl = fn.cost_per_lead(spend, leads)
            cpb = fn.cost_per_booking(spend, net)
            if cpl is None:
                issues.append(
                    c.Issue(
                        code="cpl_unavailable",
                        message="No unique leads yet, so no cost per lead.",
                        severity="info",
                        source_id=ch,
                    )
                )
            if cpb is None:
                issues.append(
                    c.Issue(
                        code="cost_per_booking_unavailable",
                        message="No net bookings yet, so no cost per booking.",
                        severity="info",
                        source_id=ch,
                    )
                )
            results.append(
                c.MarketingResult(
                    channel_id=ch,
                    currency=row.currency,
                    spend=spend,
                    unique_leads=leads,
                    qualified=facts["qualified"],
                    completed_visits=facts["visits"],
                    bookings=net,
                    cancellations=facts["cancellations"],
                    attributed_value=facts["value"],
                    variance=spend - budget.get(ch, Decimal(0)),
                    cpl=cpl,
                    cost_per_booking=cpb,
                    issues=issues,
                )
            )
        nxt = encode_cursor(page_ids[-1]) if len(wanted) > limit else None
        return c.MarketingResultPage(items=results, next_cursor=nxt)

    async def _facts(
        self, org: uuid.UUID, project_id: uuid.UUID, channel: uuid.UUID, start: date, end: date
    ) -> dict[str, Any]:
        params = {"o": org, "p": project_id, "s": channel, "a": start, "z": end}
        spend = await self.session.scalar(
            text(
                "SELECT coalesce(sum(amount), 0) FROM spend_entries WHERE organization_id = :o"
                " AND project_id = :p AND source_id = :s AND voided_at IS NULL"
                " AND spend_date >= :a AND spend_date < :z"
            ),
            params,
        )
        lead = (
            await self.session.execute(
                text(
                    "SELECT count(*) AS leads,"
                    " count(*) FILTER (WHERE qualification_status = 'Qualified') AS qualified"
                    " FROM leads WHERE organization_id = :o AND project_id = :p AND source_id = :s"
                    " AND merged_into_id IS NULL AND anonymized_at IS NULL"
                    " AND created_at >= :a AND created_at < :z"
                ),
                params,
            )
        ).one()
        visits = await self.session.scalar(
            text(
                "SELECT count(*) FROM site_visits v JOIN leads l ON l.id = v.lead_id"
                " WHERE v.organization_id = :o AND v.project_id = :p AND l.source_id = :s"
                " AND v.status = 'completed' AND v.completed_at >= :a AND v.completed_at < :z"
            ),
            params,
        )
        book = (
            await self.session.execute(
                text(
                    "SELECT count(*) FILTER (WHERE b.status <> 'cancelled') AS net,"
                    " count(*) FILTER (WHERE b.status = 'cancelled') AS cancelled,"
                    " coalesce(sum(b.agreement_value) FILTER (WHERE b.status <> 'cancelled'), 0)"
                    " AS value FROM bookings b JOIN leads l ON l.id = b.lead_id"
                    " WHERE b.organization_id = :o AND b.project_id = :p AND l.source_id = :s"
                    " AND b.booked_on >= :a AND b.booked_on < :z"
                ),
                params,
            )
        ).one()
        return {
            "spend": Decimal(spend or 0),
            "leads": int(lead.leads),
            "qualified": int(lead.qualified),
            "visits": int(visits or 0),
            "bookings": int(book.net),
            "cancellations": int(book.cancelled),
            "value": Decimal(book.value),
        }


async def _apply_decision(
    session: AsyncSession,
    auth: AuthContext,
    client: ClientInfo,
    binding: PlanningApprovalBinding,
    outcome: str,
    comment: str | None,
) -> None:
    row = await session.scalar(
        select(MarketingPlan)
        .where(
            MarketingPlan.id == binding.source_id,
            MarketingPlan.organization_id == binding.organization_id,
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
    await close_action(
        session,
        organization_id=row.organization_id,
        project_id=row.project_id,
        kind="marketing_plan_review",
        source_id=row.id,
        actor_id=auth.actor_id,
    )
    row.version += 1
    binding.applied_at = datetime.now(UTC)
    await session.flush()
    session.add(
        MarketingPlanVersion(
            organization_id=row.organization_id,
            project_id=row.project_id,
            plan_id=row.id,
            version=row.version,
            status=row.status,
            snapshot={"funnel": row.funnel, "target": row.target, "month": row.month.isoformat()},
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


register_applier(SOURCE, _apply_decision)


async def generate_budget_drafts(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    sales_plan_id: uuid.UUID,
    version: int,
    actor_id: uuid.UUID | None,
) -> list[uuid.UUID]:
    """A sales plan was finally approved: draft a marketing plan for each month of it, with the
    funnel and budget that month's net bookings need. Nothing is approved, activated or spent, and a
    replay (or a second delivery) drafts nothing twice. A month that already has a plan that is not
    cancelled or rejected is left alone, so an approved budget version is never overwritten.

    The ratios, pipeline, sales cycle and channels come from the project's latest marketing plan; with
    none to copy there is nothing honest to compute, so a review action asks for them instead."""
    from sqlalchemy.exc import IntegrityError

    rows = (
        await session.execute(
            text(
                "SELECT month, sum(quantity) AS target FROM sales_plan_lines WHERE plan_id = :i"
                " AND organization_id = :o GROUP BY month ORDER BY month"
            ),
            {"i": sales_plan_id, "o": organization_id},
        )
    ).all()
    plan = (
        await session.execute(
            text("SELECT currency FROM sales_plans WHERE id = :i AND organization_id = :o"),
            {"i": sales_plan_id, "o": organization_id},
        )
    ).first()
    if plan is None or not rows:
        return []
    template = await session.scalar(
        select(MarketingPlan)
        .where(
            MarketingPlan.organization_id == organization_id,
            MarketingPlan.project_id == project_id,
            MarketingPlan.status.not_in(("cancelled", "rejected")),
        )
        .order_by(MarketingPlan.created_at.desc())
        .limit(1)
    )
    key = f"marketing-assumptions:{sales_plan_id}"
    if template is None:
        await raise_issue(
            session,
            organization_id=organization_id,
            project_id=project_id,
            dedupe_key=key,
            code="marketing_assumptions_needed",
            message="A sales plan was approved. Create its marketing plan: set the funnel ratios and channels.",
            severity="warning",
            source_type="sales_plan",
            source_id=sales_plan_id,
            owner_id=await _marketing_reviewer(session, organization_id),
        )
        return []
    await resolve_issue(
        session, organization_id=organization_id, project_id=project_id, dedupe_key=key
    )
    channels = list(
        await session.scalars(
            select(MarketingPlanChannel).where(MarketingPlanChannel.plan_id == template.id)
        )
    )
    channel_dtos = [
        c.Channel(
            channel_id=ch.channel_id,
            share=ch.share,
            cpl=ch.cpl,
            paid=ch.paid,
            campaign_id=ch.campaign_id,
        )
        for ch in channels
    ]
    created: list[uuid.UUID] = []
    for month, target in rows:
        existing = await session.scalar(
            select(MarketingPlan.id).where(
                MarketingPlan.sales_plan_id == sales_plan_id,
                MarketingPlan.month == month,
                MarketingPlan.status.not_in(("cancelled", "rejected")),
            )
        )
        if existing is not None:
            continue
        funnel = compute(
            month,
            plan.currency,
            int(target),
            c.Rates.model_validate(template.rates),
            c.Pipeline(qualified=0, completed_visits=0, negotiations=0),
            template.cycle_days,
            channel_dtos,
        )
        row = MarketingPlan(
            organization_id=organization_id,
            project_id=project_id,
            sales_plan_id=sales_plan_id,
            month=month,
            currency=plan.currency,
            target=int(target),
            rates=template.rates,
            pipeline={"qualified": 0, "completed_visits": 0, "negotiations": 0},
            cycle_days=template.cycle_days,
            funnel=funnel.model_dump(mode="json"),
            generated_from_version=version,
            created_by=actor_id,
        )
        try:
            async with session.begin_nested():
                session.add(row)
                await session.flush()
        except IntegrityError:
            continue  # the same sales plan version already drafted this month
        for ch in channels:
            session.add(
                MarketingPlanChannel(
                    organization_id=organization_id, project_id=project_id, plan_id=row.id,
                    channel_id=ch.channel_id, share=ch.share, cpl=ch.cpl, paid=ch.paid,
                    campaign_id=ch.campaign_id,
                )
            )  # fmt: skip
        session.add(
            MarketingPlanVersion(
                organization_id=organization_id, project_id=project_id, plan_id=row.id, version=1,
                status="draft", created_by=actor_id,
                snapshot={"generated_from_sales_plan": str(sales_plan_id), "month": month.isoformat(),
                          "target": int(target), "funnel": row.funnel},
            )
        )  # fmt: skip
        created.append(row.id)
    if created:
        await session.flush()
        owner = await _marketing_reviewer(session, organization_id)
        await raise_issue(
            session,
            organization_id=organization_id,
            project_id=project_id,
            dedupe_key=f"marketing-budget-review:{sales_plan_id}:{version}",
            code="marketing_budget_review",
            message=f"{len(created)} marketing budget draft(s) were generated from the approved sales plan. Review and submit them.",
            severity="info",
            source_type="marketing_plan",
            source_id=created[0],
            owner_id=owner,
        )
        if owner is not None:
            await notify(
                session,
                organization_id=organization_id,
                user_id=owner,
                kind="marketing_budget_review",
                title="Marketing budget drafts to review",
                body=f"{len(created)} draft(s) generated from an approved sales plan.",
                link="/crm/marketing/projections",
                project_id=project_id,
                dedupe_key=f"marketing-budget-review:{sales_plan_id}:{version}",
            )
    return created


async def _marketing_reviewer(
    session: AsyncSession, organization_id: uuid.UUID
) -> uuid.UUID | None:
    """The first active person who may approve marketing plans: the marketing manager to review."""
    from app.modules.auth.interface import active_user_ids_with_permission

    ids = await active_user_ids_with_permission(
        session, organization_id, "marketing_planning:approve"
    )
    return sorted(ids, key=str)[0] if ids else None
