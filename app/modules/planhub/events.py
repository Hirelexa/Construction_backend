# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Consuming outbox events for planning: each event once, in order of its source version.

The outbox already stores an event in the same transaction as the fact it reports. A consumer here
writes a ledger row first: a second delivery of the same event id finds it and does nothing, and an
event about a version older than one already handled is ignored (a late, out-of-order arrival never
overwrites newer work). A failure rolls the ledger row back with the work, so the retry starts clean.
"""

import uuid
from collections.abc import Awaitable, Callable

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.automations.models import CRMDomainEventOutbox
from app.modules.planhub.models import PlanningEventLedger

Handler = Callable[[], Awaitable[None]]
# What changes cash, and so makes a forecast out of date (see ``audit.add_audit``).
INVALIDATING = frozenset(
    {
        "sales_plan",
        "payment_submission",
        "customer_loan",
        "refund_request",
        "billing_batch",
        "forecast_scenario",
        "collection_followup",
        "payment_milestone_mapping",
    }
)


async def consume(
    session: AsyncSession,
    event: CRMDomainEventOutbox,
    consumer: str,
    handler: Handler,
    *,
    version: int,
) -> str:
    """Run ``handler`` for this event if this consumer has not handled it and nothing newer about
    the same source has been handled. Returns ``processed``, ``duplicate`` or ``ignored``."""
    stmt = (
        insert(PlanningEventLedger)
        .values(
            organization_id=event.organization_id,
            project_id=event.project_id,
            consumer=consumer,
            event_id=event.id,
            source_type=event.entity_type,
            source_id=event.entity_id,
            source_version=version,
            state="pending",
            correlation_id=str((event.payload or {}).get("correlation_id") or "")[:80] or None,
        )
        .on_conflict_do_nothing(constraint="uq_planning_ledger_event")
        .returning(PlanningEventLedger.id)
    )
    row_id = await session.scalar(stmt)
    if row_id is None:
        return "duplicate"
    newest = await session.scalar(
        select(func.max(PlanningEventLedger.source_version)).where(
            PlanningEventLedger.consumer == consumer,
            PlanningEventLedger.source_type == event.entity_type,
            PlanningEventLedger.source_id == event.entity_id,
            PlanningEventLedger.state == "processed",
        )
    )
    ledger = await session.get(PlanningEventLedger, row_id)
    assert ledger is not None  # noqa: S101
    if newest is not None and version < newest:
        ledger.state = "ignored"
        return "ignored"
    await handler()
    ledger.state = "processed"
    return "processed"


def event_version(event: CRMDomainEventOutbox) -> int:
    raw = (event.payload or {}).get("version", 1)
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 1


def correlation(event: CRMDomainEventOutbox) -> uuid.UUID | None:
    raw = (event.payload or {}).get("correlation")
    try:
        return uuid.UUID(str(raw)) if raw else None
    except ValueError:
        return None
