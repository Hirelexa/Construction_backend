"""Data access only: read-only queries, no business rules, no commits.

Analytics owns no tables. It reads leads, lead sources, the duplicates log, lead activities and
campaigns (leads module), site visits, opportunities and bookings (sales), spend entries
(marketing) and projects through thin ``table()``/``column()`` views, never those modules' models.

Every query filters on the organization and the project and is set based: Postgres groups and
counts, and no lead row is loaded into the application. Leads and spend are added up separately
and joined after grouping, so 3 spend entries and 10 leads are never multiplied into 30 rows.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    ColumnElement,
    Date,
    DateTime,
    FromClause,
    Interval,
    Numeric,
    Select,
    String,
    Uuid,
    and_,
    case,
    cast,
    column,
    extract,
    func,
    literal,
    literal_column,
    or_,
    select,
    table,
    true,
    union_all,
)
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

# --- other modules' tables, by name -----------------------------------------------------------

PROJECTS = table(
    "projects",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("timezone", String),
)
LEADS = table(
    "leads",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("source_id", Uuid),
    column("campaign", String),
    column("campaign_key", String),
    column("status", String),
    column("qualification_status", String),
    column("merged_into_id", Uuid),
    column("created_at", DateTime(timezone=True)),
)
LEAD_SOURCES = table(
    "lead_sources",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("name", String),
)
LEAD_DUPLICATES = table(
    "lead_duplicates",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("lead_id", Uuid),
    column("source_id", Uuid),
    column("campaign", String),
    column("possible", Boolean),
    column("arrived_at", DateTime(timezone=True)),
)
LEAD_ACTIVITIES = table(
    "lead_activities",
    column("organization_id", Uuid),
    column("lead_id", Uuid),
    column("type", String),
    column("actor_id", Uuid),
    column("detail", String),
    column("created_at", DateTime(timezone=True)),
)
LEAD_CAMPAIGNS = table(
    "lead_campaigns",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("name", String),
    column("kind", String),
    column("status", String),
    column("tracking_key", String),
    column("actual_spend", Numeric),
    column("started_at", DateTime(timezone=True)),
    column("created_at", DateTime(timezone=True)),
)
CAMPAIGN_MEMBERS = table(
    "lead_campaign_members",
    column("organization_id", Uuid),
    column("campaign_id", Uuid),
    column("lead_id", Uuid),
)
SITE_VISITS = table(
    "site_visits",
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("lead_id", Uuid),
    column("status", String),
)
OPPORTUNITIES = table(
    "opportunities",
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("lead_id", Uuid),
)
BOOKINGS = table(
    "bookings",
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("lead_id", Uuid),
    column("status", String),
)
SPEND = table(
    "spend_entries",
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("source_id", Uuid),
    column("campaign", String),
    column("campaign_key", String),
    column("amount", Numeric),
    column("spend_date", Date),
    column("voided_at", DateTime(timezone=True)),
)

NOT_CONTACTED = "Not Contacted"
QUALIFIED = "Qualified"
# A person answering a lead: one of these activities, written by a signed-in user.
RESPONSE_TYPES = ("call", "note", "email", "follow_up", "status_change")
# The note the leads module writes when it creates a lead ("Created (manual)", see
# leads/capture.py) records the creation, not an answer.
CREATION_NOTE = "Created (%"
ONE_HOUR = timedelta(hours=1)
FUNNEL = ("leads", "contacted", "qualified", "site_visits", "opportunities", "bookings")


@dataclass(frozen=True)
class Period:
    """Calendar days in the project's timezone: ``start`` included, ``end`` excluded."""

    start: date
    end: date
    timezone: str


def _midnight(day: date, tz: str) -> ColumnElement[Any]:
    """The start of a calendar day in the project's timezone, as a moment."""
    return func.timezone(tz, cast(literal(day, Date), DateTime))


