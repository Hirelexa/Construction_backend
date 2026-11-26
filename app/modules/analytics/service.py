"""Rules for the analytics numbers. Read only: nothing here writes or commits.

- The period is calendar days in the project's timezone, ``from`` included and ``to`` excluded,
  at most 366 days, the last 90 days by default. Leads are counted when they were created in it
  and followed to where they stand now; spend is counted by its date.
- Every cost and ratio is worked out here, once, from the counts: a zero denominator gives
  ``None``. Money is rounded to 2 places and ratios to 4, half up, only at the end.
- Each query is bounded: by the period, by the row limit, or by the page.
"""

import uuid
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError, UnprocessableError
from app.core.pagination import Page, PageParams
from app.modules.analytics.repository import FUNNEL, AnalyticsRepository, Period
from app.modules.analytics.schemas import (
    Attribution,
    CampaignRow,
    FirstResponse,
    Funnel,
    GroupBy,
    Interval,
    OverviewOut,
    PeopleBasis,
    SourceRow,
    SourcesOut,
    SpendBasis,
    Totals,
    TrendOut,
    TrendPoint,
    Visits,
)
from app.modules.auth.dependencies import AuthContext

MAX_RANGE_DAYS = 366
DEFAULT_DAYS = 90
MAX_ROWS = 100
OTHER = "Other / not set"
_CENT = Decimal("0.01")
_RATIO = Decimal("0.0001")
_HOUR = Decimal(3600)


