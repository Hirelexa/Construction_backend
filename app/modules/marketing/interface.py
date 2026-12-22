"""The marketing module's public interface for other modules."""

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession


async def marketing_plan_table(
    session: AsyncSession,
    caller: Any,
    project_id: uuid.UUID,
    plan_id: uuid.UUID,
    channel_id: uuid.UUID | None,
) -> Any:
    """A marketing plan's funnel and, per channel, what it has really done."""
    from app.core.tables import Table
    from app.modules.marketing.plan_service import MarketingPlanService

    service = MarketingPlanService(session)
    plan = await service.get(caller, project_id, plan_id)
    f = plan.funnel
    rows: list[list[Any]] = [
        ["Gross bookings to chase", f.gross_bookings, None],
        ["Negotiations", f.negotiations, None],
        ["Completed visits", f.completed_visits, None],
        ["Scheduled visits", f.scheduled_visits, None],
        ["Qualified leads", f.qualified, None],
        ["Leads", f.leads, None],
        ["Budget", f.budget, f.currency],
    ]
    results = await service.performance(
        caller, project_id, plan_id, cursor=None, limit=100, date_from=None, date_to=None,
        channel_id=channel_id,
    )  # fmt: skip
    for r in results.items:
        rows.append([f"Channel {r.channel_id}: spend", r.spend, r.currency])
        rows.append([f"Channel {r.channel_id}: unique leads", r.unique_leads, None])
        rows.append(
            [
                f"Channel {r.channel_id}: cost per lead",
                r.cpl if r.cpl is not None else "n/a",
                r.currency,
            ]
        )
    return Table(f"Marketing plan {plan.month:%b %Y}", ["Measure", "Value", "Currency"], rows)


async def generate_budget_drafts(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    sales_plan_id: uuid.UUID,
    version: int,
    actor_id: uuid.UUID | None,
) -> list[uuid.UUID]:
    """Draft the marketing plans of an approved sales plan (see ``plan_service``). No commit."""
    from app.modules.marketing.plan_service import generate_budget_drafts as run

    return await run(session, organization_id, project_id, sales_plan_id, version, actor_id)


async def check_marketing_draft(
    session: AsyncSession, org: uuid.UUID, project_id: uuid.UUID, draft: Any
) -> Any:
    """The funnel of a draft with every problem in its warnings (nothing is saved)."""
    from app.modules.marketing.plan_service import MarketingPlanService

    return await MarketingPlanService(session)._check(org, project_id, draft)


async def create_draft_marketing_plan(
    session: AsyncSession, caller: Any, project_id: uuid.UUID, draft: Any
) -> Any:
    """A draft marketing plan, in the caller's transaction. It spends nothing."""
    from app.modules.marketing.plan_service import MarketingPlanService

    return await MarketingPlanService(session).create_row(caller, project_id, draft)
