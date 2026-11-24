"""The sales module's public interface for other modules (read-only).

The reminder job asks which site visits are coming up, and the global search asks for the
opportunities and bookings that match a text. Other modules call these functions and never reach
into sales' models or repository. Nothing here commits. The search functions use the same filter,
and the same who-may-see-what rule, as the sales lists (a user with only ``sales:view`` sees the
opportunities and bookings they own or created).
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.leads.interface import lead_names
from app.modules.sales.models import Booking, Opportunity, OpportunityStage, SiteVisit
from app.modules.sales.repository import (
    LEADS,
    TOWERS,
    UNITS,
    BookingFilters,
    OpportunityFilters,
    Viewer,
    _booking_select,
    _opportunity_select,
    apply_booking_filters,
    apply_opportunity_filters,
    number,
)
from app.modules.search.helpers import join_detail, prefix_rank, words
from app.modules.search.types import SearchHit


@dataclass(frozen=True)
class UpcomingVisit:
    organization_id: uuid.UUID
    project_id: uuid.UUID
    visit_id: uuid.UUID
    host_id: uuid.UUID
    lead_name: str
    scheduled_at: datetime


async def visits_soon(
    session: AsyncSession,
    *,
    within: timedelta = timedelta(hours=24),
    limit: int = 500,
    offset: int = 0,
) -> list[UpcomingVisit]:
    """Scheduled site visits that start within ``within`` and have a host, for the reminder job.
    Runs outside any organization (the job's role sees every one). Read-only."""
    statement = (
        select(
            SiteVisit.organization_id,
            SiteVisit.project_id,
            SiteVisit.id,
            SiteVisit.host_id,
            SiteVisit.lead_id,
            SiteVisit.scheduled_at,
        )
        .where(
            SiteVisit.status == "scheduled",
            SiteVisit.host_id.is_not(None),
            SiteVisit.scheduled_at > func.now(),
            SiteVisit.scheduled_at <= func.now() + within,
        )
        .order_by(SiteVisit.scheduled_at, SiteVisit.id)
        .limit(limit)
        .offset(offset)
    )
    rows = (await session.execute(statement)).all()
    names = await lead_names(session, [r.lead_id for r in rows])
    return [
        UpcomingVisit(
            organization_id=r.organization_id,
            project_id=r.project_id,
            visit_id=r.id,
            host_id=r.host_id,
            lead_name=names.get(r.lead_id, "a lead"),
            scheduled_at=r.scheduled_at,
        )
        for r in rows
    ]


async def search_opportunities(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID | None,
    viewer_id: uuid.UUID,
    see_all: bool,
    text: str,
    limit: int,
) -> list[SearchHit]:
    """Opportunities whose lead's name (or lead number) matches ``text``, as the list filters.
    Prefix matches on the lead's name come first, then the newest."""
    name = LEADS.c.first_name + " " + LEADS.c.last_name
    statement = _opportunity_select(
        (
            Opportunity.id,
            Opportunity.project_id,
            Opportunity.opportunity_number,
            name.label("lead_name"),
            OpportunityStage.name.label("stage_name"),
        )
    ).where(Opportunity.organization_id == organization_id)
    if project_id is not None:
        statement = statement.where(Opportunity.project_id == project_id)
    statement = apply_opportunity_filters(
        statement, OpportunityFilters(q=text), Viewer(user_id=viewer_id, see_all=see_all)
    )
    statement = statement.order_by(
        prefix_rank(name, text), Opportunity.created_at.desc(), Opportunity.id.desc()
    ).limit(limit)
    rows = (await session.execute(statement)).all()
    return [
        SearchHit(
            id=row.id,
            title=row.lead_name.strip(),
            detail=join_detail(number("OP", row.opportunity_number), row.stage_name),
            project_id=row.project_id,
        )
        for row in rows
    ]


async def search_bookings(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID | None,
    viewer_id: uuid.UUID,
    see_all: bool,
    text: str,
    limit: int,
) -> list[SearchHit]:
    """Bookings whose buyer name, buyer phone digits or number match ``text``, as the list
    filters. Prefix matches on the buyer's name come first, then the newest booking date. The
    title is the booking number; the buyer's phone is never shown."""
    statement = _booking_select(
        (
            Booking.id,
            Booking.project_id,
            Booking.booking_number,
            Booking.status,
            Booking.buyer_name,
            UNITS.c.number.label("unit_number"),
            TOWERS.c.name.label("tower_name"),
        )
    ).where(Booking.organization_id == organization_id)
    if project_id is not None:
        statement = statement.where(Booking.project_id == project_id)
    statement = apply_booking_filters(
        statement, BookingFilters(q=text), Viewer(user_id=viewer_id, see_all=see_all)
    )
    statement = statement.order_by(
        prefix_rank(Booking.buyer_name, text), Booking.booked_on.desc(), Booking.id.desc()
    ).limit(limit)
    rows = (await session.execute(statement)).all()
    return [
        SearchHit(
            id=row.id,
            title=number("BK", row.booking_number),
            detail=join_detail(
                row.buyer_name, f"{row.unit_number}, {row.tower_name}", words(row.status)
            ),
            project_id=row.project_id,
        )
        for row in rows
    ]


__all__ = ["UpcomingVisit", "search_bookings", "search_opportunities", "visits_soon"]
