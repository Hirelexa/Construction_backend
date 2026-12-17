"""The leads module's public interface for other modules (sales, voice, outreach, automations).

Other modules never reach into leads' models or repository. They call these functions, which keep
the rules in one place: a lead's status changes only through a conditional UPDATE, every change
writes the lead's activity log in the same transaction, and visibility follows the leads rules
(a user with only ``sales:view`` sees the leads they own or created). Nothing here commits.
"""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from pydantic import ValidationError
from sqlalchemy import Select, and_, delete, exists, false, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import UnprocessableError
from app.modules.leads.assigned import notify_assigned
from app.modules.leads.audiences import segment_filters
from app.modules.leads.campaigns import Calendar, live_audience
from app.modules.leads.campaigns import advance_campaigns as _advance
from app.modules.leads.capture import CaptureCommand, capture_lead
from app.modules.leads.models import (
    Lead,
    LeadActivity,
    LeadList,
    LeadListMember,
    LeadSegment,
    LeadSource,
)
from app.modules.leads.normalise import (
    normalise_phone,
    parse_budget,
    parse_property_types,
    parse_timeline,
)
from app.modules.leads.repository import (
    USERS,
    LeadFilters,
    LeadRepository,
    Viewer,
    apply_lead_filters,
    format_number,
)
from app.modules.leads.schemas import SegmentRules
from app.modules.search.helpers import join_detail, mask_phone, prefix_rank
from app.modules.search.types import SearchHit


@dataclass(frozen=True)
class LeadSummary:
    id: uuid.UUID
    project_id: uuid.UUID
    lead_number: str
    first_name: str
    last_name: str
    email: str | None
    phone: str | None
    status: str
    rating: str | None
    owner_id: uuid.UUID | None
    created_by: uuid.UUID | None
    usable: bool  # not archived, merged or anonymised

    @property
    def name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


async def get_lead(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    lead_id: uuid.UUID,
    *,
    viewer_id: uuid.UUID,
    see_all: bool,
) -> LeadSummary | None:
    """The lead, or None when it does not exist in this project or the viewer may not see it."""
    statement = select(
        Lead.id,
        Lead.project_id,
        Lead.lead_number,
        Lead.first_name,
        Lead.last_name,
        Lead.email,
        Lead.phone_e164,
        Lead.status,
        Lead.rating,
        Lead.owner_id,
        Lead.created_by,
        and_(
            Lead.archived_at.is_(None),
            Lead.merged_into_id.is_(None),
            Lead.anonymized_at.is_(None),
        ).label("usable"),
    ).where(Lead.id == lead_id, Lead.organization_id == org, Lead.project_id == project)
    if not see_all:
        statement = statement.where(or_(Lead.owner_id == viewer_id, Lead.created_by == viewer_id))
    row = (await session.execute(statement)).first()
    if row is None:
        return None
    return LeadSummary(
        id=row.id,
        project_id=row.project_id,
        lead_number=format_number(row.lead_number),
        first_name=row.first_name,
        last_name=row.last_name,
        email=row.email,
        phone=row.phone_e164,
        status=row.status,
        rating=row.rating,
        owner_id=row.owner_id,
        created_by=row.created_by,
        usable=row.usable,
    )


async def lead_owner_name(session: AsyncSession, org: uuid.UUID, user_id: uuid.UUID) -> str | None:
    return await session.scalar(
        select(USERS.c.name).where(USERS.c.id == user_id, USERS.c.organization_id == org)
    )


async def log_activity(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    lead_id: uuid.UUID,
    kind: str,
    detail: str,
    actor_id: uuid.UUID | None,
    actor_label: str,
    follow_up_at: datetime | None = None,
) -> None:
    await session.execute(
        LeadActivity.__table__.insert(),  # type: ignore[attr-defined]
        [
            {
                "id": uuid.uuid4(),
                "organization_id": org,
                "lead_id": lead_id,
                "type": kind,
                "actor_id": actor_id,
                "actor_label": actor_label,
                "detail": detail[:1000],
                "follow_up_at": follow_up_at,
            }
        ],
    )
    lead = await session.scalar(
        select(Lead).where(Lead.id == lead_id, Lead.organization_id == org).with_for_update()
    )
    if lead is not None:
        lead.activity_at = datetime.now(UTC)
        if follow_up_at is not None and (
            lead.next_follow_up_at is None or follow_up_at < lead.next_follow_up_at
        ):
            lead.next_follow_up_at = follow_up_at


async def log_activities(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    details: Mapping[uuid.UUID, str],
    actor_id: uuid.UUID | None,
    actor_label: str,
    kind: str = "note",
) -> None:
    """One activity entry per lead (``details``: lead id to text) in one statement, and each
    lead's last activity moved to now."""
    if not details:
        return
    await session.execute(
        LeadActivity.__table__.insert(),  # type: ignore[attr-defined]
        [
            {
                "id": uuid.uuid4(),
                "organization_id": org,
                "lead_id": lead_id,
                "type": kind,
                "actor_id": actor_id,
                "actor_label": actor_label,
                "detail": detail[:1000],
                "follow_up_at": None,
            }
            for lead_id, detail in details.items()
        ],
    )
    await session.execute(
        update(Lead)
        .where(Lead.organization_id == org, Lead.id.in_(list(details)))
        .values(activity_at=func.now())
    )


