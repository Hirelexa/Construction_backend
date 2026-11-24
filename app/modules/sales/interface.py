"""The sales module's public interface for other modules (read-only).

The reminder job asks which site visits are coming up. Other modules call these functions and
never reach into sales' models or repository. Nothing here commits.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.leads.interface import lead_names
from app.modules.sales.models import SiteVisit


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
