"""Transactional Domain Event Outbox processor & 18-trigger CRM catalog."""

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.core.pagination import Page, PageParams
from app.modules.auth.dependencies import AuthContext
from app.modules.automations.models import CRMDomainEventOutbox

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
EventHandler = Callable[[AsyncSession, CRMDomainEventOutbox], Awaitable[None]]


@dataclass(frozen=True)
class TriggerCatalogItem:
    event_type: str
    label: str
    category: str
    channels: tuple[str, ...]
    description: str


CRM_TRIGGER_CATALOG: tuple[TriggerCatalogItem, ...] = (
    TriggerCatalogItem(
        "lead.captured",
        "Lead Captured",
        "Intake & Pre-Sales",
        ("whatsapp", "email", "call"),
        "Triggers welcome brochure & AI qualification call when a new enquiry arrives.",
    ),
    TriggerCatalogItem(
        "lead.assigned",
        "Lead Assigned",
        "Intake & Pre-Sales",
        ("whatsapp", "email"),
        "Notifies the prospect with their Pre-Sales relationship contact upon assignment.",
    ),
    TriggerCatalogItem(
        "lead.no_response_sla",
        "No-Response SLA Breach",
        "Pre-Sales",
        ("whatsapp", "call"),
        "Triggers follow-up outreach when a new lead is untouched past SLA.",
    ),
    TriggerCatalogItem(
        "lead.temperature_hot",
        "Lead Temperature Hot",
        "AI Intelligence",
        ("whatsapp", "call"),
        "Fast-tracks high-intent leads when temperature crosses into Hot.",
    ),
    TriggerCatalogItem(
        "site_visit.scheduled",
        "Site Visit Scheduled",
        "Pre-Sales & Sales",
        ("whatsapp", "email"),
        "Sends calendar invite, location pin, and Sales host details when booked.",
    ),
    TriggerCatalogItem(
        "site_visit.reminder_upcoming",
        "Site Visit Reminder",
        "Pre-Sales & Sales",
        ("whatsapp", "sms"),
        "Sends automated visit reminder ahead of scheduled arrival time.",
    ),
    TriggerCatalogItem(
        "site_visit.completed",
        "Site Visit Completed",
        "Sales",
        ("whatsapp", "email"),
        "Sends post-visit thank-you note, unit options, and cost sheet follow-up.",
    ),
    TriggerCatalogItem(
        "site_visit.no_show",
        "Site Visit No-Show",
        "Sales",
        ("whatsapp", "call"),
        "Triggers automated reschedule outreach after a missed site visit.",
    ),
    TriggerCatalogItem(
        "opportunity.created",
        "Opportunity Created",
        "Sales",
        ("email", "whatsapp"),
        "Introduces the assigned Sales Executive immediately upon opportunity handoff.",
    ),
    TriggerCatalogItem(
        "cost_sheet.shared",
        "Cost Sheet Shared",
        "Sales & Pricing",
        ("email", "whatsapp"),
        "Delivers unit cost breakup PDF and payment schedule summary.",
    ),
    TriggerCatalogItem(
        "booking.requested",
        "Booking Request Submitted",
        "Post-Sales CRM",
        ("email", "whatsapp"),
        "Confirms temporary unit lock and KYC/token submission checklist.",
    ),
    TriggerCatalogItem(
        "booking.reserved_expiring",
        "Reservation Hold Expiring",
        "Inventory & Post-Sales",
        ("whatsapp", "email"),
        "Alerts buyer and Sales Executive before a temporary unit reservation expires.",
    ),
    TriggerCatalogItem(
        "booking.approved",
        "Booking Approved & Activated",
        "Post-Sales CRM",
        ("email", "whatsapp"),
        "Sends owner welcome kit, agreement timeline, and relationship owner contact.",
    ),
    TriggerCatalogItem(
        "milestone.approved",
        "Construction Milestone Approved",
        "Milestones",
        ("email", "whatsapp"),
        "Signals Payment Schedule Engine and notifies buyers of approved progress.",
    ),
    TriggerCatalogItem(
        "demand.generated",
        "Demand Letter Issued",
        "Finance & Collections",
        ("email", "whatsapp"),
        "Delivers Demand PDF, Bank Disbursal pack, and opens a collection task.",
    ),
    TriggerCatalogItem(
        "payment.reminder_due",
        "Payment Reminder Due / Overdue",
        "Finance & Collections",
        ("email", "whatsapp"),
        "Dispatches scheduled payment reminders (-7d, -3d, Due, +3d, +7d, +15d).",
    ),
    TriggerCatalogItem(
        "payment.received",
        "Payment Receipt Confirmed",
        "Finance & Collections",
        ("email", "whatsapp"),
        "Sends official payment receipt after collection reconciliation.",
    ),
    TriggerCatalogItem(
        "snag.status_changed",
        "Snag / Request Updated",
        "Post-Sales Support",
        ("email", "whatsapp"),
        "Notifies homeowner when a snag moves to Resolved / Verification Needed.",
    ),
)

# Event types that some module handles (every type passed to ``register_outbox_handler``). A process
# that did not load that module must not mark them processed: the work would be lost silently. Add
# the type here when a module registers a handler for a new one. Every other type has no handler on
# purpose and is processed as it is.
HANDLED_EVENT_TYPES = frozenset(
    {
        "billing.batch_issued",
        "booking.changed",
        "milestone.approved",
        "payment.reminder_triggered",
        "planning.changed",
        "sales_plan.approved",
    }
)

