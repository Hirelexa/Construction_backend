"""The projects module's public interface for other modules (read-only)."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.projects.repository import ProjectRepository


async def project_exists(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> bool:
    """True when the project belongs to the organization (another organization's is not found)."""
    return await ProjectRepository(session).get(organization_id, project_id) is not None


__all__ = ["project_exists"]