def _normalised(text: ColumnElement[Any]) -> ColumnElement[Any]:
    """A campaign name as ``campaign_key`` stores it: trimmed, spaces collapsed, lower case."""
    return func.nullif(func.lower(func.regexp_replace(func.btrim(text), r"\s+", " ", "g")), "")


def _leads_in(org: uuid.UUID, project: uuid.UUID, period: Period) -> list[ColumnElement[bool]]:
    """Leads created in the period. Merged-away leads never count; archived ones do."""
    return [
        LEADS.c.organization_id == org,
        LEADS.c.project_id == project,
        LEADS.c.merged_into_id.is_(None),
        LEADS.c.created_at >= _midnight(period.start, period.timezone),
        LEADS.c.created_at < _midnight(period.end, period.timezone),
    ]


def _spend_in(org: uuid.UUID, project: uuid.UUID, period: Period) -> list[ColumnElement[bool]]:
    return [
        SPEND.c.organization_id == org,
        SPEND.c.project_id == project,
        SPEND.c.voided_at.is_(None),
        SPEND.c.spend_date >= period.start,
        SPEND.c.spend_date < period.end,
    ]


def _flags(org: uuid.UUID, project: uuid.UUID, lead: FromClause) -> list[ColumnElement[Any]]:
    """Where each lead stands now. The visit, opportunity and booking sets are uncorrelated
    subqueries, which Postgres hashes once per query."""
    visited = select(SITE_VISITS.c.lead_id).where(
        SITE_VISITS.c.organization_id == org,
        SITE_VISITS.c.project_id == project,
        SITE_VISITS.c.status == "completed",
    )
    converted = select(OPPORTUNITIES.c.lead_id).where(
        OPPORTUNITIES.c.organization_id == org, OPPORTUNITIES.c.project_id == project
    )
    booked = select(BOOKINGS.c.lead_id).where(
        BOOKINGS.c.organization_id == org,
        BOOKINGS.c.project_id == project,
        BOOKINGS.c.status != "cancelled",
    )
    # Each step counts the leads that reached it or a later one, so the funnel never widens:
    # a booked lead also counts as contacted, qualified, visited and converted.
    is_booked = lead.c.id.in_(booked)
    is_converted = or_(lead.c.id.in_(converted), is_booked)
    is_visited = or_(lead.c.id.in_(visited), is_converted)
    is_qualified = or_(lead.c.qualification_status == QUALIFIED, is_visited)
    is_contacted = or_(lead.c.status != NOT_CONTACTED, is_qualified)
    return [
        is_contacted.label("contacted"),
        is_qualified.label("qualified"),
        is_visited.label("visited"),
        is_converted.label("converted"),
        is_booked.label("booked"),
    ]


def _counts(facts: FromClause) -> list[ColumnElement[Any]]:
    return [
        func.count().label("leads"),
        func.count().filter(facts.c.contacted).label("contacted"),
        func.count().filter(facts.c.qualified).label("qualified"),
        func.count().filter(facts.c.visited).label("site_visits"),
        func.count().filter(facts.c.converted).label("opportunities"),
        func.count().filter(facts.c.booked).label("bookings"),
    ]


def _first_response(org: uuid.UUID) -> ColumnElement[Any]:
    """When a person first answered the lead: the earliest call, note, email, follow-up or status
    change by a user (not intake, import or an automated call), after the lead was created."""
    act = LEAD_ACTIVITIES
    return (
        select(func.min(act.c.created_at))
        .where(
            act.c.organization_id == org,
            act.c.lead_id == LEADS.c.id,
            act.c.actor_id.is_not(None),
            act.c.type.in_(RESPONSE_TYPES),
            act.c.created_at >= LEADS.c.created_at,
            ~and_(act.c.type == "note", act.c.detail.like(CREATION_NOTE)),
        )
        .correlate(LEADS)
        .scalar_subquery()
    )