def _money(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _per(spend: Decimal | None, count: float) -> Decimal | None:
    return None if spend is None or count == 0 else _money(spend / Decimal(str(count)))


def _ratio(part: float, whole: float) -> Decimal | None:
    if whole == 0:
        return None
    return (Decimal(str(part)) / Decimal(str(whole))).quantize(_RATIO, ROUND_HALF_UP)


def _hours(seconds: Any) -> Decimal | None:
    return None if seconds is None else (Decimal(seconds) / _HOUR).quantize(_CENT, ROUND_HALF_UP)


def _roas(revenue: Decimal, spend: Decimal | None) -> Decimal | None:
    if spend is None or spend == 0:
        return None
    return (revenue / spend).quantize(_CENT, ROUND_HALF_UP)


def funnel(counts: dict[str, Any], spend: Decimal, revenue: Decimal = Decimal(0)) -> Funnel:
    return Funnel(
        **counts,
        spend=_money(spend),
        cost_per_lead=_per(spend, counts["leads"]),
        cost_per_qualified_lead=_per(spend, counts["qualified"]),
        cost_per_booking=_per(spend, counts["bookings"]),
        lead_to_booking_rate=_ratio(counts["bookings"], counts["leads"]),
        revenue=_money(revenue),
        roas=_roas(revenue, spend),
        contact_rate=_ratio(counts["contacted"], counts["leads"]),
        qualification_rate=_ratio(counts["qualified"], counts["leads"]),
    )


def _count(value: Any) -> int | float:
    """A whole count, or a linear share rounded to 2 places."""
    number = Decimal(value or 0)
    if number == number.to_integral_value():
        return int(number)
    return float(number.quantize(_CENT, ROUND_HALF_UP))


def _counts(row: Any) -> dict[str, Any]:
    return {name: _count(getattr(row, name)) for name in FUNNEL}


def _revenue(row: Any) -> Decimal:
    return Decimal(getattr(row, "revenue", 0) or 0)


def bucket_start(day: date, interval: str) -> date:
    """The first day of the week (Monday) or month holding ``day``, as Postgres truncates it."""
    return day - timedelta(days=day.weekday()) if interval == "week" else day.replace(day=1)


def next_bucket(start: date, interval: str) -> date:
    if interval == "week":
        return start + timedelta(days=7)
    return date(start.year + start.month // 12, start.month % 12 + 1, 1)


class AnalyticsService:
    def __init__(self, session: AsyncSession) -> None:
        self.repo = AnalyticsRepository(session)

    async def _period(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        date_from: date | None,
        date_to: date | None,
    ) -> Period:
        project = await self.repo.project(auth.organization.id, project_id)
        if project is None:
            raise NotFoundError("Project not found.")
        end = date_to or project.today + timedelta(days=1)
        start = date_from or end - timedelta(days=DEFAULT_DAYS)
        if not start < end:
            raise UnprocessableError("'from' must be before 'to'.")
        if (end - start).days > MAX_RANGE_DAYS:
            raise UnprocessableError(f"The period can be at most {MAX_RANGE_DAYS} days.")
        return Period(start=start, end=end, timezone=project.timezone)

    async def _totals(self, org: uuid.UUID, project_id: uuid.UUID, period: Period) -> Totals:
        row = await self.repo.funnel(org, project_id, period)
        counts = _counts(row)
        base = funnel(counts, await self.repo.spend(org, project_id, period), _revenue(row))
        seen = await self.repo.visits(org, project_id, period)
        return Totals(
            **base.model_dump(),
            visits=Visits(
                planned=int(seen.planned),
                no_shows=int(seen.no_shows),
                no_show_rate=_ratio(int(seen.no_shows), int(seen.planned)),
            ),
            first_response=FirstResponse(
                responded=int(row.responded),
                median_hours=_hours(row.median_seconds),
                average_hours=_hours(row.average_seconds),
                within_hour=int(row.within_hour),
                within_hour_rate=_ratio(int(row.within_hour), counts["leads"]),
            ),
        )

    async def overview(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        *,
        date_from: date | None,
        date_to: date | None,
    ) -> OverviewOut:
        org = auth.organization.id
        period = await self._period(auth, project_id, date_from, date_to)
        length = period.end - period.start
        earlier = Period(period.start - length, period.start, period.timezone)
        return OverviewOut(
            date_from=period.start,
            date_to=period.end,
            timezone=period.timezone,
            current=await self._totals(org, project_id, period),
            previous_from=earlier.start,
            previous_to=earlier.end,
            previous=await self._totals(org, project_id, earlier),
        )

    async def sources(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        *,
        date_from: date | None,
        date_to: date | None,
        attribution: Attribution,
        group_by: GroupBy,
    ) -> SourcesOut:
        org = auth.organization.id
        period = await self._period(auth, project_id, date_from, date_to)
        rows = await self.repo.source_rows(
            org, project_id, period, attribution=attribution, group_by=group_by, limit=MAX_ROWS
        )
        names: dict[str, str] = {}
        if group_by == "source":
            names = await self.repo.source_names(org, [uuid.UUID(r.k) for r in rows if r.k])
        out: list[SourceRow] = []
        for r in rows:
            base = funnel(_counts(r), Decimal(r.spend), _revenue(r))
            label = (names.get(r.k) if group_by == "source" else r.label) if r.k else None
            out.append(SourceRow(**base.model_dump(), key=r.k or None, label=label or OTHER))
        # Biggest first; the "Other / not set" row last.
        out.sort(key=lambda s: (s.key is None, -s.leads, -s.spend, s.label.lower()))
        total_counts = {
            name: _count(sum(Decimal(str(getattr(s, name))) for s in out)) for name in FUNNEL
        }
        return SourcesOut(
            date_from=period.start,
            date_to=period.end,
            timezone=period.timezone,
            attribution=attribution,
            group_by=group_by,
            rows=out,
            total=funnel(
                total_counts,
                sum((s.spend for s in out), Decimal(0)),
                sum((s.revenue for s in out), Decimal(0)),
            ),
            folded=sum(int(r.folded) for r in rows),
        )

    async def trend(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        *,
        date_from: date | None,
        date_to: date | None,
        interval: Interval,
    ) -> TrendOut:
        org = auth.organization.id
        period = await self._period(auth, project_id, date_from, date_to)
        lead_rows, spend_rows = await self.repo.trend(org, project_id, period, interval)
        leads = {r.bucket: r for r in lead_rows}
        spend = {r.bucket: Decimal(r.spend) for r in spend_rows}
        points: list[TrendPoint] = []
        start = bucket_start(period.start, interval)
        while start < period.end:  # at most 54 weeks or 13 months
            row = leads.get(start)
            counts = _counts(row) if row is not None else dict.fromkeys(FUNNEL, 0)
            following = next_bucket(start, interval)
            points.append(
                TrendPoint(
                    start=max(start, period.start),
                    end=min(following, period.end),
                    leads=int(counts["leads"]),
                    qualified=int(counts["qualified"]),
                    site_visits=int(counts["site_visits"]),
                    bookings=int(counts["bookings"]),
                    spend=_money(spend.get(start, Decimal(0))),
                )
            )
            start = following
        return TrendOut(
            date_from=period.start,
            date_to=period.end,
            timezone=period.timezone,
            interval=interval,
            points=points,
        )

    async def campaigns(
        self, auth: AuthContext, project_id: uuid.UUID, *, page: PageParams
    ) -> Page[CampaignRow]:
        """Each campaign over its whole life: not limited by the period."""
        org = auth.organization.id
        if await self.repo.project(org, project_id) is None:
            raise NotFoundError("Project not found.")
        rows, total = await self.repo.campaigns(
            org, project_id, limit=page.limit, offset=page.offset
        )
        return Page[CampaignRow](
            items=[self._campaign(r) for r in rows],
            total=total,
            limit=page.limit,
            offset=page.offset,
        )

    @staticmethod
    def _campaign(r: Any) -> CampaignRow:
        basis: PeopleBasis
        if r.kind == "engagement":
            basis = "members" if r.started_at is not None else "not_started"
        else:
            basis = "tracking_name" if r.tracking_key else "no_tracking_name"
        spend: Decimal | None = None
        spend_basis: SpendBasis | None = None
        if r.actual_spend is not None:
            spend, spend_basis = Decimal(r.actual_spend), "recorded"
        elif r.tracked is not None:
            spend, spend_basis = Decimal(r.tracked), "tracked"
        counts = _counts(r)
        revenue = _revenue(r)
        sent = max(int(r.app_sent or 0), int(r.sent or 0))
        delivered = max(int(r.app_delivered or 0), int(r.delivered or 0))
        responded = None if r.responded is None else int(r.responded)
        return CampaignRow(
            id=r.id,
            name=r.name,
            kind=r.kind,
            status=r.status,
            people_basis=basis,
            people=counts["leads"],
            qualified=counts["qualified"],
            site_visits=counts["site_visits"],
            converted=counts["opportunities"],
            booked=counts["bookings"],
            spend=None if spend is None else _money(spend),
            spend_basis=spend_basis,
            cost_per_qualified_lead=_per(spend, counts["qualified"]),
            cost_per_booking=_per(spend, counts["bookings"]),
            revenue=_money(revenue),
            roas=_roas(revenue, spend),
            sent=sent,
            delivered=delivered,
            responded=responded,
            response_rate=None if responded is None else _ratio(responded, delivered or sent),
        )
