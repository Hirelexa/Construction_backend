"""Data access only: no business rules, no commits.

Every method takes the organization (and the project where it applies) and filters on it. Row level
security is a second wall behind this one, not a substitute for it. The read paths select columns
(projections), not entities. ``apply_lead_filters`` is the one filter, including who may see which
lead, and the list, the stats, the export and the bulk actions all go through it, so "assign
everything I can see on this filter" selects exactly what the list showed.
"""

import base64
import binascii
import operator
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import reduce
from typing import Any, cast

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Integer,
    Numeric,
    Select,
    String,
    Uuid,
    and_,
    case,
    column,
    delete,
    exists,
    false,
    func,
    literal,
    or_,
    select,
    table,
    text,
    true,
    tuple_,
    union,
    union_all,
    update,
)
from sqlalchemy import cast as sa_cast
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.errors import UnprocessableError
from app.modules.leads.models import (
    IntakeKey,
    Lead,
    LeadActivity,
    LeadAssignmentMember,
    LeadAssignmentRule,
    LeadCampaign,
    LeadCampaignAudience,
    LeadCampaignMember,
    LeadCaptureForm,
    LeadCounter,
    LeadDocument,
    LeadDuplicate,
    LeadFavourite,
    LeadImport,
    LeadImportError,
    LeadIntakeEvent,
    LeadList,
    LeadListMember,
    LeadScoringModel,
    LeadSegment,
    LeadSource,
    LeadSubSource,
)

# Tables owned by other modules are touched through a thin construct, never their models.
USERS = table(
    "users",
    column("id", Uuid),
    column("name", String),
    column("status", String),
    column("organization_id", Uuid),
)
PARTNERS = table(
    "partners",
    column("id", Uuid),
    column("name", String),
    column("status", String),
    column("organization_id", Uuid),
)
PROJECTS = table(
    "projects",
    column("id", Uuid),
    column("name", String),
    column("organization_id", Uuid),
    column("timezone", String),
)

# Read by segment conditions on the sales pipeline and on engagement (thin views, never models).
SITE_VISITS = table(
    "site_visits",
    column("organization_id", Uuid),
    column("lead_id", Uuid),
    column("status", String),
    column("scheduled_at", DateTime(timezone=True)),
)
OPPORTUNITIES = table(
    "opportunities",
    column("organization_id", Uuid),
    column("lead_id", Uuid),
    column("stage_id", Uuid),
)
OUTREACH_MESSAGES = table(
    "outreach_messages",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("lead_id", Uuid),
    column("channel", String),
    column("status", String),
    column("subject", String),
    column("body", String),
    column("queued_at", DateTime(timezone=True)),
    column("sent_at", DateTime(timezone=True)),
)
OPPORTUNITY_STAGES = table(
    "opportunity_stages",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("name", String),
    column("sort_order", Integer),
    column("is_active", Boolean),
)
VOICE_CALLS = table(
    "voice_calls",
    column("organization_id", Uuid),
    column("lead_id", Uuid),
    column("outcome", String),
    column("disposition", String),
    column("created_at", DateTime(timezone=True)),
)
# The outreach module's consent rows: a merge carries them over (opted-out wins).
LEAD_CONSENTS = table(
    "lead_consents",
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("lead_id", Uuid),
    column("channel", String),
    column("status", String),
    column("source", String),
    column("note", String),
    column("changed_by", Uuid),
    column("changed_at", DateTime(timezone=True)),
)
OUTREACH_MESSAGES = table(
    "outreach_messages",
    column("organization_id", Uuid),
    column("lead_id", Uuid),
    column("channel", String),
    column("status", String),
    column("queued_at", DateTime(timezone=True)),
)

PHONE_ONLY = text("phone_e164 IS NOT NULL AND merged_into_id IS NULL AND anonymized_at IS NULL")


@dataclass(frozen=True)
class Viewer:
    """Who is looking. Without ``see_all`` a person sees the leads they own or created."""

    user_id: uuid.UUID
    see_all: bool


@dataclass(frozen=True)
class LeadFilters:
    ids: Sequence[uuid.UUID] = field(default_factory=tuple)
    source_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    source_kind: Sequence[str] = field(default_factory=tuple)
    sub_source_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    partner_id: Sequence[uuid.UUID] = field(default_factory=tuple)  # brought by any of them
    campaign: str | None = None
    status: Sequence[str] = field(default_factory=tuple)
    qualification: Sequence[str] = field(default_factory=tuple)
    rating: Sequence[str] = field(default_factory=tuple)
    owner_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    unassigned: bool = False
    created_from: datetime | None = None
    created_to: datetime | None = None
    follow_up_due: bool = False
    archived: bool | None = False  # None: archived or not
    include_merged: bool = False
    q: str | None = None
    labels: Sequence[str] = field(default_factory=tuple)  # has any of them
    inactive_since: datetime | None = None  # no activity after this moment
    site_visit: bool | None = None  # True: at least one completed visit, False: none
    # scheduled: a visit coming up; missed / cancelled: the latest visit was a no-show / cancelled
    site_visit_state: str | None = None
    budget_known: bool | None = None
    property_type_known: bool | None = None
    opportunity_stages: Sequence[str] = field(default_factory=tuple)  # names, ignoring case
    booking: bool | None = None  # a live booking (True) or none (False)
    email_replied: bool | None = None
    ai_call_outcomes: Sequence[str] = field(default_factory=tuple)
    ai_call_dispositions: Sequence[str] = field(default_factory=tuple)
    in_campaigns: Sequence[uuid.UUID] = field(default_factory=tuple)  # a member of any of them
    message_channel: str | None = None
    message_statuses: Sequence[str] = field(default_factory=tuple)
    list_id: uuid.UUID | None = None  # members of this list
    in_lists: Sequence[uuid.UUID] = field(default_factory=tuple)  # members of any of these lists
    budget_min: Decimal | None = None  # leads without a budget never match a budget filter
    budget_max: Decimal | None = None
    property_types: Sequence[str] = field(default_factory=tuple)  # looking for any of them
    purchase_timeline: Sequence[str] = field(default_factory=tuple)
    cities: Sequence[str] = field(default_factory=tuple)  # any of them, ignoring case
    nri: bool | None = None
    score_min: int | None = None  # the lead's score (0..100) at least this
    score_max: int | None = None
    # The project's score as SQL (``score_sql``), set by the service with score_min / score_max.
    score: Any = None
    campaign_id: uuid.UUID | None = None  # resolved by the service into ``audience_ids``
    audience_ids: Any = None  # a query of lead ids to keep (a campaign's people)
    # A boolean over ``Lead`` built by ``matching`` / ``leaving_out`` (segment groups).
    predicate: Any = None
    segment_id: uuid.UUID | None = None  # resolved by the service into ``segment``
    # A segment's rules, applied on top of (AND) everything above.
    segment: "LeadFilters | None" = None


def _visit_state(state: str) -> Any:
    """scheduled: a visit coming up; missed / cancelled: the lead's latest visit (by its time)
    was a no-show / was cancelled."""
    visit = SITE_VISITS.c
    if state == "scheduled":
        return exists().where(
            visit.organization_id == Lead.organization_id,
            visit.lead_id == Lead.id,
            visit.status == "scheduled",
            visit.scheduled_at >= func.now(),
        )
    latest = (
        select(visit.status)
        .where(visit.organization_id == Lead.organization_id, visit.lead_id == Lead.id)
        .order_by(visit.scheduled_at.desc())
        .limit(1)
        .correlate(Lead)
        .scalar_subquery()
    )
    return latest == ("no_show" if state == "missed" else "cancelled")


