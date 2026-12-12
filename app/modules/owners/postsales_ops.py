"""Post-Sales CRM operations: 11-step booking workflow (S16), AOS/Sale Deed & Handover (S17),
and Customer Snags & Complaints SLA tracking (S18)."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import SessionDep
from app.core.errors import NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, CurrentAuth, require_module_permission
from app.modules.automations.outbox import emit_domain_event
from app.modules.inventory.models import Unit
from app.modules.owners.models import CustomerSnag
from app.modules.sales.models import Booking

WORKFLOW_STEPS: tuple[str, ...] = (
    "temp_reserve",
    "unit_blocked",
    "cost_sheet_frozen",
    "applicant_kyc",
    "token_payment",
    "finance_verification",
    "booking_approval",
    "booking_confirmed",
    "aos_registration",
    "sale_deed",
    "key_handover",
)

SNAG_CATEGORIES = ("snag", "modification", "complaint", "query")
SNAG_PRIORITIES = ("low", "medium", "high", "urgent")
SNAG_STATUSES = ("open", "in_progress", "resolved", "closed")
SLA_HOURS = {"urgent": 12, "high": 24, "medium": 72, "low": 120}

Viewer = require_module_permission("crm", "owners:view")
Editor = require_module_permission("crm", "owners:edit")
Approver = require_module_permission("crm", "owners:approve")
SnagManager = require_module_permission("crm", "owners:snags")

router = APIRouter(tags=["owners"])


class BookingWorkflowOut(BaseModel):
    booking_id: uuid.UUID
    workflow_step: str
    step_index: int
    total_steps: int = len(WORKFLOW_STEPS)
    booking_approval_status: str
    aos_document_number: str | None = None
    aos_registered_at: datetime | None = None
    sale_deed_number: str | None = None
    sale_deed_registered_at: datetime | None = None
    handover_completed_at: datetime | None = None
    handover_checklist: dict[str, Any] = Field(default_factory=dict)


class AdvanceWorkflowIn(BaseModel):
    target_step: str | None = None
    approve_booking: bool | None = None


class RegistrationHandoverIn(BaseModel):
    aos_document_number: str | None = Field(default=None, max_length=80)
    aos_registered: bool | None = None
    sale_deed_number: str | None = Field(default=None, max_length=80)
    sale_deed_registered: bool | None = None
    handover_checklist: dict[str, bool] | None = None
    complete_handover: bool = False


class SnagCreateIn(BaseModel):
    booking_id: uuid.UUID
    customer_id: uuid.UUID | None = None
    unit_id: uuid.UUID | None = None
    category: str = Field(default="snag", pattern="^(snag|modification|complaint|query)$")
    title: str = Field(min_length=2, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    priority: str = Field(default="medium", pattern="^(low|medium|high|urgent)$")


class SnagUpdateIn(BaseModel):
    status: str | None = Field(default=None, pattern="^(open|in_progress|resolved|closed)$")
    priority: str | None = Field(default=None, pattern="^(low|medium|high|urgent)$")
    assigned_to: uuid.UUID | None = None
    resolution_notes: str | None = Field(default=None, max_length=2000)


class SnagOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    booking_id: uuid.UUID
    customer_id: uuid.UUID | None
    unit_id: uuid.UUID | None
    category: str
    title: str
    description: str | None
    priority: str
    status: str
    sla_due_at: datetime | None
    assigned_to: uuid.UUID | None
    resolved_at: datetime | None
    resolution_notes: str | None
    created_at: datetime
    sla_breached: bool


def _to_workflow_out(b: Booking) -> BookingWorkflowOut:
    step = b.workflow_step if b.workflow_step in WORKFLOW_STEPS else WORKFLOW_STEPS[0]
    return BookingWorkflowOut(
        booking_id=b.id,
        workflow_step=step,
        step_index=WORKFLOW_STEPS.index(step) + 1,
        booking_approval_status=b.booking_approval_status,
        aos_document_number=b.aos_document_number,
        aos_registered_at=b.aos_registered_at,
        sale_deed_number=b.sale_deed_number,
        sale_deed_registered_at=b.sale_deed_registered_at,
        handover_completed_at=b.handover_completed_at,
        handover_checklist=dict(b.handover_checklist or {}),
    )


def _to_snag_out(s: CustomerSnag) -> SnagOut:
    now = datetime.now(UTC)
    breached = (
        s.sla_due_at is not None
        and s.status in ("open", "in_progress")
        and s.sla_due_at < now
    )
    return SnagOut(
        id=s.id,
        project_id=s.project_id,
        booking_id=s.booking_id,
        customer_id=s.customer_id,
        unit_id=s.unit_id,
        category=s.category,
        title=s.title,
        description=s.description,
        priority=s.priority,
        status=s.status,
        sla_due_at=s.sla_due_at,
        assigned_to=s.assigned_to,
        resolved_at=s.resolved_at,
        resolution_notes=s.resolution_notes,
        created_at=s.created_at,
        sla_breached=breached,
    )


async def _get_booking(
    session: AsyncSession, auth: AuthContext, project_id: uuid.UUID, booking_id: uuid.UUID
) -> Booking:
    row = await session.scalar(
        select(Booking).where(
            Booking.id == booking_id,
            Booking.project_id == project_id,
            Booking.organization_id == auth.organization.id,
        )
    )
    if row is None:
        raise NotFoundError("Booking not found.")
    return row


@router.get(
    "/projects/{project_id}/bookings/{booking_id}/workflow",
    response_model=BookingWorkflowOut,
    dependencies=[Viewer],
)
async def get_booking_workflow(
    project_id: uuid.UUID,
    booking_id: uuid.UUID,
    session: SessionDep,
    auth: CurrentAuth,
) -> BookingWorkflowOut:
    booking = await _get_booking(session, auth, project_id, booking_id)
    return _to_workflow_out(booking)


@router.post(
    "/projects/{project_id}/bookings/{booking_id}/advance-step",
    response_model=BookingWorkflowOut,
    dependencies=[Editor],
)
async def advance_booking_workflow(
    project_id: uuid.UUID,
    booking_id: uuid.UUID,
    data: AdvanceWorkflowIn,
    session: SessionDep,
    auth: CurrentAuth,
) -> BookingWorkflowOut:
    """Advance a booking through the 11-step gated workflow (S16)."""
    booking = await _get_booking(session, auth, project_id, booking_id)
    current = (
        booking.workflow_step if booking.workflow_step in WORKFLOW_STEPS else WORKFLOW_STEPS[0]
    )
    current_idx = WORKFLOW_STEPS.index(current)

    if data.target_step:
        if data.target_step not in WORKFLOW_STEPS:
            raise UnprocessableError(f"Unknown workflow step '{data.target_step}'.")
        next_step = data.target_step
    else:
        next_step = WORKFLOW_STEPS[min(current_idx + 1, len(WORKFLOW_STEPS) - 1)]

    if data.approve_booking is True:
        booking.booking_approval_status = "approved"
        booking.approved_by = auth.user.id
        booking.approved_at = datetime.now(UTC)
    elif data.approve_booking is False:
        booking.booking_approval_status = "rejected"

    if (
        WORKFLOW_STEPS.index(next_step) >= WORKFLOW_STEPS.index("booking_confirmed")
        and booking.booking_approval_status != "approved"
    ):
        raise UnprocessableError("Booking must be approved before confirming.")

    booking.workflow_step = next_step
    if next_step == "booking_confirmed":
        await emit_domain_event(
            session,
            organization_id=auth.organization.id,
            project_id=project_id,
            event_type="booking.confirmed",
            entity_type="booking",
            entity_id=booking.id,
            payload={"booking_number": booking.booking_number, "unit_id": str(booking.unit_id)},
        )
    await session.commit()
    await session.refresh(booking)
    return _to_workflow_out(booking)


@router.patch(
    "/projects/{project_id}/bookings/{booking_id}/registration-handover",
    response_model=BookingWorkflowOut,
    dependencies=[Editor],
)
async def update_registration_handover(
    project_id: uuid.UUID,
    booking_id: uuid.UUID,
    data: RegistrationHandoverIn,
    session: SessionDep,
    auth: CurrentAuth,
) -> BookingWorkflowOut:
    """Record AOS / Sale Deed registration & Key Handover checklist (S17)."""
    booking = await _get_booking(session, auth, project_id, booking_id)
    now = datetime.now(UTC)

    if data.aos_document_number is not None:
        booking.aos_document_number = data.aos_document_number.strip() or None
    if data.aos_registered:
        booking.aos_registered_at = booking.aos_registered_at or now
        booking.workflow_step = "aos_registration"

    if data.sale_deed_number is not None:
        booking.sale_deed_number = data.sale_deed_number.strip() or None
    if data.sale_deed_registered:
        booking.sale_deed_registered_at = booking.sale_deed_registered_at or now
        booking.workflow_step = "sale_deed"

    if data.handover_checklist is not None:
        merged = dict(booking.handover_checklist or {})
        merged.update(data.handover_checklist)
        booking.handover_checklist = merged

    if data.complete_handover:
        checklist = dict(booking.handover_checklist or {})
        if checklist and not all(bool(v) for v in checklist.values()):
            raise UnprocessableError("All handover checklist items must be completed.")
        booking.handover_completed_at = now
        booking.workflow_step = "key_handover"
        unit = await session.scalar(
            select(Unit).where(
                Unit.id == booking.unit_id, Unit.organization_id == auth.organization.id
            )
        )
        if unit is not None:
            unit.status = "sold"
        await emit_domain_event(
            session,
            organization_id=auth.organization.id,
            project_id=project_id,
            event_type="booking.handover_completed",
            entity_type="booking",
            entity_id=booking.id,
            payload={"booking_number": booking.booking_number, "unit_id": str(booking.unit_id)},
        )

    await session.commit()
    await session.refresh(booking)
    return _to_workflow_out(booking)


@router.get(
    "/projects/{project_id}/snags",
    response_model=list[SnagOut],
    dependencies=[Viewer],
)
async def list_snags(
    project_id: uuid.UUID,
    session: SessionDep,
    auth: CurrentAuth,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    booking_id: Annotated[uuid.UUID | None, Query()] = None,
) -> list[SnagOut]:
    found = await session.scalar(
        text("SELECT 1 FROM projects WHERE id = :p AND organization_id = :o"),
        {"p": project_id, "o": auth.organization.id},
    )
    if found is None:
        raise NotFoundError("Project not found.")

    stmt = select(CustomerSnag).where(
        CustomerSnag.organization_id == auth.organization.id,
        CustomerSnag.project_id == project_id,
    )
    if status_filter:
        stmt = stmt.where(CustomerSnag.status == status_filter)
    if booking_id:
        stmt = stmt.where(CustomerSnag.booking_id == booking_id)
    rows = list(await session.scalars(stmt.order_by(CustomerSnag.created_at.desc())))
    return [_to_snag_out(r) for r in rows]


@router.post(
    "/projects/{project_id}/snags",
    response_model=SnagOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Editor],
)
async def create_snag(
    project_id: uuid.UUID,
    data: SnagCreateIn,
    session: SessionDep,
    auth: CurrentAuth,
) -> SnagOut:
    booking = await _get_booking(session, auth, project_id, data.booking_id)
    hours = SLA_HOURS.get(data.priority, 72)
    row = CustomerSnag(
        organization_id=auth.organization.id,
        project_id=project_id,
        booking_id=booking.id,
        customer_id=data.customer_id,
        unit_id=data.unit_id or booking.unit_id,
        category=data.category,
        title=data.title.strip(),
        description=data.description,
        priority=data.priority,
        status="open",
        sla_due_at=datetime.now(UTC) + timedelta(hours=hours),
        created_by=auth.user.id,
    )
    session.add(row)
    await session.flush()
    await emit_domain_event(
        session,
        organization_id=auth.organization.id,
        project_id=project_id,
        event_type="snag.logged",
        entity_type="customer_snag",
        entity_id=row.id,
        payload={"title": row.title, "priority": row.priority, "category": row.category},
    )
    await session.commit()
    await session.refresh(row)
    return _to_snag_out(row)


@router.patch(
    "/projects/{project_id}/snags/{snag_id}",
    response_model=SnagOut,
    dependencies=[Editor],
)
async def update_snag(
    project_id: uuid.UUID,
    snag_id: uuid.UUID,
    data: SnagUpdateIn,
    session: SessionDep,
    auth: CurrentAuth,
) -> SnagOut:
    row = await session.scalar(
        select(CustomerSnag).where(
            CustomerSnag.id == snag_id,
            CustomerSnag.project_id == project_id,
            CustomerSnag.organization_id == auth.organization.id,
        )
    )
    if row is None:
        raise NotFoundError("Snag or complaint not found.")

    if data.priority is not None:
        row.priority = data.priority
    if data.assigned_to is not None:
        row.assigned_to = data.assigned_to
    if data.resolution_notes is not None:
        row.resolution_notes = data.resolution_notes
    if data.status is not None:
        row.status = data.status
        if data.status in ("resolved", "closed") and row.resolved_at is None:
            row.resolved_at = datetime.now(UTC)

    await session.commit()
    await session.refresh(row)
    return _to_snag_out(row)
