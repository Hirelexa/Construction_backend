"""Default channels for a new local organization, so the Marketing page has something to show.

Used only by ``seed-dev``. A real organization manages its own sources in the leads feature.
"""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.leads.models import LeadSource

DEFAULT_SOURCES: tuple[tuple[str, str], ...] = (
    ("Google Ads", "digital"),
    ("Instagram", "digital"),
    ("Facebook", "digital"),
    ("AI calling", "built_in"),
    ("WhatsApp", "built_in"),
    ("Website chatbot", "built_in"),
    ("Walk-in & referral", "offline"),
    ("Hoardings", "offline"),
    ("Newspaper", "offline"),
    ("Events & exhibitions", "offline"),
    ("YouTube ads", "digital"),
    ("LinkedIn", "digital"),
)


async def ensure_default_sources(session: AsyncSession, organization_id: uuid.UUID) -> int:
    """Add the default channels if the organization has none yet. Returns how many were added."""
    existing = await session.scalar(
        select(func.count())
        .select_from(LeadSource)
        .where(LeadSource.organization_id == organization_id)
    )
    if existing:
        return 0
    session.add_all(
        LeadSource(organization_id=organization_id, name=name, kind=kind, sort_order=i)
        for i, (name, kind) in enumerate(DEFAULT_SOURCES)
    )
    await session.commit()
    return len(DEFAULT_SOURCES)
