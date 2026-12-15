"""3-Level CRM Command Centre Dashboards (E12 S29):
1. Management Command Centre (pipeline value, collections, inventory sold/available, partner share)
2. Manager Dashboard (team conversion, overdue SLAs, pending approvals)
3. Executive Workday Dashboard (today's follow-ups, scheduled site visits, open snags)
"""

import uuid
from decimal import Decimal

from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.modules.auth.dependencies import AuthContext
from app.modules.finance.models import FinanceDemandLetter, Invoice
from app.modules.inventory.milestone_models import UnitMilestone
from app.modules.inventory.models import ConstructionMilestone, Unit
from app.modules.leads.interface import count_leads
from app.modules.owners.models import CustomerSnag
from app.modules.sales.models import Booking, Opportunity, SiteVisit


class CommandCentreOut(BaseModel):
    project_id: uuid.UUID
    # Level 1: Management Command Centre
    total_leads: int
    hot_leads: int
    open_opportunities: int
    total_bookings: int
    booked_revenue: str
    collected_revenue: str
    available_units: int
    sold_or_booked_units: int
    # Level 2: Manager Dashboard
    pending_milestone_approvals: int
    pending_demand_letters: int
    open_snags: int
    sla_breached_snags: int
    # Level 3: Executive Workday Dashboard
    scheduled_site_visits: int
    pending_booking_approvals: int
    overdue_invoices_count: int


async def get_command_centre(
    session: AsyncSession, auth: AuthContext, project_id: uuid.UUID
) -> CommandCentreOut:
    found = await session.scalar(
        text("SELECT 1 FROM projects WHERE id = :p AND organization_id = :o"),
        {"p": project_id, "o": auth.organization.id},
    )
    if found is None:
        raise NotFoundError("Project not found.")

    org_id = auth.organization.id

    total_leads = await count_leads(session, org=org_id, project=project_id)
    hot_leads = await count_leads(session, org=org_id, project=project_id, rating="Hot")
    open_opps = (
        await session.scalar(
            select(func.count())
            .select_from(Opportunity)
            .where(
                Opportunity.organization_id == org_id,
                Opportunity.project_id == project_id,
                Opportunity.outcome == "open",
            )
        )
    ) or 0
    total_bookings = (
        await session.scalar(
            select(func.count())
            .select_from(Booking)
            .where(
                Booking.organization_id == org_id,
                Booking.project_id == project_id,
                Booking.status != "cancelled",
            )
        )
    ) or 0
    booked_rev = (
        await session.scalar(
            select(func.coalesce(func.sum(Booking.agreement_value), 0)).where(
                Booking.organization_id == org_id,
                Booking.project_id == project_id,
                Booking.status != "cancelled",
            )
        )
    ) or Decimal(0)
    collected_rev = (
        await session.scalar(
            select(func.coalesce(func.sum(Invoice.received_amount), 0)).where(
                Invoice.organization_id == org_id,
                Invoice.project_id == project_id,
                Invoice.voided_at.is_(None),
            )
        )
    ) or Decimal(0)

    available_units = (
        await session.scalar(
            select(func.count())
            .select_from(Unit)
            .where(
                Unit.organization_id == org_id,
                Unit.project_id == project_id,
                Unit.status == "open",
            )
        )
    ) or 0
    sold_booked_units = (
        await session.scalar(
            select(func.count())
            .select_from(Unit)
            .where(
                Unit.organization_id == org_id,
                Unit.project_id == project_id,
                Unit.status.in_(("booked", "registered")),
            )
        )
    ) or 0

    # What the Approvals queue lists (MilestoneService.approvals_queue): towers and units.
    pending_ms = (
        await session.scalar(
            select(func.count())
            .select_from(ConstructionMilestone)
            .where(
                ConstructionMilestone.organization_id == org_id,
                ConstructionMilestone.project_id == project_id,
                ConstructionMilestone.approval_status == "submitted",
            )
        )
    ) or 0
    pending_ms += (
        await session.scalar(
            select(func.count())
            .select_from(UnitMilestone)
            .where(
                UnitMilestone.organization_id == org_id,
                UnitMilestone.project_id == project_id,
                UnitMilestone.status == "submitted",
            )
        )
    ) or 0
    pending_dl = (
        await session.scalar(
            select(func.count())
            .select_from(FinanceDemandLetter)
            .where(
                FinanceDemandLetter.organization_id == org_id,
                FinanceDemandLetter.project_id == project_id,
                FinanceDemandLetter.status.in_(("draft", "reviewed")),
            )
        )
    ) or 0
    open_snags = (
        await session.scalar(
            select(func.count())
            .select_from(CustomerSnag)
            .where(
                CustomerSnag.organization_id == org_id,
                CustomerSnag.project_id == project_id,
                CustomerSnag.status.in_(("open", "in_progress")),
            )
        )
    ) or 0
    sla_breached_snags = (
        await session.scalar(
            select(func.count())
            .select_from(CustomerSnag)
            .where(
                CustomerSnag.organization_id == org_id,
                CustomerSnag.project_id == project_id,
                CustomerSnag.status.in_(("open", "in_progress")),
                CustomerSnag.sla_due_at < func.now(),
            )
        )
    ) or 0

    scheduled_visits = (
        await session.scalar(
            select(func.count())
            .select_from(SiteVisit)
            .where(
                SiteVisit.organization_id == org_id,
                SiteVisit.project_id == project_id,
                SiteVisit.status == "scheduled",
            )
        )
    ) or 0
    pending_booking_approvals = (
        await session.scalar(
            select(func.count())
            .select_from(Booking)
            .where(
                Booking.organization_id == org_id,
                Booking.project_id == project_id,
                Booking.booking_approval_status == "pending",
                Booking.status == "booked",  # a registered booking is past approval
            )
        )
    ) or 0
    overdue_invoices = (
        await session.scalar(
            select(func.count())
            .select_from(Invoice)
            .where(
                Invoice.organization_id == org_id,
                Invoice.project_id == project_id,
                Invoice.voided_at.is_(None),
                Invoice.received_amount < Invoice.total_amount,
                Invoice.due_date < func.current_date(),
            )
        )
    ) or 0

    return CommandCentreOut(
        project_id=project_id,
        total_leads=total_leads,
        hot_leads=hot_leads,
        open_opportunities=open_opps,
        total_bookings=total_bookings,
        booked_revenue=f"{Decimal(booked_rev):.2f}",
        collected_revenue=f"{Decimal(collected_rev):.2f}",
        available_units=available_units,
        sold_or_booked_units=sold_booked_units,
        pending_milestone_approvals=pending_ms,
        pending_demand_letters=pending_dl,
        open_snags=open_snags,
        sla_breached_snags=sla_breached_snags,
        scheduled_site_visits=scheduled_visits,
        pending_booking_approvals=pending_booking_approvals,
        overdue_invoices_count=overdue_invoices,
    )