def _seconds(value: ColumnElement[Any]) -> ColumnElement[Any]:
    return cast(extract("epoch", value), Numeric)


class AnalyticsRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def project(self, org: uuid.UUID, project_id: uuid.UUID) -> Row[Any] | None:
        """The project's timezone and today's date there, worked out by Postgres (which has the
        timezone database)."""
        today = cast(func.timezone(PROJECTS.c.timezone, func.now()), Date)
        statement = select(PROJECTS.c.id, PROJECTS.c.timezone, today.label("today")).where(
            PROJECTS.c.id == project_id, PROJECTS.c.organization_id == org
        )
        return (await self.session.execute(statement)).first()

    # --- totals ------------------------------------------------------------------------------

    async def funnel(self, org: uuid.UUID, project: uuid.UUID, period: Period) -> Row[Any]:
        """The funnel counts and the first response figures of the period's leads, one row."""
        delay = (_first_response(org) - LEADS.c.created_at).label("delay")
        facts = (
            select(*_flags(org, project, LEADS), delay)
            .where(*_leads_in(org, project, period))
            .subquery("facts")
        )
        median = func.percentile_cont(literal_column("0.5")).within_group(facts.c.delay)
        columns = [
            *_counts(facts),
            func.count(facts.c.delay).label("responded"),
            func.count().filter(facts.c.delay <= literal(ONE_HOUR, Interval)).label("within_hour"),
            _seconds(median).label("median_seconds"),
            _seconds(func.avg(facts.c.delay)).label("average_seconds"),
        ]
        return (await self.session.execute(select(*columns))).one()

    async def spend(self, org: uuid.UUID, project: uuid.UUID, period: Period) -> Decimal:
        total = await self.session.scalar(
            select(func.coalesce(func.sum(SPEND.c.amount), 0)).where(
                *_spend_in(org, project, period)
            )
        )
        return Decimal(total or 0)

    # --- per source or campaign ----------------------------------------------------------------

    async def source_rows(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        period: Period,
        *,
        attribution: str,
        group_by: str,
        limit: int,
    ) -> list[Row[Any]]:
        """One row per source (or normalised campaign name): the funnel of the leads credited to
        it and the spend recorded against it. Each lead is credited to exactly one row, so the
        rows add up to the totals. An empty key means none. Past ``limit`` rows the smallest are
        added into the empty key, so the result stays bounded and the totals still hold."""
        source: ColumnElement[Any] = LEADS.c.source_id
        campaign: ColumnElement[Any] = LEADS.c.campaign
        origin: FromClause = LEADS
        if attribution == "last":
            # The latest real arrival of the same person, if any (a possible duplicate is a
            # different person until someone merges it).
            dup = LEAD_DUPLICATES
            last = (
                select(literal(True, Boolean).label("found"), dup.c.source_id, dup.c.campaign)
                .where(
                    dup.c.organization_id == org,
                    dup.c.lead_id == LEADS.c.id,
                    dup.c.possible.is_(False),
                )
                .order_by(dup.c.arrived_at.desc(), dup.c.id.desc())
                .limit(1)
                .lateral("last_touch")
            )
            origin = LEADS.outerjoin(last, true())
            found = last.c.found.is_(True)
            source = case((found, last.c.source_id), else_=LEADS.c.source_id)
            campaign = case((found, last.c.campaign), else_=LEADS.c.campaign)

        key: ColumnElement[Any]
        spend_key: ColumnElement[Any]
        if group_by == "source":
            key = func.coalesce(cast(source, String), "")
            label: ColumnElement[Any] = literal(None, String)
            spend_key = cast(SPEND.c.source_id, String)
            spend_label: ColumnElement[Any] = literal(None, String)
        else:
            key = func.coalesce(_normalised(campaign), "")
            label = campaign
            spend_key = func.coalesce(_normalised(SPEND.c.campaign), "")
            spend_label = SPEND.c.campaign

        facts = (
            select(*_flags(org, project, LEADS), key.label("k"), label.label("label"))
            .select_from(origin)
            .where(*_leads_in(org, project, period))
            .subquery("facts")
        )
        lead_agg = (
            select(facts.c.k, func.max(facts.c.label).label("label"), *_counts(facts))
            .group_by(facts.c.k)
            .subquery("lead_agg")
        )
        spent = (
            select(spend_key.label("k"), spend_label.label("label"), SPEND.c.amount)
            .where(*_spend_in(org, project, period))
            .subquery("spent")
        )
        spend_agg = (
            select(
                spent.c.k,
                func.max(spent.c.label).label("label"),
                func.sum(spent.c.amount).label("spend"),
            )
            .group_by(spent.c.k)
            .subquery("spend_agg")
        )
        joined = (
            select(
                func.coalesce(lead_agg.c.k, spend_agg.c.k).label("k"),
                func.coalesce(lead_agg.c.label, spend_agg.c.label).label("label"),
                *[func.coalesce(lead_agg.c[name], 0).label(name) for name in FUNNEL],
                func.coalesce(spend_agg.c.spend, 0).label("spend"),
            )
            .select_from(lead_agg.join(spend_agg, lead_agg.c.k == spend_agg.c.k, full=True))
            .subquery("joined")
        )
        ranked = select(
            joined,
            func.row_number()
            .over(
                order_by=(
                    (joined.c.k == "").desc(),  # the "none" row always keeps its place
                    joined.c.leads.desc(),
                    joined.c.spend.desc(),
                    joined.c.k,
                )
            )
            .label("rn"),
        ).subquery("ranked")
        kept = ranked.c.rn <= limit
        banded = select(
            case((kept, ranked.c.k), else_="").label("k"),
            case((kept, ranked.c.label), else_=None).label("label"),
            *[ranked.c[name] for name in FUNNEL],
            ranked.c.spend,
            case((kept, 0), else_=1).label("folded"),
        ).subquery("banded")
        columns = [
            banded.c.k,
            func.max(banded.c.label).label("label"),
            *[func.sum(banded.c[name]).label(name) for name in FUNNEL],
            func.sum(banded.c.spend).label("spend"),
            func.sum(banded.c.folded).label("folded"),
        ]
        statement = select(*columns).group_by(banded.c.k)
        return list((await self.session.execute(statement)).all())

    async def source_names(self, org: uuid.UUID, ids: Sequence[uuid.UUID]) -> dict[str, str]:
        if not ids:
            return {}
        rows = await self.session.execute(
            select(LEAD_SOURCES.c.id, cast(LEAD_SOURCES.c.name, String).label("name")).where(
                LEAD_SOURCES.c.organization_id == org, LEAD_SOURCES.c.id.in_(ids)
            )
        )
        return {str(r.id): r.name for r in rows}

    # --- over time -----------------------------------------------------------------------------

    async def trend(
        self, org: uuid.UUID, project: uuid.UUID, period: Period, interval: str
    ) -> tuple[list[Row[Any]], list[Row[Any]]]:
        """Per week or month (its first day): the funnel of the leads created in it, and the spend
        dated in it. Weeks start on Monday."""
        local = func.timezone(period.timezone, LEADS.c.created_at)
        bucket = cast(func.date_trunc(interval, local), Date)
        facts = (
            select(*_flags(org, project, LEADS), bucket.label("bucket"))
            .where(*_leads_in(org, project, period))
            .subquery("facts")
        )
        leads = select(*[facts.c.bucket, *_counts(facts)]).group_by(facts.c.bucket)
        spend_bucket = cast(func.date_trunc(interval, cast(SPEND.c.spend_date, DateTime)), Date)
        spent = (
            select(spend_bucket.label("bucket"), SPEND.c.amount)
            .where(*_spend_in(org, project, period))
            .subquery("spent")
        )
        spend = select(*[spent.c.bucket, func.sum(spent.c.amount).label("spend")]).group_by(
            spent.c.bucket
        )
        return (
            list((await self.session.execute(leads)).all()),
            list((await self.session.execute(spend)).all()),
        )

    # --- campaigns -------------------------------------------------------------------------------

    async def campaigns(
        self, org: uuid.UUID, project: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[list[Row[Any]], int]:
        """A page of the project's campaigns, newest first, each with the funnel of its people
        and its tracked spend. People: a started engagement campaign's fixed members, or the
        leads carrying an acquisition campaign's name. Merged-away leads never count."""
        c = LEAD_CAMPAIGNS
        where = (c.c.organization_id == org, c.c.project_id == project)
        page = (
            select(
                c.c.id,
                cast(c.c.name, String).label("name"),
                c.c.kind,
                c.c.status,
                c.c.tracking_key,
                c.c.actual_spend,
                c.c.started_at,
                c.c.created_at,
            )
            .where(*where)
            .order_by(c.c.created_at.desc(), c.c.id.desc())
            .limit(limit)
            .offset(offset)
            .cte("page")
        )
        members = (
            select(page.c.id.label("campaign_id"), CAMPAIGN_MEMBERS.c.lead_id)
            .select_from(
                page.join(
                    CAMPAIGN_MEMBERS,
                    and_(
                        CAMPAIGN_MEMBERS.c.campaign_id == page.c.id,
                        CAMPAIGN_MEMBERS.c.organization_id == org,
                    ),
                )
            )
            .where(page.c.kind == "engagement", page.c.started_at.is_not(None))
        )
        named = LEADS.alias("named")
        tracked = (
            select(page.c.id.label("campaign_id"), named.c.id.label("lead_id"))
            .select_from(
                page.join(
                    named,
                    and_(
                        named.c.organization_id == org,
                        named.c.project_id == project,
                        named.c.campaign_key == page.c.tracking_key,
                    ),
                )
            )
            .where(page.c.kind == "acquisition")
        )
        people = union_all(members, tracked).subquery("people")
        facts = (
            select(people.c.campaign_id, *_flags(org, project, LEADS))
            .select_from(
                people.join(
                    LEADS, and_(LEADS.c.id == people.c.lead_id, LEADS.c.organization_id == org)
                )
            )
            .where(LEADS.c.project_id == project, LEADS.c.merged_into_id.is_(None))
            .subquery("facts")
        )
        outcomes = (
            select(facts.c.campaign_id, *_counts(facts))
            .group_by(facts.c.campaign_id)
            .subquery("outcomes")
        )
        spent = (
            select(page.c.id.label("campaign_id"), func.sum(SPEND.c.amount).label("tracked"))
            .select_from(
                page.join(
                    SPEND,
                    and_(
                        SPEND.c.organization_id == org,
                        SPEND.c.project_id == project,
                        SPEND.c.campaign_key == page.c.tracking_key,
                        SPEND.c.voided_at.is_(None),
                    ),
                )
            )
            .where(page.c.kind == "acquisition")
            .group_by(page.c.id)
            .subquery("spent")
        )
        statement: Select[Any] = (
            select(
                page.c.id,
                page.c.name,
                page.c.kind,
                page.c.status,
                page.c.tracking_key,
                page.c.actual_spend,
                page.c.started_at,
                *[func.coalesce(outcomes.c[name], 0).label(name) for name in FUNNEL],
                spent.c.tracked,
            )
            .select_from(
                page.outerjoin(outcomes, outcomes.c.campaign_id == page.c.id).outerjoin(
                    spent, spent.c.campaign_id == page.c.id
                )
            )
            .order_by(page.c.created_at.desc(), page.c.id.desc())
        )
        rows = list((await self.session.execute(statement)).all())
        total = await self.session.scalar(select(func.count()).select_from(c).where(*where))
        return rows, int(total or 0)
