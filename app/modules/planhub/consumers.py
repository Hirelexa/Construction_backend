"""What planning does when something it depends on changes. Registered when the module loads.

- a booking is created or cancelled: the active sales plans covering its month are matched again
  (a real booking replaces its own assumption) and the forecasts are queued for a fresh run;
- a billing batch is issued, a plan is activated, a payment is verified, a loan or a refund moves:
  the forecasts are queued for a fresh run (repeated requests share one job).

Nothing here sends anything or moves money.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.automations.models import CRMDomainEventOutbox
from app.modules.automations.outbox import register_outbox_handler
from app.modules.forecast.interface import refresh_forecasts
from app.modules.fpna.interface import refresh_fpna_forecasts
from app.modules.marketing.interface import generate_budget_drafts
from app.modules.planhub.events import consume, event_version
from app.modules.sales.interface import rematch_plans_for_booking


async def _booking_changed(session: AsyncSession, event: CRMDomainEventOutbox) -> None:
    async def work() -> None:
        await rematch_plans_for_booking(
            session, event.organization_id, event.project_id, event.entity_id
        )
        await refresh_forecasts(session, event.organization_id, event.project_id)
        await refresh_fpna_forecasts(session, event.organization_id, event.project_id)

    await consume(session, event, "planning.booking", work, version=event_version(event))


async def _cash_changed(session: AsyncSession, event: CRMDomainEventOutbox) -> None:
    async def work() -> None:
        await refresh_forecasts(session, event.organization_id, event.project_id)
        await refresh_fpna_forecasts(session, event.organization_id, event.project_id)

    await consume(session, event, "planning.forecast", work, version=event_version(event))


async def _sales_plan_approved(session: AsyncSession, event: CRMDomainEventOutbox) -> None:
    version = event_version(event)
    raw = (event.payload or {}).get("actor_id")

    async def work() -> None:
        actor = uuid.UUID(str(raw)) if raw else None
        await generate_budget_drafts(
            session, event.organization_id, event.project_id, event.entity_id, version, actor
        )

    await consume(session, event, "planning.marketing_budget", work, version=version)


register_outbox_handler("sales_plan.approved", _sales_plan_approved)
register_outbox_handler("booking.changed", _booking_changed)
register_outbox_handler("planning.changed", _cash_changed)
register_outbox_handler("billing.batch_issued", _cash_changed)