async def list_members_query(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, list_id: uuid.UUID
) -> Select[Any] | None:
    """The lead ids in a list of the project; None when the list is not in the project."""
    found = await session.scalar(
        select(LeadList.id).where(
            LeadList.id == list_id, LeadList.organization_id == org, LeadList.project_id == project
        )
    )
    if found is None:
        return None
    return select(LeadListMember.lead_id).where(LeadListMember.list_id == list_id)


async def campaign_audience_query(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, campaign_id: uuid.UUID
) -> Select[Any] | None:
    """The lead ids an engagement campaign that has not started would fix as its members now;
    None when it has started or has no list or segment yet."""
    return cast("Select[Any] | None", await live_audience(session, org, project, campaign_id))


async def advance_campaigns(session: AsyncSession) -> Calendar:
    """The campaigns' calendar for the ``run-campaigns`` job (the one function here that
    commits, batch by batch): start what is due, complete what ended, schedule the next
    occurrence of recurring campaigns."""
    return await _advance(session)


async def record_ai_call_result(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    lead_id: uuid.UUID,
    actor_label: str,
    detail: str,
    rating: str | None,
    callback_at: datetime | None,
) -> None:
    """Persist an AI call result through the leads module's append-only activity interface."""
    lead = await session.scalar(
        select(Lead)
        .where(
            Lead.id == lead_id,
            Lead.organization_id == org,
            Lead.project_id == project,
            Lead.archived_at.is_(None),
            Lead.merged_into_id.is_(None),
            Lead.anonymized_at.is_(None),
        )
        .with_for_update()
    )
    if lead is None:
        return
    if rating in {"Cold", "Warm", "Hot"} and lead.rating != rating:
        lead.rating = rating
        lead.version += 1
    await log_activity(
        session,
        org=org,
        lead_id=lead_id,
        kind="call",
        detail=detail,
        actor_id=None,
        actor_label=actor_label,
    )
    if callback_at is not None:
        await log_activity(
            session,
            org=org,
            lead_id=lead_id,
            kind="follow_up",
            detail="AI-requested sales callback.",
            actor_id=None,
            actor_label=actor_label,
            follow_up_at=callback_at,
        )


async def convert_lead(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    lead_id: uuid.UUID,
    actor_id: uuid.UUID,
    actor_label: str,
) -> bool:
    """Set the lead to ``Converted to Opportunity`` and log it. False when it was already
    converted (or is archived, merged or anonymised), so a second conversion changes nothing."""
    changed = await session.scalar(
        update(Lead)
        .where(
            Lead.id == lead_id,
            Lead.organization_id == org,
            Lead.project_id == project,
            Lead.status != "Converted to Opportunity",
            Lead.archived_at.is_(None),
            Lead.merged_into_id.is_(None),
            Lead.anonymized_at.is_(None),
        )
        .values(
            status="Converted to Opportunity",
            lost_reason=None,
            version=Lead.version + 1,
            activity_at=func.now(),
        )
        .returning(Lead.id)
    )
    if changed is None:
        return False
    await log_activity(
        session,
        org=org,
        lead_id=lead_id,
        kind="status_change",
        detail="Status: converted to an opportunity",
        actor_id=actor_id,
        actor_label=actor_label,
    )
    return True


async def set_rating(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    lead_id: uuid.UUID,
    rating: str | None,
    actor_id: uuid.UUID,
    actor_label: str,
    note: str,
) -> None:
    """Set the lead's rating (``Booked`` when a booking is made, back to what it was on cancel)."""
    await session.execute(
        update(Lead)
        .where(Lead.id == lead_id, Lead.organization_id == org)
        .values(rating=rating, version=Lead.version + 1, activity_at=func.now())
    )
    await log_activity(
        session,
        org=org,
        lead_id=lead_id,
        kind="note",
        detail=note,
        actor_id=actor_id,
        actor_label=actor_label,
    )


@dataclass(frozen=True)
class DueFollowUp:
    organization_id: uuid.UUID
    project_id: uuid.UUID
    lead_id: uuid.UUID
    owner_id: uuid.UUID
    lead_name: str
    due_at: datetime


