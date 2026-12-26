# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""RC5 outbox consumers, registered with the existing outbox worker (no second scheduler).

* ``fpna.cash.cleared`` (an RC4 bank match approved or reversed): each procurement settlement cash row
  the match touched has its AP portion recomputed from RC4's own figures (only active approved
  allocations count; a reversal restores pending exactly once because the figure is re-read, never
  netted). Then the forecasts are queued again.
* ``procurement.*`` source changes that move money or dates: the project's forecasts are queued for a
  fresh run (repeated requests share one job; a forecast stays stale until it absorbed the version).
* Specialist D's handlers (reminders, exceptions, notifications) for their event types.

Each event is handled once per consumer and never applied over a newer source version
(``planhub.events.consume``). Nothing here sends anything outside or moves money.
"""

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.automations.models import CRMDomainEventOutbox
from app.modules.automations.outbox import register_outbox_handler
from app.modules.planhub.events import consume, event_version
from app.modules.procurement.common import rc4
from app.modules.procurement.common.registry import domain_present

# The source changes that alter commitments, payables, pending or cleared cash, or their dates.
FORECAST_EVENTS = (
    "procurement.requisition.approved",
    "procurement.requisition.returned",
    "procurement.order.approved",
    "procurement.order.issued",
    "procurement.order.amended",
    "procurement.order.cancelled",
    "procurement.receipt.posted",
    "procurement.inspection.posted",
    "procurement.return.posted",
    "procurement.invoice.posted",
    "procurement.invoice.disputed",
    "procurement.invoice.reversed",
    "procurement.adjustment.posted",
    "procurement.advance.approved",
    "procurement.payment.approved",
    "procurement.payment.scheduled",
    "procurement.settlement.posted",
    "procurement.settlement.reversed",
)


async def _bank_cleared(session: AsyncSession, event: CRMDomainEventOutbox) -> None:
    if event.project_id is None:
        return

    async def work() -> None:
        rows = await session.execute(
            text(
                "SELECT p.cash_id FROM fpna_match_parts p JOIN fpna_cash c ON c.id = p.cash_id"
                " AND c.organization_id = p.organization_id WHERE p.organization_id = :o AND p.match_id = :m"
                " AND c.project_id = :p AND c.obligation_key LIKE 'procurement:%' ORDER BY p.cash_id LIMIT 500"
            ),
            {"o": event.organization_id, "m": event.entity_id, "p": event.project_id},
        )
        cash_ids: list[uuid.UUID] = [r.cash_id for r in rows]
        if not cash_ids:
            return
        from app.modules.procurement.payables.interface import apply_cash_change  # type: ignore[import-not-found]  # isolated until that domain lands

        for cash_id in cash_ids:
            await apply_cash_change(session, event.organization_id, event.project_id, cash_id)
        await rc4.mark_forecasts_stale(session, event.organization_id, event.project_id)

    await consume(session, event, "rc5_bank_clearance", work, version=event_version(event))


async def _source_changed(session: AsyncSession, event: CRMDomainEventOutbox) -> None:
    if event.project_id is None:
        return
    project_id = event.project_id

    async def work() -> None:
        await rc4.mark_forecasts_stale(session, event.organization_id, project_id)

    await consume(session, event, "rc5_forecast_refresh", work, version=event_version(event))


if domain_present("payables"):  # no settlement cash exists without it
    register_outbox_handler("fpna.cash.cleared", _bank_cleared)
for _event in FORECAST_EVENTS:
    register_outbox_handler(_event, _source_changed)


def _register_insight() -> None:
    if not domain_present("insight"):
        return
    from app.modules.procurement.insight.interface import HANDLERS  # type: ignore[import-not-found]  # isolated until that domain lands

    for event_type, handler in HANDLERS.items():
        register_outbox_handler(event_type, handler)


_register_insight()
