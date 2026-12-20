"""The foundation module's public interface for other modules (read-only). Nothing here commits."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.foundation.service import FoundationService


async def release_blocker(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> str | None:
    """Why the flats of a project cannot be released for sale yet, or None when they can: the
    project holds the release back until its design is ready, and it is not ready."""
    return await FoundationService(session).release_blocker(organization_id, project_id)
