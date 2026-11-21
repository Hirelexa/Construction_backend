"""The leads module's public interface for other modules (sales).

Other modules never reach into leads' models or repository. They call these functions, which keep
the rules in one place: a lead's status changes only through a conditional UPDATE, every change
writes the lead's activity log in the same transaction, and visibility follows the leads rules
(a user with only ``sales:view`` sees the leads they own or created). Nothing here commits.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.leads.models import Lead, LeadActivity
from app.modules.leads.repository import USERS, format_number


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
            }
        ],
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