def _like(value: str) -> str:
    return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _conditions(f: LeadFilters) -> list[Any]:
    """``f``'s own conditions, one clause each. Who may see a lead, archive state and merges are
    not among them: ``apply_lead_filters`` adds those once, for the whole query."""
    clauses: list[Any] = []
    if f.ids:
        clauses.append(Lead.id.in_(f.ids))
    if f.source_id:
        clauses.append(Lead.source_id.in_(f.source_id))
    if f.source_kind:
        source_alias = aliased(LeadSource)
        clauses.append(
            exists().where(
                source_alias.id == Lead.source_id,
                source_alias.organization_id == Lead.organization_id,
                source_alias.kind.in_(f.source_kind),
            )
        )
    if f.sub_source_id:
        clauses.append(Lead.sub_source_id.in_(f.sub_source_id))
    if f.partner_id:
        clauses.append(Lead.partner_id.in_(f.partner_id))
    if f.campaign:
        clauses.append(Lead.campaign.ilike(_like(f.campaign), escape="\\"))
    if f.status:
        clauses.append(Lead.status.in_(f.status))
    if f.qualification:
        clauses.append(Lead.qualification_status.in_(f.qualification))
    if f.rating:
        rated = [r for r in f.rating if r != "Unknown"]
        rating = shown_rating()
        clauses.append(
            or_(rating.in_(rated), rating.is_(None)) if "Unknown" in f.rating else rating.in_(rated)
        )
    if f.unassigned:
        clauses.append(Lead.owner_id.is_(None))
    elif f.owner_id:
        clauses.append(Lead.owner_id.in_(f.owner_id))
    if f.created_from:
        clauses.append(Lead.created_at >= f.created_from)
    if f.created_to:
        clauses.append(Lead.created_at <= f.created_to)
    if f.follow_up_due:
        clauses.append(Lead.next_follow_up_at.is_not(None))
        clauses.append(Lead.next_follow_up_at <= func.now())
    if f.q:
        term = f.q.strip()
        digits = "".join(ch for ch in term if ch.isdigit())
        lead_code = func.concat("LD-", func.lpad(sa_cast(Lead.lead_number, String), 6, "0"))
        full_name = func.trim(
            func.concat(
                func.coalesce(Lead.first_name, ""),
                " ",
                func.coalesce(Lead.last_name, ""),
            )
        )
        source_alias = aliased(LeadSource)
        sub_source_alias = aliased(LeadSubSource)
        found = [
            full_name.ilike(_like(term), escape="\\"),
            Lead.email.ilike(_like(term), escape="\\"),
            lead_code.ilike(_like(term), escape="\\"),
            exists().where(
                source_alias.id == Lead.source_id,
                source_alias.organization_id == Lead.organization_id,
                source_alias.name.ilike(_like(term), escape="\\"),
            ),
            exists().where(
                sub_source_alias.id == Lead.sub_source_id,
                sub_source_alias.organization_id == Lead.organization_id,
                sub_source_alias.name.ilike(_like(term), escape="\\"),
            ),
        ]
        if digits:
            found.append(Lead.phone_e164.like(f"%{digits}%"))
            stripped = digits.lstrip("0")
            if stripped:
                found.append(sa_cast(Lead.lead_number, String).like(f"%{stripped}%"))
        clauses.append(or_(*found))
    if f.labels:
        clauses.append(Lead.labels.overlap(list(f.labels)))
    if f.inactive_since:
        clauses.append(Lead.activity_at <= f.inactive_since)
    if f.site_visit is not None:
        clauses.append(Lead.site_visit_count > 0 if f.site_visit else Lead.site_visit_count == 0)
    if f.site_visit_state is not None:
        clauses.append(_visit_state(f.site_visit_state))
    if f.budget_known is not None:
        clauses.append(Lead.budget.is_not(None) if f.budget_known else Lead.budget.is_(None))
    if f.property_type_known is not None:
        known = func.cardinality(Lead.property_types) > 0
        clauses.append(known if f.property_type_known else ~known)
    if f.opportunity_stages:
        stage = OPPORTUNITY_STAGES
        clauses.append(
            exists().where(
                OPPORTUNITIES.c.organization_id == Lead.organization_id,
                OPPORTUNITIES.c.lead_id == Lead.id,
                stage.c.id == OPPORTUNITIES.c.stage_id,
                func.lower(stage.c.name).in_(sorted({s.lower() for s in f.opportunity_stages})),
            )
        )
    if f.booking is not None:
        booked = exists().where(
            BOOKINGS.c.organization_id == Lead.organization_id,
            BOOKINGS.c.lead_id == Lead.id,
            BOOKINGS.c.status != "cancelled",
        )
        clauses.append(booked if f.booking else ~booked)
    if f.email_replied is not None:
        clauses.append(Lead.email_replied.is_(f.email_replied))
    if f.ai_call_outcomes or f.ai_call_dispositions:
        call: list[Any] = [
            VOICE_CALLS.c.organization_id == Lead.organization_id,
            VOICE_CALLS.c.lead_id == Lead.id,
        ]
        if f.ai_call_outcomes:
            call.append(VOICE_CALLS.c.outcome.in_(f.ai_call_outcomes))
        if f.ai_call_dispositions:
            call.append(VOICE_CALLS.c.disposition.in_(f.ai_call_dispositions))
        clauses.append(exists().where(*call))
    if f.in_campaigns:
        clauses.append(
            exists().where(
                LeadCampaignMember.lead_id == Lead.id,
                LeadCampaignMember.campaign_id.in_(f.in_campaigns),
            )
        )
    if f.message_statuses:
        sent: list[Any] = [
            OUTREACH_MESSAGES.c.organization_id == Lead.organization_id,
            OUTREACH_MESSAGES.c.lead_id == Lead.id,
            OUTREACH_MESSAGES.c.status.in_(f.message_statuses),
        ]
        if f.message_channel:
            sent.append(OUTREACH_MESSAGES.c.channel == f.message_channel)
        clauses.append(exists().where(*sent))
    if f.list_id:
        clauses.append(
            exists().where(LeadListMember.list_id == f.list_id, LeadListMember.lead_id == Lead.id)
        )
    if f.in_lists:
        clauses.append(
            exists().where(
                LeadListMember.list_id.in_(f.in_lists), LeadListMember.lead_id == Lead.id
            )
        )
    if f.budget_min is not None:
        clauses.append(Lead.budget >= f.budget_min)
    if f.budget_max is not None:
        clauses.append(Lead.budget <= f.budget_max)
    if f.property_types:
        clauses.append(Lead.property_types.overlap(list(f.property_types)))
    if f.purchase_timeline:
        timelines = [t for t in f.purchase_timeline if t != "unknown"]
        clauses.append(
            or_(Lead.purchase_timeline.in_(timelines), Lead.purchase_timeline.is_(None))
            if "unknown" in f.purchase_timeline
            else Lead.purchase_timeline.in_(timelines)
        )
    if f.cities:
        clauses.append(func.lower(Lead.city).in_(sorted({c.strip().lower() for c in f.cities})))
    if f.nri is not None:
        clauses.append(Lead.nri.is_(f.nri))
    if f.score_min is not None or f.score_max is not None:
        if f.score is None:
            raise RuntimeError("A score condition needs the project's score (score_sql).")
        if f.score_min is not None:
            clauses.append(f.score >= f.score_min)
        if f.score_max is not None:
            clauses.append(f.score <= f.score_max)
    if f.audience_ids is not None:
        clauses.append(Lead.id.in_(f.audience_ids))
    if f.predicate is not None:
        clauses.append(f.predicate)
    return clauses


def shown_rating() -> Any:
    """The lead's rating as every page shows it: ``Booked`` while it has a live booking, and only
    then, whatever a later call, note or edit set the stored rating to. A stored ``Booked`` with no
    live booking behind it gives way to the temperature worked out from the lead's activity."""
    booked = exists().where(
        BOOKINGS.c.organization_id == Lead.organization_id,
        BOOKINGS.c.lead_id == Lead.id,
        BOOKINGS.c.status != "cancelled",
    )
    return case(
        (booked, "Booked"),
        (Lead.rating == "Booked", Lead.temperature_band),
        else_=Lead.rating,
    )


def apply_lead_filters(statement: Select[Any], f: LeadFilters, viewer: Viewer) -> Select[Any]:
    """The one filter. Merged leads are always hidden; archived ones only when asked for."""
    if not f.include_merged:
        statement = statement.where(Lead.merged_into_id.is_(None))
    if f.archived is not None:
        statement = statement.where(
            Lead.archived_at.is_not(None) if f.archived else Lead.archived_at.is_(None)
        )
    if not viewer.see_all:
        statement = statement.where(
            or_(Lead.owner_id == viewer.user_id, Lead.created_by == viewer.user_id)
        )
    clauses = _conditions(f)
    if clauses:
        statement = statement.where(*clauses)
    if f.segment is not None:
        statement = apply_lead_filters(statement, f.segment, viewer)
    return statement


def matching(filters: Sequence[LeadFilters], match: str = "all") -> Any:
    """Whether a lead meets all (or any) of ``filters``, as one boolean over ``Lead``. Only the
    filters' own conditions: the query it goes into applies visibility, archive state and merges.
    A filter with no condition is met by every lead."""
    met = [and_(true(), *_conditions(f)) for f in filters]
    if match == "any":
        return or_(false(), *met)
    return and_(true(), *met)


def leaving_out(filters: Sequence[LeadFilters], match: str = "all") -> Any:
    """Leads that do not meet ``matching(filters, match)``. A condition on an empty field (no
    rating, no budget) is unknown in SQL, not false; such a lead is not left out."""
    return matching(filters, match).is_not(true())


# --- the lead score (docs/LEAD_SCORING.md) -------------------------------------------------

CRORE = Decimal(10_000_000)
FIFTY_LAKH = Decimal(5_000_000)
SCORE_CLOSED = ("Lost", "Junk/Invalid")  # always score 0


@dataclass(frozen=True)
class Scoring:
    """A project's scoring model: points per factor (every name in ``score_factors``) and the
    lowest score of the High and Medium bands."""

    weights: Mapping[str, int]
    high_from: int
    medium_from: int


def score_factors() -> dict[str, Any]:
    """When each factor applies, as SQL over ``Lead``, in the order a breakdown lists them. A
    condition on an empty field (no rating, no budget) is unknown, so that factor does not apply."""
    now = func.now()
    return {
        "rating_hot": Lead.rating == "Hot",
        "rating_warm": Lead.rating == "Warm",
        "rating_cold": Lead.rating == "Cold",
        "qualified": Lead.qualification_status == "Qualified",
        "budget_1cr_plus": Lead.budget >= CRORE,
        "budget_50l_to_1cr": and_(Lead.budget >= FIFTY_LAKH, Lead.budget < CRORE),
        "budget_below_50l": Lead.budget < FIFTY_LAKH,
        "timeline_immediate": Lead.purchase_timeline == "immediate",
        "timeline_30_days": Lead.purchase_timeline == "30_days",
        "timeline_90_days": Lead.purchase_timeline == "90_days",
        "timeline_6_months": Lead.purchase_timeline == "6_months",
        "property_type_known": func.cardinality(Lead.property_types) > 0,
        "site_visit_done": Lead.site_visit_count > 0,
        "status_interested": Lead.status.in_(("Interested", "Requested Callback")),
        "status_active": Lead.status == "Active",
        "active_7_days": Lead.activity_at > now - timedelta(days=7),
        "inactive_30_days": Lead.activity_at <= now - timedelta(days=30),
        "email_replied": Lead.email_replied.is_(True),
    }


def score_points(scoring: Scoring) -> dict[str, Any]:
    """Each factor's points for a lead as SQL: its weight when it applies, otherwise 0. The weights
    are bound parameters, so every project's score is the same statement."""
    return {
        name: case((applies, literal(scoring.weights[name], Integer)), else_=0)
        for name, applies in score_factors().items()
    }


def score_sql(scoring: Scoring) -> Any:
    """The lead's score, 0 to 100, worked out when read: the points of every factor that applies,
    clamped; a Lost or Junk lead always scores 0."""
    total = reduce(operator.add, score_points(scoring).values())
    clamped = func.least(100, func.greatest(0, total, type_=Integer), type_=Integer)
    return case((Lead.status.in_(SCORE_CLOSED), 0), else_=clamped)


def band_sql(score: Any, scoring: Scoring) -> Any:
    return case(
        (score >= scoring.high_from, "High"),
        (score >= scoring.medium_from, "Medium"),
        else_="Low",
    )


def encode_cursor(created_at: datetime, lead_id: uuid.UUID) -> str:
    raw = f"{created_at.isoformat()}|{lead_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        stamp, ident = base64.urlsafe_b64decode(padded.encode()).decode().split("|")
        parsed = datetime.fromisoformat(stamp)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed, uuid.UUID(ident)
    except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise UnprocessableError("The cursor is not valid.") from exc


def format_number(number: int) -> str:
    return f"LD-{number:06d}"


def _latest_note(column_expr: Any) -> Any:
    return (
        select(column_expr)
        .where(
            LeadActivity.organization_id == Lead.organization_id,
            LeadActivity.lead_id == Lead.id,
            LeadActivity.type == "note",
        )
        .order_by(LeadActivity.created_at.desc())
        .limit(1)
        .correlate(Lead)
        .scalar_subquery()
    )


def _latest_outreach(channel: str) -> Any:
    return (
        select(OUTREACH_MESSAGES.c.status)
        .where(
            OUTREACH_MESSAGES.c.organization_id == Lead.organization_id,
            OUTREACH_MESSAGES.c.lead_id == Lead.id,
            OUTREACH_MESSAGES.c.channel == channel,
        )
        .order_by(OUTREACH_MESSAGES.c.queued_at.desc())
        .limit(1)
        .correlate(Lead)
        .scalar_subquery()
    )


def _latest_call(column_expr: Any) -> Any:
    return (
        select(column_expr)
        .where(
            VOICE_CALLS.c.organization_id == Lead.organization_id,
            VOICE_CALLS.c.lead_id == Lead.id,
        )
        .order_by(VOICE_CALLS.c.created_at.desc())
        .limit(1)
        .correlate(Lead)
        .scalar_subquery()
    )


