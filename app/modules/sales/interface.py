# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""The sales module's public interface for other modules (read-only).

The reminder job asks which site visits are coming up, and the global search asks for the
opportunities and bookings that match a text. Other modules call these functions and never reach
into sales' models or repository. Nothing here commits. The search functions use the same filter,
and the same who-may-see-what rule, as the sales lists (a user with only ``sales:view`` sees the
opportunities and bookings they own or created).
"""

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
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


# --- what an active sales plan still expects to collect (read-only, for the cash flow forecast) ---


@dataclass(frozen=True)
class PlannedReceipts:
    """Receipts of the plan's flats that have not been sold yet, by month and kind (booking, aos,
    clp), plus what has no date and what falls after the end of the range."""

    months: list[tuple[date, dict[str, Decimal]]]
    unscheduled: Decimal
    outside_range: Decimal
    issues: list[str]


async def planned_receipts(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    plan_id: uuid.UUID,
    *,
    as_of: date,
    date_to: date,
    units_per_month: int,
) -> PlannedReceipts | None:
    """Plan lines still waiting for a buyer (a real booking replaces its own assumption), turned
    into receipts by the payment plan of each line. ``units_per_month`` above zero asks what the
    receipts would be if that many flats were sold each month instead (a scenario)."""
    from sqlalchemy import text

    from app.modules.finance.interface import payment_plan_stages, stage_release_dates
    from app.modules.sales import plan_calc as calc
    from app.modules.sales.plan_models import SalesPlan, SalesPlanLine

    plan = await session.scalar(
        select(SalesPlan).where(
            SalesPlan.id == plan_id,
            SalesPlan.organization_id == organization_id,
            SalesPlan.project_id == project_id,
            SalesPlan.status.in_(("active", "approved", "completed")),
        )
    )
    if plan is None:
        return None
    rows = list(
        await session.scalars(
            select(SalesPlanLine)
            .where(SalesPlanLine.plan_id == plan.id)
            .order_by(SalesPlanLine.position)
        )
    )
    lines = [
        calc.PlanLine(
            month=r.month,
            tower_id=r.tower_id,
            quantity=r.quantity,
            area_per_unit_sqft=r.area_per_unit_sqft,
            rate_per_sqft=r.rate_per_sqft,
            premium_per_unit=r.premium_per_unit,
            discount_per_unit=r.discount_per_unit,
            payment_plan_id=r.payment_plan_id,
            unit_id=r.unit_id,
            unit_type_id=r.unit_type_id,
        )
        for r in rows
    ]
    first = calc.month_of(plan.date_from)
    booked = await session.execute(
        text(
            "SELECT b.id, u.tower_id, b.unit_id, u.unit_type_id, b.status, b.agreement_value, b.booked_on"
            " FROM bookings b JOIN units u ON u.id = b.unit_id WHERE b.project_id = :p AND"
            " b.organization_id = :o AND b.booked_on >= :a AND b.booked_on <= :z"
        ),
        {"p": project_id, "o": organization_id, "a": first, "z": plan.date_to},
    )
    bookings = [
        calc.Booking(
            id=r.id,
            tower_id=r.tower_id,
            month=calc.month_of(r.booked_on),
            unit_id=r.unit_id,
            unit_type_id=r.unit_type_id,
            cancelled=r.status == "cancelled",
            agreement_value=r.agreement_value,
        )
        for r in booked
    ]
    taken = [0] * len(lines)
    for link in calc.match_bookings(lines, bookings):
        if link.line_index is not None and link.state == "matched":
            taken[link.line_index] += 1
    this_month = calc.month_of(as_of)
    residual = [
        calc.PlanLine(**{**line.__dict__, "quantity": line.quantity - taken[i]})
        for i, line in enumerate(lines)
        if line.quantity - taken[i] > 0 and line.month >= this_month
    ]
    stages = await payment_plan_stages(
        session,
        organization_id,
        project_id,
        sorted({line.payment_plan_id for line in lines}, key=str),
    )
    terms = {
        pid: [
            calc.Stage(
                seq=s.seq,
                percent=s.percent,
                trigger=s.trigger,
                offset_days=s.due_in_days,
                eligible_on=s.expected_on
                if s.trigger in ("on_stage", "on_registration", "on_date")
                else None,
            )
            for s in found
        ]
        for pid, found in stages.items()
    }
    last = calc.month_of(date_to - timedelta(days=1))
    release = await stage_release_dates(
        session,
        organization_id,
        project_id,
        sorted({line.payment_plan_id for line in lines}, key=str),
    )
    result = calc.receipts(
        residual,
        terms,
        this_month,
        last,
        tower_plans=calc.tower_terms(terms, release, {line.tower_id for line in residual}),
    )
    planned_units: dict[date, int] = {}
    for line in residual:
        planned_units[line.month] = planned_units.get(line.month, 0) + line.quantity
    months: list[tuple[date, dict[str, Decimal]]] = []
    for month, r in sorted(result.months.items()):
        factor = Decimal(1)
        if units_per_month > 0 and planned_units.get(month):
            factor = Decimal(units_per_month) / Decimal(planned_units[month])
        months.append(
            (
                month,
                {
                    "booking": calc.money(r.booking * factor),
                    "aos": calc.money(r.aos * factor),
                    "clp": calc.money(r.clp * factor),
                },
            )
        )
    return PlannedReceipts(
        months=months,
        unscheduled=calc.money(result.unscheduled),
        outside_range=calc.money(result.outside_range),
        issues=result.issues,
    )


# --- tables for the planning exports -----------------------------------------------------------


async def sales_plan_table(
    session: AsyncSession,
    caller: Any,
    project_id: uuid.UUID,
    plan_id: uuid.UUID,
    kind: str,
    tower_id: uuid.UUID | None,
) -> Any:
    """The plan's lines (``sales``) or its performance against real bookings (``variance``)."""
    from app.core.tables import Table
    from app.modules.sales.plan_service import SalesPlanService

    service = SalesPlanService(session)
    if kind == "sales":
        plan = await service.get(caller, project_id, plan_id)
        rows = [
            [
                ln.month.isoformat(),
                str(ln.tower_id),
                ln.quantity,
                ln.area_per_unit_sqft,
                ln.rate_per_sqft,
                ln.premium_per_unit,
                ln.discount_per_unit,
                ln.sales_value,
            ]
            for ln in plan.lines
            if tower_id in (None, ln.tower_id)
        ]
        return Table(
            plan.name,
            ["Month", "Tower", "Units", "Area per unit (sq ft)", "Rate per sq ft", "Premium",
             "Discount", "Sales value"],
            rows,
        )  # fmt: skip
    cursor: str | None = None
    out: list[list[Any]] = []
    while True:
        page = await service.performance(
            caller, project_id, plan_id, cursor=cursor, limit=100, tower_id=tower_id,
            month=None, assignee_id=None, channel_id=None,
        )  # fmt: skip
        out += [
            [
                p.month.isoformat(), str(p.tower_id), p.baseline, p.carry, p.revised, p.actual,
                p.variance, p.sales_target, p.sales_actual,
            ]
            for p in page.items
        ]  # fmt: skip
        cursor = page.next_cursor
        if cursor is None or len(out) >= 5000:
            break
    return Table(
        "Sales variance",
        ["Month", "Tower", "Baseline", "Carried in", "Revised", "Sold", "Variance", "Target value", "Sold value"],
        out,
    )  # fmt: skip


