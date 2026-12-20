"""The Project foundation's public interface for other modules.

Other modules ask about a project's team roles here and never reach into the foundation's models.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.foundation.repository import FoundationRepository
from app.modules.foundation.schemas import FoundationSummary
from app.modules.foundation.service import FoundationService
from app.modules.hrms.interface import employee_user_ids


async def team_role_exists(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID, role_id: uuid.UUID
) -> bool:
    return await FoundationRepository(session).role_exists(organization_id, project_id, role_id)


async def team_role_names(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> dict[uuid.UUID, str]:
    """Every role of the project, by id."""
    roles = await FoundationRepository(session).team_roles(organization_id, project_id)
    return {role.id: role.name for role in roles}


async def team_role_users(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    role_ids: set[uuid.UUID],
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """The logins of the active people holding each role (role id -> user ids). A role nobody
    active holds, or whose holders have no login, maps to an empty set."""
    holders = await FoundationRepository(session).active_holders(
        organization_id, project_id, role_ids
    )
    logins = await employee_user_ids(session, organization_id, {emp for _, emp in holders})
    found: dict[uuid.UUID, set[uuid.UUID]] = {role_id: set() for role_id in role_ids}
    for role_id, employee_id in holders:
        if employee_id in logins:
            found[role_id].add(logins[employee_id])
    return found


async def foundation_summary(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> FoundationSummary:
    """Where each page of the project's foundation stands (the figures behind the status dots)."""
    return await FoundationService(session).summary(organization_id, project_id)


async def release_blocker(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> str | None:
    """Why the flats of a project cannot be released for sale yet, or None when they can: the
    project holds the release back until its design is ready, and it is not ready."""
    return await FoundationService(session).release_blocker(organization_id, project_id)