def _row_columns(viewer: Viewer, scoring: Scoring | None = None) -> tuple[Any, ...]:
    """A list row's columns; with ``scoring``, also the lead's score and its band."""
    is_favourite = exists().where(
        LeadFavourite.lead_id == Lead.id, LeadFavourite.user_id == viewer.user_id
    )
    dup_count = (
        select(func.count())
        .where(LeadDuplicate.lead_id == Lead.id, LeadDuplicate.possible.is_(False))
        .correlate(Lead)
        .scalar_subquery()
    )
    note_count = (
        select(func.count())
        .where(LeadActivity.lead_id == Lead.id, LeadActivity.type == "note")
        .correlate(Lead)
        .scalar_subquery()
    )
    scored: tuple[Any, ...] = ()
    if scoring is not None:
        score = score_sql(scoring)
        scored = (score.label("score"), band_sql(score, scoring).label("score_band"))
    return (
        Lead.id,
        Lead.lead_number,
        Lead.first_name,
        Lead.last_name,
        Lead.email,
        Lead.phone_e164.label("phone"),
        Lead.status,
        Lead.qualification_status,
        shown_rating().label("rating"),
        Lead.source_id,
        LeadSource.name.label("source_name"),
        LeadSource.kind.label("source_kind"),
        Lead.sub_source_id,
        LeadSubSource.name.label("sub_source_name"),
        Lead.partner_id,
        PARTNERS.c.name.label("partner_name"),
        Lead.campaign,
        Lead.owner_id,
        USERS.c.name.label("owner_name"),
        Lead.next_follow_up_at,
        Lead.site_visit_count,
        Lead.labels,
        Lead.budget,
        Lead.lost_reason,
        Lead.property_types,
        Lead.purchase_timeline,
        Lead.city,
        Lead.nri,
        dup_count.label("duplicate_count"),
        note_count.label("notes_count"),
        _latest_note(LeadActivity.detail).label("latest_note"),
        _latest_note(LeadActivity.created_at).label("latest_note_at"),
        Lead.email_replied,
        _latest_outreach("whatsapp").label("latest_whatsapp_status"),
        _latest_outreach("email").label("latest_email_status"),
        _latest_call(VOICE_CALLS.c.outcome).label("latest_call_outcome"),
        _latest_call(VOICE_CALLS.c.disposition).label("latest_call_disposition"),
        is_favourite.label("is_favourite"),
        (Lead.archived_at.is_not(None)).label("archived"),
        Lead.created_at,
        Lead.activity_at,
        *scored,
    )


def _with_joins(statement: Select[Any]) -> Select[Any]:
    """Names are joined in the same query, so a list is one query, not one per row."""
    return (
        statement.select_from(Lead)
        .outerjoin(
            LeadSource,
            and_(
                LeadSource.id == Lead.source_id, LeadSource.organization_id == Lead.organization_id
            ),
        )
        .outerjoin(
            LeadSubSource,
            and_(
                LeadSubSource.id == Lead.sub_source_id,
                LeadSubSource.organization_id == Lead.organization_id,
            ),
        )
        .outerjoin(
            USERS,
            and_(USERS.c.id == Lead.owner_id, USERS.c.organization_id == Lead.organization_id),
        )
        .outerjoin(
            PARTNERS,
            and_(
                PARTNERS.c.id == Lead.partner_id,
                PARTNERS.c.organization_id == Lead.organization_id,
            ),
        )
    )


STAT_GROUPS = ("source", "sub_source", "campaign", "status", "owner", "day", "project")


class LeadRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- small lookups (other modules' tables, by raw SQL on purpose) -------------------------

    async def project_exists(self, org: uuid.UUID, project: uuid.UUID) -> bool:
        found = await self.session.scalar(
            select(literal(1)).where(PROJECTS.c.id == project, PROJECTS.c.organization_id == org)
        )
        return found is not None

    async def user_names(self, org: uuid.UUID, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        rows = await self.session.execute(
            select(USERS.c.id, USERS.c.name).where(
                USERS.c.organization_id == org, USERS.c.id.in_(ids)
            )
        )
        return {r[0]: r[1] for r in rows}

    async def active_user_ids(self, org: uuid.UUID, ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        if not ids:
            return set()
        rows = await self.session.scalars(
            select(USERS.c.id).where(
                USERS.c.organization_id == org, USERS.c.id.in_(ids), USERS.c.status == "active"
            )
        )
        return set(rows)

    # --- partners ------------------------------------------------------------------------------

    async def partner_name(self, org: uuid.UUID, partner_id: uuid.UUID) -> str | None:
        """The name of a partner who can still bring leads (not terminated), or None."""
        return await self.session.scalar(
            select(PARTNERS.c.name).where(
                PARTNERS.c.organization_id == org,
                PARTNERS.c.id == partner_id,
                PARTNERS.c.status != "terminated",
            )
        )

    async def partner_names(self, org: uuid.UUID, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        rows = await self.session.execute(
            select(PARTNERS.c.id, PARTNERS.c.name).where(
                PARTNERS.c.organization_id == org, PARTNERS.c.id.in_(ids)
            )
        )
        return {r[0]: r[1] for r in rows}

    async def set_partner(self, org: uuid.UUID, lead_id: uuid.UUID, partner_id: uuid.UUID) -> None:
        await self.session.execute(
            update(Lead)
            .where(Lead.organization_id == org, Lead.id == lead_id)
            .values(partner_id=partner_id)
        )

    # --- sources -------------------------------------------------------------------------------

    async def sources(self, org: uuid.UUID) -> tuple[list[LeadSource], list[LeadSubSource]]:
        sources = list(
            await self.session.scalars(
                select(LeadSource)
                .where(LeadSource.organization_id == org)
                .order_by(LeadSource.sort_order, LeadSource.name)
            )
        )
        subs = list(
            await self.session.scalars(
                select(LeadSubSource)
                .where(LeadSubSource.organization_id == org)
                .order_by(LeadSubSource.name)
            )
        )
        return sources, subs

    async def source(self, org: uuid.UUID, source_id: uuid.UUID) -> LeadSource | None:
        return await self.session.scalar(
            select(LeadSource).where(LeadSource.id == source_id, LeadSource.organization_id == org)
        )

    async def source_by_name(self, org: uuid.UUID, name: str) -> LeadSource | None:
        return await self.session.scalar(
            select(LeadSource).where(LeadSource.organization_id == org, LeadSource.name == name)
        )

    async def sub_source(self, org: uuid.UUID, sub_id: uuid.UUID) -> LeadSubSource | None:
        return await self.session.scalar(
            select(LeadSubSource).where(
                LeadSubSource.id == sub_id, LeadSubSource.organization_id == org
            )
        )

    async def sub_source_by_name(
        self, org: uuid.UUID, source_id: uuid.UUID, name: str
    ) -> LeadSubSource | None:
        return await self.session.scalar(
            select(LeadSubSource).where(
                LeadSubSource.organization_id == org,
                LeadSubSource.source_id == source_id,
                LeadSubSource.name == name,
            )
        )

    # --- lead numbers and creation ------------------------------------------------------------

    async def next_lead_number(self, org: uuid.UUID) -> int:
        """One atomic upsert: two simultaneous leads never get the same number."""
        upsert = (
            pg_insert(LeadCounter)
            .values(organization_id=org, last_number=1)
            .on_conflict_do_update(
                index_elements=[LeadCounter.organization_id],
                set_={"last_number": LeadCounter.last_number + 1},
            )
            .returning(LeadCounter.last_number)
        )
        return int(await self.session.scalar(upsert) or 0)

    async def insert_lead(self, values: dict[str, Any]) -> uuid.UUID | None:
        """``INSERT ... ON CONFLICT DO NOTHING RETURNING``: None means the phone is taken."""
        statement = (
            pg_insert(Lead)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[Lead.project_id, Lead.phone_e164], index_where=PHONE_ONLY
            )
            .returning(Lead.id)
        )
        return await self.session.scalar(statement)

    async def lead_by_phone(self, project: uuid.UUID, phone: str) -> Lead | None:
        return await self.session.scalar(
            select(Lead)
            .where(
                Lead.project_id == project,
                Lead.phone_e164 == phone,
                Lead.merged_into_id.is_(None),
                Lead.anonymized_at.is_(None),
            )
            .with_for_update()
        )

    async def lead_by_email(
        self, project: uuid.UUID, email: str, exclude: uuid.UUID | None = None
    ) -> uuid.UUID | None:
        statement = select(Lead.id).where(
            Lead.project_id == project,
            Lead.email == email,
            Lead.merged_into_id.is_(None),
            Lead.anonymized_at.is_(None),
        )
        if exclude:
            statement = statement.where(Lead.id != exclude)
        return await self.session.scalar(statement.limit(1))

    async def add_duplicate(self, **values: Any) -> None:
        self.session.add(LeadDuplicate(**values))
        await self.session.flush()

    async def add_activities(self, rows: list[dict[str, Any]]) -> None:
        if rows:
            await self.session.execute(LeadActivity.__table__.insert(), rows)  # type: ignore[attr-defined]

    async def touch(self, lead_id: uuid.UUID, **values: Any) -> None:
        await self.session.execute(
            update(Lead).where(Lead.id == lead_id).values(activity_at=func.now(), **values)
        )

    # --- reads ---------------------------------------------------------------------------------

    def _scoped(self, org: uuid.UUID, project: uuid.UUID | None, columns: Sequence[Any]) -> Any:
        statement = select(*columns).where(Lead.organization_id == org)
        if project is not None:
            statement = statement.where(Lead.project_id == project)
        return statement

    async def list_rows(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        f: LeadFilters,
        viewer: Viewer,
        *,
        limit: int,
        cursor: str | None,
        scoring: Scoring,
    ) -> tuple[list[Row[Any]], str | None]:
        statement = _with_joins(self._scoped(org, project, _row_columns(viewer, scoring)))
        statement = apply_lead_filters(statement, f, viewer)
        if cursor:
            stamp, ident = decode_cursor(cursor)
            statement = statement.where(tuple_(Lead.created_at, Lead.id) < tuple_(stamp, ident))
        statement = statement.order_by(Lead.created_at.desc(), Lead.id.desc()).limit(limit + 1)
        rows = list((await self.session.execute(statement)).all())
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            next_cursor = encode_cursor(rows[-1].created_at, rows[-1].id)
        return rows, next_cursor

    async def row(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        lead_id: uuid.UUID,
        viewer: Viewer,
        scoring: Scoring,
    ) -> Row[Any] | None:
        statement = _with_joins(self._scoped(org, project, _row_columns(viewer, scoring)))
        # A merged lead still resolves (anything that points at it keeps working).
        statement = apply_lead_filters(statement, LeadFilters(ids=(lead_id,)), viewer)
        return cast("Row[Any] | None", (await self.session.execute(statement)).first())

    async def any_state_row(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        lead_id: uuid.UUID,
        viewer: Viewer,
        scoring: Scoring,
    ) -> Row[Any] | None:
        """Like ``row`` but also finds archived leads (the detail page opens them)."""
        statement = _with_joins(self._scoped(org, project, _row_columns(viewer, scoring))).where(
            Lead.id == lead_id
        )
        if not viewer.see_all:
            statement = statement.where(
                or_(Lead.owner_id == viewer.user_id, Lead.created_by == viewer.user_id)
            )
        return cast("Row[Any] | None", (await self.session.execute(statement)).first())

    async def lead_full(
        self, org: uuid.UUID, project: uuid.UUID, lead_id: uuid.UUID, viewer: Viewer
    ) -> Lead | None:
        statement = select(Lead).where(
            Lead.id == lead_id, Lead.organization_id == org, Lead.project_id == project
        )
        if not viewer.see_all:
            statement = statement.where(
                or_(Lead.owner_id == viewer.user_id, Lead.created_by == viewer.user_id)
            )
        return await self.session.scalar(statement)

    async def lock_for_update(
        self, org: uuid.UUID, project: uuid.UUID, lead_id: uuid.UUID, viewer: Viewer
    ) -> Lead | None:
        statement = select(Lead).where(
            Lead.id == lead_id, Lead.organization_id == org, Lead.project_id == project
        )
        if not viewer.see_all:
            statement = statement.where(
                or_(Lead.owner_id == viewer.user_id, Lead.created_by == viewer.user_id)
            )
        return await self.session.scalar(statement.with_for_update())

    async def select_ids(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        f: LeadFilters,
        viewer: Viewer,
        limit: int,
    ) -> list[uuid.UUID]:
        statement = apply_lead_filters(self._scoped(org, project, (Lead.id,)), f, viewer)
        return list(await self.session.scalars(statement.order_by(Lead.id).limit(limit)))

    async def lock_many(self, org: uuid.UUID, ids: Sequence[uuid.UUID]) -> list[Lead]:
        """Row locks in id order, so two bulk actions cannot deadlock."""
        return list(
            await self.session.scalars(
                select(Lead)
                .where(Lead.organization_id == org, Lead.id.in_(ids))
                .order_by(Lead.id)
                .with_for_update()
            )
        )

    async def stats(
        self,
        org: uuid.UUID,
        project: uuid.UUID | None,
        f: LeadFilters,
        viewer: Viewer,
        group_by: str,
    ) -> list[tuple[str | None, str | None, int]]:
        """One grouped query: (key, label, count)."""
        key: Any
        label: Any
        joins: list[Any] = []
        if group_by == "source":
            key, label = Lead.source_id, LeadSource.name
            joins = [
                (
                    LeadSource,
                    and_(LeadSource.id == Lead.source_id, LeadSource.organization_id == org),
                )
            ]
        elif group_by == "sub_source":
            key, label = Lead.sub_source_id, LeadSubSource.name
            joins = [
                (
                    LeadSubSource,
                    and_(
                        LeadSubSource.id == Lead.sub_source_id,
                        LeadSubSource.organization_id == org,
                    ),
                )
            ]
        elif group_by == "campaign":
            key, label = Lead.campaign, Lead.campaign
        elif group_by == "status":
            key, label = Lead.status, Lead.status
        elif group_by == "owner":
            key, label = Lead.owner_id, USERS.c.name
            joins = [(USERS, and_(USERS.c.id == Lead.owner_id, USERS.c.organization_id == org))]
        elif group_by == "project":
            key, label = Lead.project_id, PROJECTS.c.name
            joins = [
                (
                    PROJECTS,
                    and_(PROJECTS.c.id == Lead.project_id, PROJECTS.c.organization_id == org),
                )
            ]
        else:  # day
            key = func.to_char(func.date_trunc("day", Lead.created_at), "YYYY-MM-DD")
            label = key
        statement = self._scoped(
            org, project, (key.label("key"), label.label("label"), func.count())
        )
        for target, on in joins:
            statement = statement.outerjoin(target, on)
        statement = apply_lead_filters(statement, f, viewer)
        statement = statement.group_by(key, label).order_by(
            func.count().desc(), label.asc().nulls_last()
        )
        rows = (await self.session.execute(statement.limit(500))).all()
        return [(None if r[0] is None else str(r[0]), r[1], int(r[2])) for r in rows]

    async def export_batch(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        f: LeadFilters,
        viewer: Viewer,
        *,
        after: tuple[datetime, uuid.UUID] | None,
        limit: int,
    ) -> list[Row[Any]]:
        statement = _with_joins(self._scoped(org, project, _row_columns(viewer)))
        statement = apply_lead_filters(statement, f, viewer)
        if after:
            statement = statement.where(tuple_(Lead.created_at, Lead.id) < tuple_(*after))
        statement = statement.order_by(Lead.created_at.desc(), Lead.id.desc()).limit(limit)
        return list((await self.session.execute(statement)).all())

    # --- scoring -------------------------------------------------------------------------------

    async def scoring_model(
        self, org: uuid.UUID, project: uuid.UUID, *, lock: bool = False
    ) -> LeadScoringModel | None:
        statement = select(LeadScoringModel).where(
            LeadScoringModel.organization_id == org, LeadScoringModel.project_id == project
        )
        if lock:
            statement = statement.with_for_update()
        return await self.session.scalar(statement)

    async def score_distribution(
        self, org: uuid.UUID, project: uuid.UUID, scoring: Scoring
    ) -> tuple[int, int, int]:
        """How many of the project's current leads (not archived, not merged) fall in each band
        (high, medium, low). Every lead counts, whoever is asking: these are counts only."""
        scores = apply_lead_filters(
            self._scoped(org, project, (score_sql(scoring).label("score"),)),
            LeadFilters(),
            Viewer(user_id=uuid.UUID(int=0), see_all=True),
        ).subquery()
        score = scores.c.score
        row = (
            await self.session.execute(
                select(
                    func.count().filter(score >= scoring.high_from),
                    func.count().filter(score >= scoring.medium_from, score < scoring.high_from),
                    func.count().filter(score < scoring.medium_from),
                )
            )
        ).one()
        return int(row[0]), int(row[1]), int(row[2])

    async def score_parts(
        self, org: uuid.UUID, project: uuid.UUID, lead_id: uuid.UUID, scoring: Scoring
    ) -> Row[Any] | None:
        """The lead's status, score and each factor's points (labelled by factor name), from the
        same SQL as the score itself, so a breakdown always adds up to the score shown."""
        points = [p.label(name) for name, p in score_points(scoring).items()]
        statement = select(Lead.status, score_sql(scoring).label("score"), *points).where(
            Lead.id == lead_id, Lead.organization_id == org, Lead.project_id == project
        )
        return (await self.session.execute(statement)).first()

    # --- detail extras -------------------------------------------------------------------------

    async def activities(
        self, org: uuid.UUID, lead_id: uuid.UUID, limit: int
    ) -> list[LeadActivity]:
        """The lead's own log plus the logs of leads merged into it (the rows are append-only, so
        they cannot be moved; they are read through the merge link instead)."""
        merged = select(Lead.id).where(Lead.merged_into_id == lead_id, Lead.organization_id == org)
        return list(
            await self.session.scalars(
                select(LeadActivity)
                .where(
                    LeadActivity.organization_id == org,
                    or_(LeadActivity.lead_id == lead_id, LeadActivity.lead_id.in_(merged)),
                )
                .order_by(LeadActivity.created_at.desc(), LeadActivity.id.desc())
                .limit(limit)
            )
        )

    async def get_activity(
        self, org: uuid.UUID, lead_id: uuid.UUID, activity_id: uuid.UUID
    ) -> LeadActivity | None:
        """One entry of the lead's own log or of a lead merged into it."""
        merged = select(Lead.id).where(Lead.merged_into_id == lead_id, Lead.organization_id == org)
        return await self.session.scalar(
            select(LeadActivity).where(
                LeadActivity.id == activity_id,
                LeadActivity.organization_id == org,
                or_(LeadActivity.lead_id == lead_id, LeadActivity.lead_id.in_(merged)),
            )
        )

    async def completion_of(self, org: uuid.UUID, follow_up_id: uuid.UUID) -> LeadActivity | None:
        return await self.session.scalar(
            select(LeadActivity).where(
                LeadActivity.organization_id == org,
                LeadActivity.type == "follow_up_done",
                LeadActivity.ref_id == follow_up_id,
            )
        )

    async def earliest_open_follow_up(self, org: uuid.UUID, lead_id: uuid.UUID) -> datetime | None:
        """When the next follow-up that is not completed yet is due (None when there is none)."""
        merged = select(Lead.id).where(Lead.merged_into_id == lead_id, Lead.organization_id == org)
        done = select(LeadActivity.ref_id).where(
            LeadActivity.organization_id == org,
            LeadActivity.type == "follow_up_done",
            LeadActivity.ref_id.is_not(None),
        )
        return await self.session.scalar(
            select(func.min(LeadActivity.follow_up_at)).where(
                LeadActivity.organization_id == org,
                LeadActivity.type == "follow_up",
                LeadActivity.follow_up_at.is_not(None),
                or_(LeadActivity.lead_id == lead_id, LeadActivity.lead_id.in_(merged)),
                LeadActivity.id.not_in(done),
            )
        )

    async def duplicates(
        self, org: uuid.UUID, lead_id: uuid.UUID, limit: int
    ) -> list[tuple[LeadDuplicate, str | None]]:
        rows = await self.session.execute(
            select(LeadDuplicate, LeadSource.name)
            .outerjoin(
                LeadSource,
                and_(
                    LeadSource.id == LeadDuplicate.source_id,
                    LeadSource.organization_id == LeadDuplicate.organization_id,
                ),
            )
            .where(LeadDuplicate.organization_id == org, LeadDuplicate.lead_id == lead_id)
            .order_by(LeadDuplicate.arrived_at.desc(), LeadDuplicate.id.desc())
            .limit(limit)
        )
        return [(row[0], row[1]) for row in rows]

    async def also_enquired(
        self, org: uuid.UUID, project: uuid.UUID, phone: str
    ) -> list[tuple[uuid.UUID, str, uuid.UUID]]:
        """The same number in another project of this organization (uses ix_leads_phone_org)."""
        rows = await self.session.execute(
            select(Lead.project_id, PROJECTS.c.name, Lead.id)
            .join(PROJECTS, PROJECTS.c.id == Lead.project_id)
            .where(
                Lead.organization_id == org,
                Lead.phone_e164 == phone,
                Lead.project_id != project,
                Lead.merged_into_id.is_(None),
                Lead.anonymized_at.is_(None),
            )
            .limit(10)
        )
        return [(r[0], r[1], r[2]) for r in rows]

    async def move_duplicates(
        self, org: uuid.UUID, from_lead: uuid.UUID, to_lead: uuid.UUID
    ) -> None:
        await self.session.execute(
            update(LeadDuplicate)
            .where(LeadDuplicate.organization_id == org, LeadDuplicate.lead_id == from_lead)
            .values(lead_id=to_lead)
        )

    # --- favourites ----------------------------------------------------------------------------

    async def add_favourites(
        self, org: uuid.UUID, user: uuid.UUID, ids: Sequence[uuid.UUID]
    ) -> None:
        if ids:
            statement = pg_insert(LeadFavourite).values(
                [{"organization_id": org, "user_id": user, "lead_id": i} for i in ids]
            )
            await self.session.execute(statement.on_conflict_do_nothing())

    async def remove_favourites(self, user: uuid.UUID, ids: Sequence[uuid.UUID]) -> None:
        if ids:
            await self.session.execute(
                delete(LeadFavourite).where(
                    LeadFavourite.user_id == user, LeadFavourite.lead_id.in_(ids)
                )
            )

    async def favourite_ids(self, user: uuid.UUID, ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        if not ids:
            return set()
        return set(
            await self.session.scalars(
                select(LeadFavourite.lead_id).where(
                    LeadFavourite.user_id == user, LeadFavourite.lead_id.in_(ids)
                )
            )
        )

    async def erase_intake_payloads(self, org: uuid.UUID, ids: Sequence[uuid.UUID]) -> None:
        await self.session.execute(
            update(LeadIntakeEvent)
            .where(LeadIntakeEvent.organization_id == org, LeadIntakeEvent.lead_id.in_(ids))
            .values(payload=None)
        )

    # --- assignment ----------------------------------------------------------------------------

    async def rules(
        self, org: uuid.UUID, project: uuid.UUID
    ) -> list[tuple[LeadAssignmentRule, list[uuid.UUID]]]:
        rules = list(
            await self.session.scalars(
                select(LeadAssignmentRule).where(
                    LeadAssignmentRule.organization_id == org,
                    LeadAssignmentRule.project_id == project,
                )
            )
        )
        members: dict[uuid.UUID, list[uuid.UUID]] = {r.id: [] for r in rules}
        if rules:
            rows = await self.session.execute(
                select(LeadAssignmentMember.rule_id, LeadAssignmentMember.user_id)
                .where(
                    LeadAssignmentMember.organization_id == org,
                    LeadAssignmentMember.rule_id.in_(members),
                )
                .order_by(LeadAssignmentMember.position, LeadAssignmentMember.user_id)
            )
            for rule_id, user_id in rows:
                members[rule_id].append(user_id)
        return [(r, members[r.id]) for r in rules]

    async def rule_for(
        self, org: uuid.UUID, project: uuid.UUID, source_id: uuid.UUID
    ) -> LeadAssignmentRule | None:
        return await self.session.scalar(
            select(LeadAssignmentRule).where(
                LeadAssignmentRule.organization_id == org,
                LeadAssignmentRule.project_id == project,
                LeadAssignmentRule.source_id == source_id,
            )
        )

    async def upsert_rule(
        self, org: uuid.UUID, project: uuid.UUID, source_id: uuid.UUID, auto_assign: bool
    ) -> uuid.UUID:
        statement = (
            pg_insert(LeadAssignmentRule)
            .values(
                id=uuid.uuid4(),
                organization_id=org,
                project_id=project,
                source_id=source_id,
                auto_assign=auto_assign,
            )
            .on_conflict_do_update(
                index_elements=[LeadAssignmentRule.project_id, LeadAssignmentRule.source_id],
                set_={"auto_assign": auto_assign},
            )
            .returning(LeadAssignmentRule.id)
        )
        return uuid.UUID(str(await self.session.scalar(statement)))

    async def set_members(
        self, org: uuid.UUID, rule_id: uuid.UUID, user_ids: list[uuid.UUID]
    ) -> None:
        await self.session.execute(
            delete(LeadAssignmentMember).where(
                LeadAssignmentMember.organization_id == org, LeadAssignmentMember.rule_id == rule_id
            )
        )
        if user_ids:
            await self.session.execute(
                LeadAssignmentMember.__table__.insert(),  # type: ignore[attr-defined]
                [
                    {"organization_id": org, "rule_id": rule_id, "user_id": u, "position": i}
                    for i, u in enumerate(user_ids)
                ],
            )

    async def next_assignee(self, org: uuid.UUID, rule: LeadAssignmentRule) -> uuid.UUID | None:
        """Round robin. The cursor is advanced by one atomic UPDATE, so two simultaneous leads
        never take the same turn; suspended users are skipped."""
        turn = await self.session.scalar(
            update(LeadAssignmentRule)
            .where(LeadAssignmentRule.id == rule.id)
            .values(round_robin_cursor=LeadAssignmentRule.round_robin_cursor + 1)
            .returning(LeadAssignmentRule.round_robin_cursor - 1)
        )
        rows = (
            await self.session.execute(
                select(LeadAssignmentMember.user_id, LeadAssignmentMember.weight)
                .join(
                    USERS,
                    and_(
                        USERS.c.id == LeadAssignmentMember.user_id,
                        USERS.c.organization_id == org,
                        USERS.c.status == "active",
                    ),
                )
                .where(
                    LeadAssignmentMember.organization_id == org,
                    LeadAssignmentMember.rule_id == rule.id,
                    LeadAssignmentMember.is_available.is_(True),
                )
                .order_by(LeadAssignmentMember.position, LeadAssignmentMember.user_id)
            )
        ).all()
        slots = [uid for uid, w in rows for _ in range(max(1, int(w or 1)))]
        if not slots:
            return rule.fallback_user_id
        chosen = slots[int(turn or 0) % len(slots)]
        await self.session.execute(
            update(LeadAssignmentMember)
            .where(
                LeadAssignmentMember.rule_id == rule.id,
                LeadAssignmentMember.user_id == chosen,
            )
            .values(last_assigned_at=func.now())
        )
        return chosen

    # --- intake keys and events ----------------------------------------------------------------

    async def key_by_hash(self, key_hash: str) -> IntakeKey | None:
        return await self.session.scalar(select(IntakeKey).where(IntakeKey.key_hash == key_hash))

    async def keys(self, org: uuid.UUID, project: uuid.UUID) -> list[IntakeKey]:
        return list(
            await self.session.scalars(
                select(IntakeKey)
                .where(IntakeKey.organization_id == org, IntakeKey.project_id == project)
                .order_by(IntakeKey.created_at)
            )
        )

    # --- capture forms (QR & web links) --------------------------------------------------------

    async def form_by_token(self, token: str) -> LeadCaptureForm | None:
        return await self.session.scalar(
            select(LeadCaptureForm).where(LeadCaptureForm.token == token)
        )

    async def forms(
        self, org: uuid.UUID, project: uuid.UUID, *, source_id: uuid.UUID | None = None
    ) -> list[tuple[LeadCaptureForm, str]]:
        statement = (
            select(LeadCaptureForm, sa_cast(LeadSource.name, String).label("source_name"))
            .join(
                LeadSource,
                and_(
                    LeadSource.id == LeadCaptureForm.source_id,
                    LeadSource.organization_id == LeadCaptureForm.organization_id,
                ),
            )
            .where(
                LeadCaptureForm.organization_id == org,
                LeadCaptureForm.project_id == project,
            )
            .order_by(LeadCaptureForm.created_at.desc())
        )
        if source_id is not None:
            statement = statement.where(LeadCaptureForm.source_id == source_id)
        rows = await self.session.execute(statement)
        return [(r[0], str(r[1])) for r in rows]

    async def get_form(
        self, org: uuid.UUID, project: uuid.UUID, form_id: uuid.UUID
    ) -> tuple[LeadCaptureForm, str] | None:
        row = (
            await self.session.execute(
                select(LeadCaptureForm, sa_cast(LeadSource.name, String).label("source_name"))
                .join(
                    LeadSource,
                    and_(
                        LeadSource.id == LeadCaptureForm.source_id,
                        LeadSource.organization_id == LeadCaptureForm.organization_id,
                    ),
                )
                .where(
                    LeadCaptureForm.id == form_id,
                    LeadCaptureForm.organization_id == org,
                    LeadCaptureForm.project_id == project,
                )
            )
        ).first()
        return (row[0], str(row[1])) if row is not None else None

    async def delete_form(self, org: uuid.UUID, project: uuid.UUID, form_id: uuid.UUID) -> bool:
        result = await self.session.execute(
            delete(LeadCaptureForm).where(
                LeadCaptureForm.id == form_id,
                LeadCaptureForm.organization_id == org,
                LeadCaptureForm.project_id == project,
            )
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def record_form_submission(self, form_id: uuid.UUID) -> None:
        await self.session.execute(
            update(LeadCaptureForm)
            .where(LeadCaptureForm.id == form_id)
            .values(
                submissions_count=LeadCaptureForm.submissions_count + 1,
                last_submitted_at=func.now(),
            )
        )

    async def public_form_labels(
        self, org: uuid.UUID, project: uuid.UUID, source_id: uuid.UUID
    ) -> tuple[str, str, str | None, str, bool]:
        """Organization name, project name, project city, source name and source active flag."""
        row = (
            await self.session.execute(
                text(
                    "SELECT o.name AS org_name, p.name AS project_name, p.city AS project_city, "
                    "s.name::text AS source_name, s.is_active AS source_active "
                    "FROM projects p "
                    "JOIN organizations o ON o.id = p.organization_id "
                    "JOIN lead_sources s ON s.organization_id = p.organization_id "
                    "AND s.id = :source "
                    "WHERE p.id = :project AND p.organization_id = :org"
                ),
                {"org": org, "project": project, "source": source_id},
            )
        ).first()
        if row is None:
            return ("", "", None, "", False)
        return (
            str(row.org_name),
            str(row.project_name),
            row.project_city,
            str(row.source_name),
            bool(row.source_active),
        )

    async def rejected_counts(self, org: uuid.UUID, project: uuid.UUID) -> dict[uuid.UUID, int]:
        rows = await self.session.execute(
            select(LeadIntakeEvent.intake_key_id, func.count())
            .where(
                LeadIntakeEvent.organization_id == org,
                LeadIntakeEvent.project_id == project,
                LeadIntakeEvent.outcome == "rejected",
                LeadIntakeEvent.intake_key_id.is_not(None),
                LeadIntakeEvent.received_at >= func.now() - text("interval '7 days'"),
            )
            .group_by(LeadIntakeEvent.intake_key_id)
        )
        return {r[0]: int(r[1]) for r in rows if r[0] is not None}

    async def event_by_external(
        self, project: uuid.UUID, source_id: uuid.UUID, external_id: str
    ) -> LeadIntakeEvent | None:
        return await self.session.scalar(
            select(LeadIntakeEvent).where(
                LeadIntakeEvent.project_id == project,
                LeadIntakeEvent.source_id == source_id,
                LeadIntakeEvent.external_id == external_id,
                LeadIntakeEvent.outcome != "rejected",
            )
        )

    async def purge_intake_payloads(self, *, days: int, batch: int) -> int:
        """Set old payloads to NULL (the row stays), a bounded batch at a time."""
        old = (
            select(LeadIntakeEvent.id)
            .where(
                LeadIntakeEvent.payload.is_not(None),
                LeadIntakeEvent.received_at < func.now() - func.make_interval(0, 0, 0, days),
            )
            .limit(batch)
            .scalar_subquery()
        )
        result = await self.session.execute(
            update(LeadIntakeEvent).where(LeadIntakeEvent.id.in_(old)).values(payload=None)
        )
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    # --- imports -------------------------------------------------------------------------------

    async def add_import(self, **values: Any) -> LeadImport:
        record = LeadImport(**values)
        self.session.add(record)
        await self.session.flush()
        return record

    async def add_import_errors(self, import_id: uuid.UUID, issues: list[dict[str, Any]]) -> None:
        if issues:
            await self.session.execute(
                LeadImportError.__table__.insert(),  # type: ignore[attr-defined]
                [{"import_id": import_id, **i} for i in issues],
            )

    async def get_import(
        self, org: uuid.UUID, project: uuid.UUID, import_id: uuid.UUID
    ) -> LeadImport | None:
        return await self.session.scalar(
            select(LeadImport).where(
                LeadImport.id == import_id,
                LeadImport.organization_id == org,
                LeadImport.project_id == project,
            )
        )

    async def import_errors(self, import_id: uuid.UUID, limit: int) -> list[LeadImportError]:
        return list(
            await self.session.scalars(
                select(LeadImportError)
                .where(LeadImportError.import_id == import_id)
                .order_by(LeadImportError.row_number, LeadImportError.id)
                .limit(limit)
            )
        )

    async def existing_phones(self, project: uuid.UUID, phones: Sequence[str]) -> set[str]:
        if not phones:
            return set()
        return set(
            await self.session.scalars(
                select(Lead.phone_e164).where(
                    Lead.project_id == project,
                    Lead.phone_e164.in_(phones),
                    Lead.merged_into_id.is_(None),
                    Lead.anonymized_at.is_(None),
                )
            )
        )

    async def get_lead(
        self, org: uuid.UUID, project: uuid.UUID, lead_id: uuid.UUID, viewer: Viewer
    ) -> Lead | None:
        statement = select(Lead).where(
            Lead.id == lead_id, Lead.organization_id == org, Lead.project_id == project
        )
        if not viewer.see_all:
            statement = statement.where(
                or_(Lead.owner_id == viewer.user_id, Lead.created_by == viewer.user_id)
            )
        return await self.session.scalar(statement)

    async def project_name(self, org: uuid.UUID, project_id: uuid.UUID) -> str | None:
        return await self.session.scalar(
            select(PROJECTS.c.name).where(
                PROJECTS.c.organization_id == org, PROJECTS.c.id == project_id
            )
        )

    async def list_documents(self, org: uuid.UUID, lead_id: uuid.UUID) -> Sequence[Row[Any]]:
        statement = (
            select(
                LeadDocument.id,
                LeadDocument.lead_id,
                LeadDocument.file_name,
                LeadDocument.content_type,
                LeadDocument.size_bytes,
                LeadDocument.uploaded_by,
                USERS.c.name.label("uploaded_by_name"),
                LeadDocument.created_at,
            )
            .outerjoin(USERS, USERS.c.id == LeadDocument.uploaded_by)
            .where(LeadDocument.organization_id == org, LeadDocument.lead_id == lead_id)
            .order_by(LeadDocument.created_at.desc())
        )
        return (await self.session.execute(statement)).all()

    async def get_document(
        self, org: uuid.UUID, lead_id: uuid.UUID, document_id: uuid.UUID
    ) -> LeadDocument | None:
        return await self.session.scalar(
            select(LeadDocument).where(
                LeadDocument.organization_id == org,
                LeadDocument.lead_id == lead_id,
                LeadDocument.id == document_id,
            )
        )

    async def add_document(self, doc: LeadDocument) -> None:
        self.session.add(doc)

    async def delete_document(self, doc: LeadDocument) -> None:
        await self.session.delete(doc)

    async def list_outreach_for_lead(
        self, org: uuid.UUID, lead_id: uuid.UUID, limit: int = 50
    ) -> Sequence[Any]:
        statement = (
            select(
                OUTREACH_MESSAGES.c.id,
                OUTREACH_MESSAGES.c.channel,
                OUTREACH_MESSAGES.c.status,
                OUTREACH_MESSAGES.c.subject,
                OUTREACH_MESSAGES.c.body,
                func.coalesce(OUTREACH_MESSAGES.c.sent_at, OUTREACH_MESSAGES.c.queued_at).label(
                    "created_at"
                ),
            )
            .where(
                OUTREACH_MESSAGES.c.organization_id == org,
                OUTREACH_MESSAGES.c.lead_id == lead_id,
            )
            .order_by(
                func.coalesce(OUTREACH_MESSAGES.c.sent_at, OUTREACH_MESSAGES.c.queued_at).desc()
            )
            .limit(limit)
        )
        return (await self.session.execute(statement)).all()


# --- lists and segments ------------------------------------------------------------------------

MEMBER_CHUNK = 1000  # rows per INSERT, well under the driver's parameter limit


class AudienceRepository:
    """Queries for lists and segments. Member counts use the same filter as the leads list, so a
    count never includes a lead the caller could not open, nor an archived or merged one."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def count_leads(
        self, org: uuid.UUID, project: uuid.UUID, f: LeadFilters, viewer: Viewer
    ) -> int:
        statement = select(func.count(Lead.id)).where(
            Lead.organization_id == org, Lead.project_id == project
        )
        statement = apply_lead_filters(statement, f, viewer)
        return int(await self.session.scalar(statement) or 0)

    async def user_name(self, user_id: uuid.UUID | None) -> str | None:
        if user_id is None:
            return None
        name = await self.session.scalar(select(USERS.c.name).where(USERS.c.id == user_id))
        return cast("str | None", name)

    # --- lists ---------------------------------------------------------------------------------

    async def lists(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        viewer: Viewer,
        *,
        q: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[Row[Any]], int]:
        where = [LeadList.organization_id == org, LeadList.project_id == project]
        if q:
            where.append(LeadList.name.ilike(_like(q), escape="\\"))
        members: Select[Any] = cast(
            "Select[Any]",
            select(LeadListMember.list_id.label("list_id"), func.count(Lead.id).label("n"))
            .join(Lead, Lead.id == LeadListMember.lead_id)
            .where(LeadListMember.organization_id == org, LeadListMember.project_id == project),
        )
        counts = apply_lead_filters(members, LeadFilters(), viewer)
        counts_sq = counts.group_by(LeadListMember.list_id).subquery()
        statement = (
            select(
                LeadList,
                func.coalesce(counts_sq.c.n, 0).label("member_count"),
                USERS.c.name.label("created_by_name"),
            )
            .outerjoin(counts_sq, counts_sq.c.list_id == LeadList.id)
            .outerjoin(USERS, USERS.c.id == LeadList.created_by)
            .where(*where)
            .order_by(func.lower(LeadList.name), LeadList.id)
            .limit(limit)
            .offset(offset)
        )
        rows = list((await self.session.execute(statement)).all())
        total = await self.session.scalar(select(func.count(LeadList.id)).where(*where))
        return rows, int(total or 0)

    async def list_one(
        self, org: uuid.UUID, project: uuid.UUID, list_id: uuid.UUID, *, lock: bool = False
    ) -> LeadList | None:
        statement = select(LeadList).where(
            LeadList.id == list_id, LeadList.organization_id == org, LeadList.project_id == project
        )
        if lock:
            statement = statement.with_for_update()
        return cast("LeadList | None", await self.session.scalar(statement))

    async def add_members(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        list_id: uuid.UUID,
        lead_ids: Sequence[uuid.UUID],
        added_by: uuid.UUID | None,
    ) -> int:
        """Adds the leads that are not in the list yet and returns how many that was. A lead that
        is already there is left alone: the primary key decides, so two people adding the same
        lead at the same moment still give one membership."""
        added = 0
        for start in range(0, len(lead_ids), MEMBER_CHUNK):
            chunk = lead_ids[start : start + MEMBER_CHUNK]
            statement = (
                pg_insert(LeadListMember)
                .values(
                    [
                        {
                            "organization_id": org,
                            "project_id": project,
                            "list_id": list_id,
                            "lead_id": lead_id,
                            "added_by": added_by,
                        }
                        for lead_id in chunk
                    ]
                )
                .on_conflict_do_nothing(index_elements=["list_id", "lead_id"])
                .returning(LeadListMember.lead_id)
            )
            added += len(list(await self.session.scalars(statement)))
        return added

    async def remove_members(self, list_id: uuid.UUID, lead_ids: Sequence[uuid.UUID]) -> int:
        result = await self.session.execute(
            delete(LeadListMember)
            .where(LeadListMember.list_id == list_id, LeadListMember.lead_id.in_(lead_ids))
            .returning(LeadListMember.lead_id)
        )
        return len(result.all())

    async def touch_list(self, list_id: uuid.UUID) -> None:
        await self.session.execute(
            update(LeadList).where(LeadList.id == list_id).values(updated_at=func.now())
        )

    async def move_memberships(self, org: uuid.UUID, source: uuid.UUID, target: uuid.UUID) -> None:
        """A merged lead's lists pass to the lead it was merged into. Where both were in the same
        list, the survivor stays in it once."""
        moved = select(
            LeadListMember.organization_id,
            LeadListMember.project_id,
            LeadListMember.list_id,
            literal(target, Uuid).label("lead_id"),
            LeadListMember.added_by,
            LeadListMember.added_at,
        ).where(LeadListMember.organization_id == org, LeadListMember.lead_id == source)
        await self.session.execute(
            pg_insert(LeadListMember)
            .from_select(
                ["organization_id", "project_id", "list_id", "lead_id", "added_by", "added_at"],
                moved,
            )
            .on_conflict_do_nothing(index_elements=["list_id", "lead_id"])
        )
        await self.session.execute(
            delete(LeadListMember).where(
                LeadListMember.organization_id == org, LeadListMember.lead_id == source
            )
        )

    async def label_counts(self, org: uuid.UUID, project: uuid.UUID, limit: int) -> list[Any]:
        """The labels on the project's current leads, most used first."""
        label = func.unnest(Lead.labels).label("label")
        each = (
            select(label)
            .where(
                Lead.organization_id == org,
                Lead.project_id == project,
                Lead.merged_into_id.is_(None),
                Lead.archived_at.is_(None),
            )
            .subquery()
        )
        rows = await self.session.execute(
            select(each.c.label, func.count().label("leads"))
            .group_by(each.c.label)
            .order_by(func.count().desc(), each.c.label)
            .limit(limit)
        )
        return list(rows)

    async def stage_names(self, org: uuid.UUID, project: uuid.UUID) -> list[str]:
        stage = OPPORTUNITY_STAGES
        rows = await self.session.scalars(
            select(sa_cast(stage.c.name, String))
            .where(
                stage.c.organization_id == org,
                stage.c.project_id == project,
                stage.c.is_active.is_(True),
            )
            .order_by(stage.c.sort_order, stage.c.name)
            .limit(50)
        )
        return list(rows)

    async def segments_using_list(
        self, org: uuid.UUID, project: uuid.UUID, list_id: uuid.UUID
    ) -> list[str]:
        listed = str(list_id)
        statement = (
            select(LeadSegment.name)
            .where(
                LeadSegment.organization_id == org,
                LeadSegment.project_id == project,
                or_(  # at the top, in a group or in the leave-out block
                    LeadSegment.rules["list_id"].astext == listed,
                    LeadSegment.rules.contains({"groups": [{"list_id": listed}]}),
                    LeadSegment.rules.contains({"exclude": {"list_id": listed}}),
                    LeadSegment.rules.contains({"in_lists": [listed]}),
                    LeadSegment.rules.contains({"groups": [{"in_lists": [listed]}]}),
                    LeadSegment.rules.contains({"exclude": {"in_lists": [listed]}}),
                ),
            )
            .order_by(LeadSegment.name)
            .limit(5)
        )
        return list(await self.session.scalars(statement))

    # --- segments ------------------------------------------------------------------------------

    async def segments(
        self, org: uuid.UUID, project: uuid.UUID, *, q: str | None, limit: int, offset: int
    ) -> tuple[list[Row[Any]], int]:
        where = [LeadSegment.organization_id == org, LeadSegment.project_id == project]
        if q:
            where.append(LeadSegment.name.ilike(_like(q), escape="\\"))
        statement = (
            select(LeadSegment, USERS.c.name.label("created_by_name"))
            .outerjoin(USERS, USERS.c.id == LeadSegment.created_by)
            .where(*where)
            .order_by(func.lower(LeadSegment.name), LeadSegment.id)
            .limit(limit)
            .offset(offset)
        )
        rows = list((await self.session.execute(statement)).all())
        total = await self.session.scalar(select(func.count(LeadSegment.id)).where(*where))
        return rows, int(total or 0)

    async def segment(
        self, org: uuid.UUID, project: uuid.UUID, segment_id: uuid.UUID, *, lock: bool = False
    ) -> LeadSegment | None:
        statement = select(LeadSegment).where(
            LeadSegment.id == segment_id,
            LeadSegment.organization_id == org,
            LeadSegment.project_id == project,
        )
        if lock:
            statement = statement.with_for_update()
        return cast("LeadSegment | None", await self.session.scalar(statement))


# --- campaigns ---------------------------------------------------------------------------------

# Read-only views of other modules' tables (never their models): spend and bookings.
SPEND = table(
    "spend_entries",
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("campaign_key", String),
    column("amount", Numeric),
    column("voided_at", DateTime),
)
BOOKINGS = table(
    "bookings",
    column("organization_id", Uuid),
    column("lead_id", Uuid),
    column("status", String),
)
# A campaign reaches its whole audience, whoever starts it: audiences ignore who is looking.
EVERYONE = Viewer(user_id=uuid.UUID(int=0), see_all=True)
CONVERTED = "Converted to Opportunity"
LOST = ("Lost", "Junk/Invalid")


def _ids(org: uuid.UUID, project: uuid.UUID, f: LeadFilters) -> Select[Any]:
    statement: Select[Any] = select(Lead.id).where(
        Lead.organization_id == org, Lead.project_id == project
    )
    return apply_lead_filters(statement, f, EVERYONE)


def _union(selects: Sequence[Select[Any]]) -> Any:
    """One query of lead ids; UNION keeps each lead once, however many sources it is in."""
    return selects[0] if len(selects) == 1 else union(*selects)


def _outcomes(extra: Sequence[Any] = ()) -> tuple[Any, ...]:
    booked = exists().where(
        BOOKINGS.c.lead_id == Lead.id,
        BOOKINGS.c.organization_id == Lead.organization_id,
        BOOKINGS.c.status != "cancelled",
    )
    return (
        func.count(Lead.id).label("people"),
        func.count(Lead.id).filter(Lead.status != "Not Contacted").label("contacted"),
        func.count(Lead.id).filter(Lead.qualification_status == "Qualified").label("qualified"),
        func.count(Lead.id).filter(Lead.site_visit_count > 0).label("site_visits"),
        func.count(Lead.id).filter(Lead.status == CONVERTED).label("converted"),
        func.count(Lead.id).filter(booked).label("booked"),
        *extra,
    )


class CampaignRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- the campaign rows ------------------------------------------------------------------

    async def campaigns(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        *,
        q: str | None,
        statuses: Sequence[str],
        kind: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[LeadCampaign], int]:
        where = [LeadCampaign.organization_id == org, LeadCampaign.project_id == project]
        if q:
            where.append(LeadCampaign.name.ilike(_like(q), escape="\\"))
        if statuses:
            where.append(LeadCampaign.status.in_(statuses))
        if kind:
            where.append(LeadCampaign.kind == kind)
        rows = await self.session.scalars(
            select(LeadCampaign)
            .where(*where)
            .order_by(LeadCampaign.created_at.desc(), LeadCampaign.id.desc())
            .limit(limit)
            .offset(offset)
        )
        total = await self.session.scalar(select(func.count(LeadCampaign.id)).where(*where))
        return list(rows), int(total or 0)

    async def campaign(
        self, org: uuid.UUID, project: uuid.UUID, campaign_id: uuid.UUID, *, lock: bool = False
    ) -> LeadCampaign | None:
        statement = select(LeadCampaign).where(
            LeadCampaign.id == campaign_id,
            LeadCampaign.organization_id == org,
            LeadCampaign.project_id == project,
        )
        if lock:
            statement = statement.with_for_update()
        return cast("LeadCampaign | None", await self.session.scalar(statement))

    async def campaign_name_taken(self, org: uuid.UUID, project: uuid.UUID, name: str) -> bool:
        found = await self.session.scalar(
            select(LeadCampaign.id).where(
                LeadCampaign.organization_id == org,
                LeadCampaign.project_id == project,
                func.lower(LeadCampaign.name) == name.lower(),
            )
        )
        return found is not None

    async def user_names(self, ids: Sequence[uuid.UUID | None]) -> dict[uuid.UUID, str]:
        wanted = {i for i in ids if i is not None}
        if not wanted:
            return {}
        rows = await self.session.execute(
            select(USERS.c.id, USERS.c.name).where(USERS.c.id.in_(wanted))
        )
        return {r.id: r.name for r in rows}

    # --- audience definition -------------------------------------------------------------------

    async def audience_rows(self, campaign_ids: Sequence[uuid.UUID]) -> list[LeadCampaignAudience]:
        if not campaign_ids:
            return []
        rows = await self.session.scalars(
            select(LeadCampaignAudience).where(LeadCampaignAudience.campaign_id.in_(campaign_ids))
        )
        return list(rows)

    async def replace_audience(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        campaign_id: uuid.UUID,
        sources: Sequence[tuple[str, uuid.UUID, bool]],
    ) -> None:
        await self.session.execute(
            delete(LeadCampaignAudience).where(LeadCampaignAudience.campaign_id == campaign_id)
        )
        if sources:
            await self.session.execute(
                pg_insert(LeadCampaignAudience).values(
                    [
                        {
                            "organization_id": org,
                            "project_id": project,
                            "campaign_id": campaign_id,
                            "list_id": ident if kind == "list" else None,
                            "segment_id": ident if kind == "segment" else None,
                            "include": include,
                        }
                        for kind, ident, include in sources
                    ]
                )
            )

    async def lists_named(
        self, org: uuid.UUID, project: uuid.UUID, ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        rows = await self.session.execute(
            select(LeadList.id, LeadList.name).where(
                LeadList.organization_id == org,
                LeadList.project_id == project,
                LeadList.id.in_(ids),
            )
        )
        return {r.id: r.name for r in rows}

    async def campaign_names(
        self, org: uuid.UUID, project: uuid.UUID, ids: Sequence[uuid.UUID] | set[uuid.UUID]
    ) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        rows = await self.session.execute(
            select(LeadCampaign.id, LeadCampaign.name).where(
                LeadCampaign.organization_id == org,
                LeadCampaign.project_id == project,
                LeadCampaign.id.in_(list(ids)),
            )
        )
        return {r.id: r.name for r in rows}

    async def segments_of(
        self, org: uuid.UUID, project: uuid.UUID, ids: Sequence[uuid.UUID]
    ) -> list[LeadSegment]:
        if not ids:
            return []
        rows = await self.session.scalars(
            select(LeadSegment).where(
                LeadSegment.organization_id == org,
                LeadSegment.project_id == project,
                LeadSegment.id.in_(ids),
            )
        )
        return list(rows)

    async def campaigns_using(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        *,
        list_id: uuid.UUID | None = None,
        segment_id: uuid.UUID | None = None,
    ) -> list[str]:
        """Campaigns that have not started yet and still need this list or segment."""
        source = (
            LeadCampaignAudience.list_id == list_id
            if list_id is not None
            else LeadCampaignAudience.segment_id == segment_id
        )
        rows = await self.session.scalars(
            select(LeadCampaign.name)
            .join(LeadCampaignAudience, LeadCampaignAudience.campaign_id == LeadCampaign.id)
            .where(
                LeadCampaign.organization_id == org,
                LeadCampaign.project_id == project,
                LeadCampaign.status.in_(("draft", "scheduled")),
                source,
            )
            .order_by(LeadCampaign.name)
            .limit(5)
        )
        return list(rows)

    # --- audience queries ----------------------------------------------------------------------

    def audience(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        include: Sequence[LeadFilters],
        exclude: Sequence[LeadFilters],
        *,
        skip_converted: bool,
        skip_lost: bool,
        skip_booked: bool = False,
    ) -> Select[Any]:
        """The lead ids an engagement campaign reaches now: in any included source, in no
        excluded one, and not skipped (converted, lost, customers). Each lead once."""
        included = _union([_ids(org, project, f) for f in include]).subquery()
        statement: Select[Any] = select(Lead.id).where(
            Lead.organization_id == org,
            Lead.project_id == project,
            Lead.id.in_(select(included.c[0])),
        )
        if exclude:
            excluded = _union([_ids(org, project, f) for f in exclude]).subquery()
            statement = statement.where(Lead.id.not_in(select(excluded.c[0])))
        if skip_converted:
            statement = statement.where(Lead.status != CONVERTED)
        if skip_lost:
            statement = statement.where(Lead.status.not_in(LOST))
        if skip_booked:
            statement = statement.where(
                Lead.rating.is_distinct_from("Booked"),
                ~exists().where(
                    BOOKINGS.c.organization_id == Lead.organization_id,
                    BOOKINGS.c.lead_id == Lead.id,
                    BOOKINGS.c.status != "cancelled",
                ),
            )
        return statement

    def unique_included(
        self, org: uuid.UUID, project: uuid.UUID, include: Sequence[LeadFilters]
    ) -> Any:
        return _union([_ids(org, project, f) for f in include])

    def tracked(self, org: uuid.UUID, project: uuid.UUID, key: str) -> Select[Any]:
        """An acquisition campaign's leads: the ones that arrived with its campaign name."""
        return _ids(org, project, LeadFilters()).where(Lead.campaign_key == key)

    def members(self, campaign_id: uuid.UUID) -> Select[Any]:
        return select(LeadCampaignMember.lead_id).where(
            LeadCampaignMember.campaign_id == campaign_id
        )

    async def count_ids(self, ids: Any) -> int:
        sub = ids.subquery()
        return int(await self.session.scalar(select(func.count()).select_from(sub)) or 0)

    async def count_source(self, org: uuid.UUID, project: uuid.UUID, f: LeadFilters) -> int:
        return await self.count_ids(_ids(org, project, f))

    async def tracked_spend(self, org: uuid.UUID, project: uuid.UUID, key: str) -> Decimal:
        total = await self.session.scalar(
            select(func.coalesce(func.sum(SPEND.c.amount), 0)).where(
                SPEND.c.organization_id == org,
                SPEND.c.project_id == project,
                SPEND.c.campaign_key == key,
                SPEND.c.voided_at.is_(None),
            )
        )
        return Decimal(total or 0)

    # --- starting: fix the members ---------------------------------------------------------------

    async def freeze(
        self, org: uuid.UUID, project: uuid.UUID, campaign_id: uuid.UUID, audience: Select[Any]
    ) -> int:
        """Stores who the campaign reaches, each person once, with where each lead stands now."""
        chosen = select(
            Lead.organization_id,
            Lead.project_id,
            literal(campaign_id, Uuid).label("campaign_id"),
            Lead.id,
            Lead.status,
            (Lead.qualification_status == "Qualified").label("qualified"),
            Lead.site_visit_count,
        ).where(Lead.id.in_(audience))
        result = await self.session.execute(
            pg_insert(LeadCampaignMember)
            .from_select(
                [
                    "organization_id",
                    "project_id",
                    "campaign_id",
                    "lead_id",
                    "status_at_start",
                    "qualified_at_start",
                    "site_visits_at_start",
                ],
                chosen,
            )
            .on_conflict_do_nothing(index_elements=["campaign_id", "lead_id"])
            .returning(LeadCampaignMember.lead_id)
        )
        return len(result.all())

    async def member_counts(self, campaign_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, int]:
        if not campaign_ids:
            return {}
        rows = await self.session.execute(
            select(LeadCampaignMember.campaign_id, func.count())
            .where(LeadCampaignMember.campaign_id.in_(campaign_ids))
            .group_by(LeadCampaignMember.campaign_id)
        )
        return {r[0]: int(r[1]) for r in rows}

    async def move_memberships(self, org: uuid.UUID, source: uuid.UUID, target: uuid.UUID) -> None:
        """A merged lead's campaigns pass to the lead it was merged into, once each."""
        moved = select(
            LeadCampaignMember.organization_id,
            LeadCampaignMember.project_id,
            LeadCampaignMember.campaign_id,
            literal(target, Uuid).label("lead_id"),
            LeadCampaignMember.status_at_start,
            LeadCampaignMember.qualified_at_start,
            LeadCampaignMember.site_visits_at_start,
            LeadCampaignMember.added_at,
        ).where(LeadCampaignMember.organization_id == org, LeadCampaignMember.lead_id == source)
        await self.session.execute(
            pg_insert(LeadCampaignMember)
            .from_select(
                [
                    "organization_id",
                    "project_id",
                    "campaign_id",
                    "lead_id",
                    "status_at_start",
                    "qualified_at_start",
                    "site_visits_at_start",
                    "added_at",
                ],
                moved,
            )
            .on_conflict_do_nothing(index_elements=["campaign_id", "lead_id"])
        )
        await self.session.execute(
            delete(LeadCampaignMember).where(
                LeadCampaignMember.organization_id == org, LeadCampaignMember.lead_id == source
            )
        )

    async def merge_consents(self, org: uuid.UUID, source: uuid.UUID, target: uuid.UUID) -> int:
        """The merged lead's contact consents pass to the lead kept, per channel: an opt-out on
        either side wins; otherwise the kept lead's own answer stays, and a channel only the
        merged lead answered is taken over. Returns the channels changed on the kept lead."""
        c = LEAD_CONSENTS.c
        moved = select(
            c.organization_id,
            c.project_id,
            literal(target, Uuid).label("lead_id"),
            c.channel,
            c.status,
            c.source,
            c.note,
            c.changed_by,
            c.changed_at,
        ).where(c.organization_id == org, c.lead_id == source)
        statement = pg_insert(LEAD_CONSENTS).from_select(
            [
                "organization_id",
                "project_id",
                "lead_id",
                "channel",
                "status",
                "source",
                "note",
                "changed_by",
                "changed_at",
            ],
            moved,
        )
        statement = statement.on_conflict_do_update(
            index_elements=["lead_id", "channel"],
            set_={
                "status": statement.excluded.status,
                "source": statement.excluded.source,
                "note": statement.excluded.note,
                "changed_by": statement.excluded.changed_by,
                "changed_at": func.now(),
            },
            where=and_(
                statement.excluded.status == "opted_out", LEAD_CONSENTS.c.status != "opted_out"
            ),
        )
        result = await self.session.execute(statement.returning(LEAD_CONSENTS.c.channel))
        return len(result.all())

    # --- the calendar (run-campaigns) ------------------------------------------------------------

    @staticmethod
    def _today() -> Any:
        """Today in the campaign's project timezone (a correlated subquery)."""
        return (
            select(sa_cast(func.timezone(PROJECTS.c.timezone, func.now()), Date))
            .where(PROJECTS.c.id == LeadCampaign.project_id)
            .correlate(LeadCampaign)
            .scalar_subquery()
        )

    async def due_to_start(self, limit: int, after: uuid.UUID | None) -> list[LeadCampaign]:
        """Scheduled campaigns whose start date has come in their project's timezone, locked
        (``SKIP LOCKED``), by id from ``after``. Every organization (the job's role sees all)."""
        statement = select(LeadCampaign).where(
            LeadCampaign.status == "scheduled",
            LeadCampaign.start_date <= self._today(),
        )
        if after is not None:
            statement = statement.where(LeadCampaign.id > after)
        rows = await self.session.scalars(
            statement.order_by(LeadCampaign.id).limit(limit).with_for_update(skip_locked=True)
        )
        return list(rows)

    async def due_to_complete(self, limit: int) -> list[LeadCampaign]:
        """Running campaigns whose end date has passed, locked (``SKIP LOCKED``)."""
        rows = await self.session.scalars(
            select(LeadCampaign)
            .where(LeadCampaign.status == "running", LeadCampaign.end_date < self._today())
            .order_by(LeadCampaign.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list(rows)

    async def due_to_repeat(self, limit: int) -> list[LeadCampaign]:
        """Recurring campaigns that have started and have no later occurrence yet, locked."""
        later = aliased(LeadCampaign)
        series = func.coalesce(LeadCampaign.series_id, LeadCampaign.id)
        rows = await self.session.scalars(
            select(LeadCampaign)
            .where(
                LeadCampaign.repeat_every_days.is_not(None),
                LeadCampaign.started_at.is_not(None),
                LeadCampaign.start_date.is_not(None),
                LeadCampaign.status.in_(("running", "completed")),
                or_(
                    LeadCampaign.repeat_until.is_(None),
                    LeadCampaign.start_date + LeadCampaign.repeat_every_days
                    <= LeadCampaign.repeat_until,
                ),
                ~exists().where(
                    later.organization_id == LeadCampaign.organization_id,
                    func.coalesce(later.series_id, later.id) == series,
                    later.start_date > LeadCampaign.start_date,
                ),
            )
            .order_by(LeadCampaign.id)
            .limit(limit)
            .with_for_update(of=LeadCampaign, skip_locked=True)
        )
        return list(rows)

    # --- one lead's lists and campaigns --------------------------------------------------------

    async def lists_of_lead(self, org: uuid.UUID, lead_id: uuid.UUID) -> list[Any]:
        rows = await self.session.execute(
            select(LeadList.id, sa_cast(LeadList.name, String).label("name"))
            .join(LeadListMember, LeadListMember.list_id == LeadList.id)
            .where(LeadList.organization_id == org, LeadListMember.lead_id == lead_id)
            .order_by(LeadList.name)
            .limit(200)
        )
        return list(rows)

    async def campaigns_of_lead(self, org: uuid.UUID, lead_id: uuid.UUID) -> list[Any]:
        rows = await self.session.execute(
            select(
                LeadCampaign.id,
                sa_cast(LeadCampaign.name, String).label("name"),
                LeadCampaign.status,
            )
            .join(LeadCampaignMember, LeadCampaignMember.campaign_id == LeadCampaign.id)
            .where(LeadCampaign.organization_id == org, LeadCampaignMember.lead_id == lead_id)
            .order_by(LeadCampaign.created_at.desc())
            .limit(200)
        )
        return list(rows)

    async def segments_matching(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        lead_id: uuid.UUID,
        segments: Sequence[tuple[uuid.UUID, LeadFilters]],
    ) -> set[uuid.UUID]:
        """Which of the segments the lead matches now: one statement (UNION ALL)."""
        if not segments:
            return set()
        parts = [
            apply_lead_filters(
                select(literal(segment_id, Uuid).label("segment_id")).where(
                    Lead.organization_id == org,
                    Lead.project_id == project,
                    Lead.id == lead_id,
                ),
                LeadFilters(segment=f),
                EVERYONE,
            )
            for segment_id, f in segments
        ]
        statement = parts[0] if len(parts) == 1 else union_all(*parts)
        return {r[0] for r in await self.session.execute(statement)}

    # --- results -------------------------------------------------------------------------------

    async def outcomes(self, org: uuid.UUID, ids: Any) -> Row[Any]:
        """Where a set of leads stands now."""
        statement = select(*_outcomes()).where(Lead.organization_id == org, Lead.id.in_(ids))
        return (await self.session.execute(statement)).one()

    async def member_outcomes(self, campaign_id: uuid.UUID) -> Row[Any]:
        """Where a started campaign's members stand now, and what changed since it started."""
        m = LeadCampaignMember
        statement = (
            select(
                *_outcomes(
                    (
                        func.count(Lead.id)
                        .filter(
                            Lead.qualification_status == "Qualified",
                            m.qualified_at_start.is_(False),
                        )
                        .label("new_qualified"),
                        func.count(Lead.id)
                        .filter(Lead.site_visit_count > m.site_visits_at_start)
                        .label("new_site_visits"),
                        func.count(Lead.id)
                        .filter(Lead.status == CONVERTED, m.status_at_start != CONVERTED)
                        .label("new_converted"),
                    )
                )
            )
            .select_from(m)
            .join(Lead, Lead.id == m.lead_id)
            .where(m.campaign_id == campaign_id)
        )
        return (await self.session.execute(statement)).one()
