"""The leads module's public interface for other modules (sales).

Other modules never reach into leads' models or repository. They call these functions, which keep
the rules in one place: a lead's status changes only through a conditional UPDATE, every change
writes the lead's activity log in the same transaction, and visibility follows the leads rules
(a user with only ``sales:view`` sees the leads they own or created). Nothing here commits.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import Select, and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.leads.models import Lead, LeadActivity
from app.modules.leads.repository import (
    USERS,
    LeadFilters,
    Viewer,
    apply_lead_filters,
    format_number,
)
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