async def create_draft_plan(
    session: AsyncSession, caller: Any, project_id: uuid.UUID, draft: Any
) -> Any:
    """Save a sales plan as a draft (nothing is approved or published), in the caller's
    transaction. Used by the workbook import."""
    from app.modules.sales.plan_service import SalesPlanService

    return await SalesPlanService(session).create_draft(caller, project_id, draft)


async def plan_conflicts(
    session: AsyncSession, caller: Any, project_id: uuid.UUID, draft: Any
) -> list[Any]:
    """The blocking problems of a sales plan draft, without saving anything."""
    from app.modules.sales.plan_service import SalesPlanService

    return await SalesPlanService(session).conflicts_of(caller, project_id, draft)


async def rematch_plans_for_booking(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID, booking_id: uuid.UUID
) -> int:
    """A booking was made or cancelled: match the active plans that cover its month again. Safe to
    repeat, since the same bookings always give the same links."""
    from sqlalchemy import text

    from app.modules.sales.plan_service import SalesPlanService

    plans = await session.execute(
        text(
            "SELECT p.id FROM sales_plans p JOIN bookings b ON b.id = :b WHERE p.project_id = :p"
            " AND p.organization_id = :o AND p.status = 'active' AND b.project_id = p.project_id"
            " AND b.booked_on BETWEEN p.date_from AND p.date_to"
        ),
        {"b": booking_id, "p": project_id, "o": organization_id},
    )
    service = SalesPlanService(session)
    count = 0
    for row in plans:
        count += await service.rematch(organization_id, project_id, row.id)
    return count


async def plan_for_month(
    session: AsyncSession, org: uuid.UUID, project_id: uuid.UUID, month: Any
) -> tuple[uuid.UUID, str] | None:
    """The newest live sales plan (id, currency) whose dates cover a month, for the marketing import."""
    row = (
        await session.execute(
            text(
                "SELECT id, currency FROM sales_plans WHERE project_id = :p AND organization_id = :o"
                " AND status NOT IN ('cancelled', 'rejected', 'superseded')"
                " AND date_from <= :m AND date_to >= :m ORDER BY created_at DESC LIMIT 1"
            ),
            {"p": project_id, "o": org, "m": month},
        )
    ).first()
    return None if row is None else (row.id, row.currency)