async def follow_ups_due(
    session: AsyncSession, *, within_days: int = 7, limit: int = 500, offset: int = 0
) -> list[DueFollowUp]:
    """Leads with an owner whose follow-up time has arrived (in the last ``within_days`` days), for
    the reminder job. Runs outside any organization (the job's role sees every one). Closed leads
    (lost, junk or converted), archived, merged and anonymised ones are left out."""
    now = func.now()
    statement = (
        select(
            Lead.organization_id,
            Lead.project_id,
            Lead.id,
            Lead.owner_id,
            Lead.first_name,
            Lead.last_name,
            Lead.lead_number,
            Lead.next_follow_up_at,
        )
        .where(
            Lead.owner_id.is_not(None),
            Lead.next_follow_up_at <= now,
            Lead.next_follow_up_at > now - timedelta(days=within_days),
            Lead.archived_at.is_(None),
            Lead.merged_into_id.is_(None),
            Lead.anonymized_at.is_(None),
            Lead.status.not_in(("Lost", "Junk/Invalid", "Converted to Opportunity")),
        )
        .order_by(Lead.next_follow_up_at, Lead.id)
        .limit(limit)
        .offset(offset)
    )
    return [
        DueFollowUp(
            organization_id=r.organization_id,
            project_id=r.project_id,
            lead_id=r.id,
            owner_id=r.owner_id,
            lead_name=f"{r.first_name} {r.last_name}".strip() or format_number(r.lead_number),
            due_at=r.next_follow_up_at,
        )
        for r in (await session.execute(statement)).all()
    ]