_HANDLERS: dict[str, list[EventHandler]] = {}


def register_outbox_handler(event_type: str, handler: EventHandler) -> None:
    handlers = _HANDLERS.setdefault(event_type, [])
    if handler not in handlers:
        handlers.append(handler)


class OutboxEventOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    event_type: str
    entity_type: str
    entity_id: uuid.UUID
    payload: dict[str, Any]
    status: str
    attempts: int
    last_error: str | None
    next_attempt_at: datetime
    processed_at: datetime | None
    created_at: datetime


class OutboxProcessReport(BaseModel):
    picked: int = 0
    processed: int = 0
    retrying: int = 0
    failed: int = 0

    def text(self) -> str:
        return (
            f"Outbox picked {self.picked}: {self.processed} processed, "
            f"{self.retrying} retrying, {self.failed} dead-letter failed."
        )


def _to_out(row: CRMDomainEventOutbox) -> OutboxEventOut:
    return OutboxEventOut(
        id=row.id,
        project_id=row.project_id,
        event_type=row.event_type,
        entity_type=row.entity_type,
        entity_id=row.entity_id,
        payload=dict(row.payload or {}),
        status=row.status,
        attempts=row.attempts,
        last_error=row.last_error,
        next_attempt_at=row.next_attempt_at,
        processed_at=row.processed_at,
        created_at=row.created_at,
    )


class OutboxProcessor:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _assert_project(self, org_id: uuid.UUID, project_id: uuid.UUID) -> None:
        found = await self.session.scalar(
            text("SELECT 1 FROM projects WHERE id = :p AND organization_id = :o"),
            {"p": project_id, "o": org_id},
        )
        if found is None:
            raise NotFoundError("Project not found.")

    async def list_events(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        page: PageParams,
        *,
        status: str | None = None,
        event_type: str | None = None,
    ) -> Page[OutboxEventOut]:
        await self._assert_project(auth.organization.id, project_id)
        base = select(CRMDomainEventOutbox).where(
            CRMDomainEventOutbox.organization_id == auth.organization.id,
            CRMDomainEventOutbox.project_id == project_id,
        )
        if status:
            base = base.where(CRMDomainEventOutbox.status == status)
        if event_type:
            base = base.where(CRMDomainEventOutbox.event_type == event_type)
        total = (await self.session.scalar(select(func.count()).select_from(base.subquery()))) or 0
        rows = list(
            await self.session.scalars(
                base.order_by(
                    CRMDomainEventOutbox.created_at.desc(), CRMDomainEventOutbox.id.desc()
                )
                .offset(page.offset)
                .limit(page.limit)
            )
        )
        return Page(
            items=[_to_out(r) for r in rows], total=total, limit=page.limit, offset=page.offset
        )

    async def process_batch(
        self,
        *,
        limit: int = 100,
        project_id: uuid.UUID | None = None,
        organization_id: uuid.UUID | None = None,
    ) -> OutboxProcessReport:
        now = datetime.now(UTC)
        stmt = (
            select(CRMDomainEventOutbox)
            .where(
                CRMDomainEventOutbox.status.in_(("pending", "failed")),
                CRMDomainEventOutbox.attempts < MAX_ATTEMPTS,
                CRMDomainEventOutbox.next_attempt_at <= now,
            )
            .order_by(CRMDomainEventOutbox.next_attempt_at, CRMDomainEventOutbox.created_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        if project_id is not None:
            stmt = stmt.where(CRMDomainEventOutbox.project_id == project_id)
        if organization_id is not None:
            stmt = stmt.where(CRMDomainEventOutbox.organization_id == organization_id)

        rows = list(await self.session.scalars(stmt))
        report = OutboxProcessReport(picked=len(rows))
        for event in rows:
            event.status = "processing"
            try:
                handlers = _HANDLERS.get(event.event_type, ())
                if not handlers and event.event_type in HANDLED_EVENT_TYPES:
                    raise RuntimeError(
                        f"No handler for {event.event_type} is loaded in this process."
                    )
                async with self.session.begin_nested():
                    for handler in handlers:
                        await handler(self.session, event)
                event.status = "processed"
                event.processed_at = datetime.now(UTC)
                event.last_error = None
                event.attempts += 1
                report.processed += 1
            except Exception as exc:
                logger.exception("Outbox event %s (%s) failed", event.id, event.event_type)
                event.attempts += 1
                event.last_error = str(exc)[:500]
                event.status = "failed"
                if event.attempts < MAX_ATTEMPTS:
                    delay_minutes = min(60, 2**event.attempts)
                    event.next_attempt_at = datetime.now(UTC) + timedelta(minutes=delay_minutes)
                    report.retrying += 1
                else:
                    report.failed += 1
        await self.session.commit()
        return report


CrmDomainEventOutbox = CRMDomainEventOutbox


async def emit_domain_event(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID | None,
    event_type: str,
    entity_type: str,
    entity_id: uuid.UUID,
    payload: dict[str, Any] | None = None,
) -> CRMDomainEventOutbox | None:
    """Append a domain event inside the caller's DB transaction."""
    if project_id is None:
        return None
    row = CRMDomainEventOutbox(
        organization_id=organization_id,
        project_id=project_id,
        event_type=event_type,
        entity_type=entity_type,
        entity_id=entity_id,
        payload=payload or {},
        status="pending",
        next_attempt_at=datetime.now(UTC),
    )
    session.add(row)
    return row