async def lead_names(session: AsyncSession, lead_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
    """Display names (or the lead number when there is no name) for a handful of leads."""
    statement = select(Lead.id, Lead.first_name, Lead.last_name, Lead.lead_number).where(
        Lead.id.in_(lead_ids)
    )
    return {
        r.id: f"{r.first_name} {r.last_name}".strip() or format_number(r.lead_number)
        for r in (await session.execute(statement)).all()
    }


async def search_leads(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID | None,
    viewer_id: uuid.UUID,
    see_all: bool,
    text: str,
    limit: int,
) -> list[SearchHit]:
    """The leads matching ``text`` that the viewer may list: the lead list's own filter (name,
    email, phone digits; archived and merged leads hidden; own leads only without ``see_all``).
    Prefix matches on the name come first, then the newest. Read-only; the phone is masked."""
    statement = cast(
        Select[Any],
        select(
            Lead.id, Lead.project_id, Lead.first_name, Lead.last_name, Lead.phone_e164, Lead.status
        ).where(Lead.organization_id == organization_id),
    )
    if project_id is not None:
        statement = statement.where(Lead.project_id == project_id)
    statement = apply_lead_filters(
        statement, LeadFilters(q=text), Viewer(user_id=viewer_id, see_all=see_all)
    )
    full_name = Lead.first_name + " " + Lead.last_name
    statement = statement.order_by(
        prefix_rank(full_name, text), Lead.created_at.desc(), Lead.id.desc()
    ).limit(limit)
    rows = (await session.execute(statement)).all()
    return [
        SearchHit(
            id=row.id,
            title=f"{row.first_name} {row.last_name}".strip(),
            detail=join_detail(mask_phone(row.phone_e164), row.status),
            project_id=row.project_id,
        )
        for row in rows
    ]


# --- automations (docs/AUTOMATIONS.md) -----------------------------------------------------------
#
# An automation reads which leads match its trigger and conditions, and changes leads, only through
# these functions. They act on a batch of leads at once (set-based), skip a lead with the reason
# when the change does not apply, write the activity log with the automation's label as the actor
# (no person), and never commit.

EVERYONE = Viewer(user_id=uuid.UUID(int=0), see_all=True)


async def count_leads(
    session: AsyncSession, *, org: uuid.UUID, project: uuid.UUID, rating: str | None = None
) -> int:
    """How many leads the Leads page lists for the project (with that rating), whoever owns them.
    It is the page's own filter, so a total shown elsewhere cannot drift from the list."""
    statement = select(func.count(Lead.id)).where(
        Lead.organization_id == org, Lead.project_id == project
    )
    filters = LeadFilters(rating=(rating,) if rating else ())
    return int(await session.scalar(apply_lead_filters(statement, filters, EVERYONE)) or 0)


CONVERTED = "Converted to Opportunity"
# What ``convert_lead`` writes; every other status change reads "Status: <old> to <new>".
CONVERTED_DETAIL = "Status: converted to an opportunity"
SETTABLE_STATUSES = frozenset(
    {"Not Contacted", "Active", "Interested", "Requested Callback", "Junk/Invalid", "Lost"}
)
# A person answering a lead (as in analytics): one of these activities, written by a signed-in user.
# The note written when a lead is created ("Created (manual)", see capture.py) is not an answer.
RESPONSE_TYPES = ("call", "note", "email", "follow_up", "status_change")
CREATION_NOTE = "Created (%"
MAX_LABELS = 20


def _usable() -> list[Any]:
    return [Lead.archived_at.is_(None), Lead.merged_into_id.is_(None), Lead.anonymized_at.is_(None)]


def _first_error(exc: ValidationError) -> str:
    message = str(exc.errors()[0].get("msg", "These conditions are not valid."))
    return message.removeprefix("Value error, ")


async def check_segment_rules(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, rules: Mapping[str, Any]
) -> dict[str, Any]:
    """Segment rules (``docs/LISTS_AND_SEGMENTS.md``) checked as a segment's are, with every list
    they use in this project. Returns them compact, as a segment stores them. 422 when invalid."""
    try:
        parsed = SegmentRules.model_validate(rules)
    except ValidationError as exc:
        raise UnprocessableError(_first_error(exc)) from None
    for list_id in parsed.list_ids():
        if await list_name(session, org, project, list_id) is None:
            raise UnprocessableError("The list in these conditions does not exist in this project.")
    return parsed.stored()


async def matching_lead_ids(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    rules: Mapping[str, Any] | None,
) -> Select[Any]:
    """A query of the ids of the project's current leads (not archived, merged or anonymised) that
    match segment ``rules`` as of now (every current lead when there are none). The leads module's
    own rule logic, so conditions mean exactly what they mean on a segment."""
    statement = select(Lead.id).where(
        Lead.organization_id == org, Lead.project_id == project, Lead.anonymized_at.is_(None)
    )
    filters = LeadFilters()
    if rules:
        parsed = SegmentRules.model_validate(rules)
        filters = LeadFilters(segment=await segment_filters(session, org, project, parsed))
    return apply_lead_filters(statement, filters, EVERYONE)


async def leads_matching(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    rules: Mapping[str, Any] | None,
    candidate_ids: Sequence[uuid.UUID],
) -> set[uuid.UUID]:
    """Which of ``candidate_ids`` are current leads of the project matching ``rules`` now."""
    if not candidate_ids:
        return set()
    statement = await matching_lead_ids(session, org, project, rules)
    return set(await session.scalars(statement.where(Lead.id.in_(set(candidate_ids)))))


async def segment_rules(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, segment_id: uuid.UUID
) -> dict[str, Any] | None:
    """A segment's stored rules; None when it is not a segment of this project."""
    rules = await session.scalar(
        select(LeadSegment.rules).where(
            LeadSegment.id == segment_id,
            LeadSegment.organization_id == org,
            LeadSegment.project_id == project,
        )
    )
    return dict(rules) if rules is not None else None


async def list_name(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, list_id: uuid.UUID
) -> str | None:
    """A list's name; None when it is not a list of this project."""
    name = await session.scalar(
        select(LeadList.name).where(
            LeadList.id == list_id, LeadList.organization_id == org, LeadList.project_id == project
        )
    )
    return str(name) if name is not None else None


async def active_user_names(
    session: AsyncSession, org: uuid.UUID, user_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, str]:
    """The names of the users among ``user_ids`` who are active members of the organization."""
    if not user_ids:
        return {}
    rows = await session.execute(
        select(USERS.c.id, USERS.c.name).where(
            USERS.c.organization_id == org,
            USERS.c.id.in_(set(user_ids)),
            USERS.c.status == "active",
        )
    )
    return {r.id: r.name for r in rows}


def status_changes_query(
    org: uuid.UUID, project: uuid.UUID, statuses: Sequence[str], since: datetime
) -> Select[Any]:
    """Status changes made by a person from ``since`` on to one of ``statuses``, on current leads of
    the project: ``(event_id, lead_id, at)``, one row per change (its activity entry). Changes an
    automation made are left out, so two automations can never pass a lead back and forth."""
    to_status: list[Any] = []
    for status in statuses:
        if status == CONVERTED:
            to_status.append(LeadActivity.detail == CONVERTED_DETAIL)
        else:
            to_status.append(
                and_(
                    LeadActivity.detail.like(f"Status: % to {status}"),
                    LeadActivity.detail != f"Status: {status} to {status}",
                )
            )
    return cast(
        Select[Any],
        select(
            LeadActivity.id.label("event_id"),
            LeadActivity.lead_id.label("lead_id"),
            LeadActivity.created_at.label("at"),
        )
        .join(
            Lead,
            and_(
                Lead.id == LeadActivity.lead_id,
                Lead.organization_id == LeadActivity.organization_id,
            ),
        )
        .where(
            LeadActivity.organization_id == org,
            Lead.project_id == project,
            LeadActivity.type == "status_change",
            LeadActivity.actor_id.is_not(None),
            LeadActivity.created_at >= since,
            or_(false(), *to_status),
            *_usable(),
        ),
    )


def uncontacted_query(org: uuid.UUID, project: uuid.UUID, created_before: datetime) -> Select[Any]:
    """Current leads of the project created at or before ``created_before`` that are still Not
    Contacted and that no person has answered yet (no call, note, email, follow-up or status
    change by a signed-in user, the creation note aside): ``(lead_id, at)``."""
    answered = exists().where(
        LeadActivity.lead_id == Lead.id,
        LeadActivity.organization_id == Lead.organization_id,
        LeadActivity.actor_id.is_not(None),
        LeadActivity.type.in_(RESPONSE_TYPES),
        ~and_(LeadActivity.type == "note", LeadActivity.detail.like(CREATION_NOTE)),
    )
    return cast(
        Select[Any],
        select(Lead.id.label("lead_id"), Lead.created_at.label("at")).where(
            Lead.organization_id == org,
            Lead.project_id == project,
            Lead.status == "Not Contacted",
            Lead.created_at <= created_before,
            ~answered,
            *_usable(),
        ),
    )


def logged_calls_query(org: uuid.UUID, project: uuid.UUID) -> Select[Any]:
    """Calls a person logged on each lead of the project (``POST /leads/{id}/activities`` with
    type call): ``(lead_id, calls)``. AI call results are logged without a person and are not
    counted here (those calls are in ``voice_calls``)."""
    return cast(
        Select[Any],
        select(LeadActivity.lead_id.label("lead_id"), func.count().label("calls"))
        .join(
            Lead,
            and_(
                Lead.id == LeadActivity.lead_id,
                Lead.organization_id == LeadActivity.organization_id,
            ),
        )
        .where(
            LeadActivity.organization_id == org,
            Lead.project_id == project,
            LeadActivity.type == "call",
            LeadActivity.actor_id.is_not(None),
        )
        .group_by(LeadActivity.lead_id),
    )


def _unavailable(lead: Lead | None) -> str | None:
    if lead is None:
        return "The lead is not in this project."
    if lead.merged_into_id is not None:
        return "The lead was merged into another."
    if lead.anonymized_at is not None:
        return "The lead is anonymised."
    if lead.archived_at is not None:
        return "The lead is archived."
    return None


async def _lock_leads(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, lead_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, Lead]:
    """The leads, locked in id order (as the leads actions lock them, so no deadlock)."""
    if not lead_ids:
        return {}
    rows = await session.scalars(
        select(Lead)
        .where(
            Lead.organization_id == org,
            Lead.project_id == project,
            Lead.id.in_(set(lead_ids)),
        )
        .order_by(Lead.id)
        .with_for_update()
    )
    return {lead.id: lead for lead in rows}


def _entry(
    org: uuid.UUID,
    lead_id: uuid.UUID,
    kind: str,
    detail: str,
    actor_label: str,
    follow_up_at: datetime | None = None,
) -> dict[str, Any]:
    return {
        "id": uuid.uuid4(),
        "organization_id": org,
        "lead_id": lead_id,
        "type": kind,
        "actor_id": None,
        "actor_label": actor_label[:150],
        "detail": detail[:1000],
        "follow_up_at": follow_up_at,
    }


async def _write(session: AsyncSession, entries: list[dict[str, Any]]) -> None:
    await session.flush()
    if entries:
        await session.execute(LeadActivity.__table__.insert(), entries)  # type: ignore[attr-defined]


async def assign_leads(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    owners: Mapping[uuid.UUID, uuid.UUID],
    actor_label: str,
) -> dict[uuid.UUID, str | None]:
    """Give each lead its owner (lead id -> user id). Per lead: None when it changed, otherwise why
    not. As the leads actions do: only active users, the lead's version goes up, an assignment
    entry is logged and the new owner is notified."""
    leads = await _lock_leads(session, org, project, list(owners))
    active = await active_user_names(session, org, list(set(owners.values())))
    now = datetime.now(UTC)
    result: dict[uuid.UUID, str | None] = {}
    entries: list[dict[str, Any]] = []
    changed: list[tuple[Lead, uuid.UUID]] = []
    for lead_id, owner in owners.items():
        lead = leads.get(lead_id)
        reason = _unavailable(lead)
        if lead is None or reason is not None:
            result[lead_id] = reason
        elif owner not in active:
            result[lead_id] = "The owner is not an active user."
        elif lead.owner_id == owner:
            result[lead_id] = "Already has this owner."
        else:
            lead.owner_id, lead.assigned_at = owner, now
            lead.version += 1
            lead.activity_at = now
            detail = f"Assigned to {active[owner]}"
            entries.append(_entry(org, lead.id, "assignment", detail, actor_label))
            changed.append((lead, owner))
            result[lead_id] = None
    await _write(session, entries)
    for lead, owner in changed:
        await notify_assigned(
            session,
            organization_id=org,
            project_id=project,
            owner_id=owner,
            lead_name=f"{lead.first_name} {lead.last_name}".strip()
            or format_number(lead.lead_number),
            actor_id=None,
        )
    return result


async def set_leads_status(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    lead_ids: Sequence[uuid.UUID],
    status: str,
    lost_reason: str | None,
    actor_label: str,
) -> dict[uuid.UUID, str | None]:
    """Set the leads' status as the leads actions do: never to or from Converted to Opportunity,
    Lost needs a reason, and the change is logged as ``Status: <old> to <new>``."""
    if status not in SETTABLE_STATUSES:
        raise ValueError(f"{status} cannot be set here.")
    if (status == "Lost") != bool(lost_reason):
        raise ValueError("Lost needs a reason, and only Lost has one.")
    leads = await _lock_leads(session, org, project, lead_ids)
    now = datetime.now(UTC)
    result: dict[uuid.UUID, str | None] = {}
    entries: list[dict[str, Any]] = []
    for lead_id in lead_ids:
        lead = leads.get(lead_id)
        reason = _unavailable(lead)
        if lead is None or reason is not None:
            result[lead_id] = reason
        elif lead.status == CONVERTED:
            result[lead_id] = "Already converted to an opportunity."
        elif lead.status == status and lead.lost_reason == lost_reason:
            result[lead_id] = f"Already {status}."
        else:
            detail = f"Status: {lead.status} to {status}"
            entries.append(_entry(org, lead.id, "status_change", detail, actor_label))
            lead.status, lead.lost_reason = status, lost_reason
            lead.version += 1
            lead.activity_at = now
            result[lead_id] = None
    await _write(session, entries)
    return result


async def set_leads_rating(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    lead_ids: Sequence[uuid.UUID],
    rating: str,
    actor_label: str,
) -> dict[uuid.UUID, str | None]:
    """Set the leads' rating and log it as a note."""
    leads = await _lock_leads(session, org, project, lead_ids)
    now = datetime.now(UTC)
    result: dict[uuid.UUID, str | None] = {}
    entries: list[dict[str, Any]] = []
    for lead_id in lead_ids:
        lead = leads.get(lead_id)
        reason = _unavailable(lead)
        if lead is None or reason is not None:
            result[lead_id] = reason
        elif lead.rating == rating:
            result[lead_id] = f"Already {rating}."
        else:
            detail = f"Rating: {lead.rating or 'none'} to {rating}"
            entries.append(_entry(org, lead.id, "note", detail, actor_label))
            lead.rating = rating
            lead.version += 1
            lead.activity_at = now
            result[lead_id] = None
    await _write(session, entries)
    return result


async def add_leads_label(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    lead_ids: Sequence[uuid.UUID],
    label: str,
    actor_label: str,
) -> dict[uuid.UUID, str | None]:
    """Add a label to the leads (a lead keeps at most 20; one it already has, in any case, is not
    added again) and log it as a note."""
    label = label.strip()
    if not 1 <= len(label) <= 40:
        raise ValueError("A label has 1 to 40 characters.")
    leads = await _lock_leads(session, org, project, lead_ids)
    now = datetime.now(UTC)
    result: dict[uuid.UUID, str | None] = {}
    entries: list[dict[str, Any]] = []
    for lead_id in lead_ids:
        lead = leads.get(lead_id)
        reason = _unavailable(lead)
        if lead is None or reason is not None:
            result[lead_id] = reason
        elif any(existing.casefold() == label.casefold() for existing in lead.labels):
            result[lead_id] = "Already has this label."
        elif len(lead.labels) >= MAX_LABELS:
            result[lead_id] = f"The lead already has {MAX_LABELS} labels."
        else:
            lead.labels = [*lead.labels, label]
            lead.version += 1
            lead.activity_at = now
            entries.append(_entry(org, lead.id, "note", f"Label added: {label}", actor_label))
            result[lead_id] = None
    await _write(session, entries)
    return result


async def add_leads_to_list(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    list_id: uuid.UUID,
    lead_ids: Sequence[uuid.UUID],
    actor_label: str,
) -> dict[uuid.UUID, str | None]:
    """Add the leads to a list of the project. A lead already in it stays once (the primary key
    decides). ``ValueError`` when the list does not exist (any more)."""
    name = await list_name(session, org, project, list_id)
    if name is None:
        raise ValueError("The list no longer exists.")
    usable = set(
        await session.scalars(
            select(Lead.id).where(
                Lead.organization_id == org,
                Lead.project_id == project,
                Lead.id.in_(set(lead_ids)),
                *_usable(),
            )
        )
    )
    wanted = [i for i in lead_ids if i in usable]
    added: set[uuid.UUID] = set()
    if wanted:
        added = set(
            await session.scalars(
                pg_insert(LeadListMember)
                .values(
                    [
                        {
                            "organization_id": org,
                            "project_id": project,
                            "list_id": list_id,
                            "lead_id": lead_id,
                            "added_by": None,
                        }
                        for lead_id in wanted
                    ]
                )
                .on_conflict_do_nothing(index_elements=["list_id", "lead_id"])
                .returning(LeadListMember.lead_id)
            )
        )
    if added:
        await session.execute(
            update(LeadList).where(LeadList.id == list_id).values(updated_at=func.now())
        )
        await session.execute(update(Lead).where(Lead.id.in_(added)).values(activity_at=func.now()))
        await _write(
            session,
            [_entry(org, i, "note", f"Added to the list {name}", actor_label) for i in added],
        )
    return {
        i: None
        if i in added
        else ("Already in the list." if i in usable else "The lead is not available.")
        for i in lead_ids
    }


async def add_leads_follow_up(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    lead_ids: Sequence[uuid.UUID],
    title: str,
    due_at: datetime,
    actor_label: str,
) -> dict[uuid.UUID, str | None]:
    """Add a follow-up to each lead, as ``POST /leads/{id}/activities`` does: the lead's next
    follow-up becomes the earliest one still open."""
    leads = await _lock_leads(session, org, project, lead_ids)
    now = datetime.now(UTC)
    result: dict[uuid.UUID, str | None] = {}
    entries: list[dict[str, Any]] = []
    for lead_id in lead_ids:
        lead = leads.get(lead_id)
        reason = _unavailable(lead)
        if lead is None or reason is not None:
            result[lead_id] = reason
            continue
        entries.append(_entry(org, lead.id, "follow_up", title, actor_label, follow_up_at=due_at))
        if lead.next_follow_up_at is None or due_at < lead.next_follow_up_at:
            lead.next_follow_up_at = due_at
        lead.activity_at = now
        result[lead_id] = None
    await _write(session, entries)
    return result


async def remove_leads_label(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    lead_ids: Sequence[uuid.UUID],
    label: str,
    actor_label: str,
) -> dict[uuid.UUID, str | None]:
    """Take a label off the leads (any case) and log it as a note."""
    label = label.strip()
    leads = await _lock_leads(session, org, project, lead_ids)
    now = datetime.now(UTC)
    result: dict[uuid.UUID, str | None] = {}
    entries: list[dict[str, Any]] = []
    for lead_id in lead_ids:
        lead = leads.get(lead_id)
        reason = _unavailable(lead)
        if lead is None or reason is not None:
            result[lead_id] = reason
            continue
        kept = [x for x in lead.labels if x.casefold() != label.casefold()]
        if len(kept) == len(lead.labels):
            result[lead_id] = "Does not have this label."
            continue
        lead.labels = kept
        lead.version += 1
        lead.activity_at = now
        entries.append(_entry(org, lead.id, "note", f"Label removed: {label}", actor_label))
        result[lead_id] = None
    await _write(session, entries)
    return result


async def set_leads_qualification(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    lead_ids: Sequence[uuid.UUID],
    qualification: str,
    actor_label: str,
) -> dict[uuid.UUID, str | None]:
    """Set the leads' qualification (Qualified, Unqualified, Qualification Pending) and log it."""
    leads = await _lock_leads(session, org, project, lead_ids)
    now = datetime.now(UTC)
    result: dict[uuid.UUID, str | None] = {}
    entries: list[dict[str, Any]] = []
    for lead_id in lead_ids:
        lead = leads.get(lead_id)
        reason = _unavailable(lead)
        if lead is None or reason is not None:
            result[lead_id] = reason
        elif lead.qualification_status == qualification:
            result[lead_id] = f"Already {qualification}."
        else:
            detail = f"Qualification: {lead.qualification_status or 'none'} to {qualification}"
            entries.append(_entry(org, lead.id, "note", detail, actor_label))
            lead.qualification_status = qualification
            lead.version += 1
            lead.activity_at = now
            result[lead_id] = None
    await _write(session, entries)
    return result


async def remove_leads_from_list(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    list_id: uuid.UUID,
    lead_ids: Sequence[uuid.UUID],
    actor_label: str,
) -> dict[uuid.UUID, str | None]:
    """Take the leads out of a list of the project. ``ValueError`` when the list is gone."""
    name = await list_name(session, org, project, list_id)
    if name is None:
        raise ValueError("The list no longer exists.")
    removed: set[uuid.UUID] = set()
    if lead_ids:
        removed = set(
            await session.scalars(
                delete(LeadListMember)
                .where(
                    LeadListMember.list_id == list_id,
                    LeadListMember.lead_id.in_(set(lead_ids)),
                )
                .returning(LeadListMember.lead_id)
            )
        )
    if removed:
        await session.execute(
            update(LeadList).where(LeadList.id == list_id).values(updated_at=func.now())
        )
        await session.execute(
            update(Lead).where(Lead.id.in_(removed)).values(activity_at=func.now())
        )
        await _write(
            session,
            [_entry(org, i, "note", f"Removed from the list {name}", actor_label) for i in removed],
        )
    return {i: None if i in removed else "Not in the list." for i in lead_ids}


BHK_WORDS = {
    "1": "1 BHK",
    "2": "2 BHK",
    "3": "3 BHK",
    "4": "4 BHK",
    "5": "5+ BHK",
}


@dataclass(frozen=True)
class CallAnswers:
    """What an AI call learned (``voice_calls.qualification``), as text from the call."""

    budget: str | None
    bhk_preference: str | None
    purchase_timeline: str | None


async def apply_call_answers(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    answers: Mapping[uuid.UUID, CallAnswers],
    overwrite: bool,
    actor_label: str,
) -> dict[uuid.UUID, str | None]:
    """Fill the leads' budget, property types and purchase timeline from an AI call's answers.
    Without ``overwrite`` only empty fields are filled, so the sales team's own entries stay.
    Text that cannot be read ("not sure") is left alone. One note per lead lists what changed."""
    leads = await _lock_leads(session, org, project, list(answers))
    now = datetime.now(UTC)
    result: dict[uuid.UUID, str | None] = {}
    entries: list[dict[str, Any]] = []
    for lead_id, said in answers.items():
        lead = leads.get(lead_id)
        reason = _unavailable(lead)
        if lead is None or reason is not None:
            result[lead_id] = reason
            continue
        changed: list[str] = []
        budget = _safe(parse_budget, said.budget)
        if budget is not None and (overwrite or lead.budget is None) and lead.budget != budget:
            lead.budget = budget
            changed.append(f"budget ₹{budget:,.0f}")
        types = _bhk_types(said.bhk_preference)
        if types and (overwrite or not lead.property_types) and lead.property_types != types:
            lead.property_types = types
            changed.append("looking for " + ", ".join(types))
        timeline = _safe(parse_timeline, said.purchase_timeline)
        if (
            timeline
            and (overwrite or lead.purchase_timeline is None)
            and lead.purchase_timeline != timeline
        ):
            lead.purchase_timeline = timeline
            changed.append(f"timeline {timeline.replace('_', ' ')}")
        if not changed:
            result[lead_id] = "Nothing new to fill in."
            continue
        lead.version += 1
        lead.activity_at = now
        detail = "From the AI call: " + "; ".join(changed)
        entries.append(_entry(org, lead.id, "note", detail, actor_label))
        result[lead_id] = None
    await _write(session, entries)
    return result


def _safe(parse: Any, text: str | None) -> Any:
    """The parsed value, or None when the call's words cannot be read as one."""
    if not text:
        return None
    try:
        return parse(text)
    except ValueError:
        return None


def _bhk_types(text: str | None) -> list[str]:
    if not text:
        return []
    found = _safe(parse_property_types, text)
    if found:
        return list(found)
    digits = [ch for ch in text if ch.isdigit()]
    return [BHK_WORDS[d] for d in dict.fromkeys(digits) if d in BHK_WORDS]


# --- leads brought by a channel partner ----------------------------------------------------------

PARTNER_SOURCE = "Channel partners"


@dataclass(frozen=True)
class PartnerLeadResult:
    outcome: str  # "created", or "duplicate" when the phone is already a lead in that project
    lead_number: str | None


async def register_partner_lead(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    partner_id: uuid.UUID,
    partner_label: str,
    actor_id: uuid.UUID,
    first_name: str,
    last_name: str,
    phone: str,
    email: str | None,
    note: str | None,
    default_region: str,
) -> PartnerLeadResult:
    """A channel partner registers a customer. The same path as every other lead (``capture_lead``).

    The caller has already proved the partner may work on the project. The lead is credited to
    the partner, comes in under the "Channel partners" source (made on first use) and follows the
    project's assignment rule. A phone that is already a lead in the project is reported as a
    duplicate and changes nothing: the existing lead, its owner and its history stay untouched.
    Does not commit.
    """
    e164, _ = normalise_phone(phone, default_region)
    if not e164:
        raise UnprocessableError("That phone number is not valid.")
    taken = await session.scalar(
        select(Lead.id).where(
            Lead.project_id == project_id,
            Lead.phone_e164 == e164,
            Lead.merged_into_id.is_(None),
            Lead.anonymized_at.is_(None),
        )
    )
    if taken is not None:
        return PartnerLeadResult("duplicate", None)

    await session.execute(
        pg_insert(LeadSource)
        .values(organization_id=organization_id, name=PARTNER_SOURCE, kind="offline")
        .on_conflict_do_nothing(index_elements=["organization_id", "name"])
    )
    source_id = await session.scalar(
        select(LeadSource.id).where(
            LeadSource.organization_id == organization_id, LeadSource.name == PARTNER_SOURCE
        )
    )
    if source_id is None:  # pragma: no cover - the insert above made it
        raise UnprocessableError("The channel partner lead source is not available.")
    repo = LeadRepository(session)
    result = await capture_lead(
        repo,
        CaptureCommand(
            organization_id=organization_id,
            project_id=project_id,
            via="manual",
            source_id=source_id,
            first_name=first_name,
            last_name=last_name,
            email=email,
            phone=phone,
            created_by=actor_id,
            actor_id=actor_id,
            actor_label=partner_label,
            default_region=default_region,
            extras={"description": note} if note else {},
        ),
    )
    if result.outcome != "created":  # lost a race to another arrival of the same phone
        return PartnerLeadResult("duplicate", None)
    await repo.set_partner(organization_id, result.lead_id, partner_id)
    return PartnerLeadResult("created", result.lead_number)
