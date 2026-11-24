"""The auth module's public interface for other modules (read-only).

Other modules call these functions and never reach into auth's models or repository. Request
authorisation lives in ``dependencies.py``; this file is for a service that needs to know who
holds a permission (for example to tell the right people about an event). Nothing here commits.
"""

import uuid

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.models import Role, RolePermission, User
from app.modules.auth.permissions import is_valid_permission

# A guard against a huge organization: nobody is told about an event more than this many times.
MAX_RECIPIENTS = 500


async def active_user_ids_with_permission(
    session: AsyncSession,
    organization_id: uuid.UUID,
    permission: str,
    *,
    limit: int = MAX_RECIPIENTS,
) -> list[uuid.UUID]:
    """The active users of the organization whose role holds ``permission``.

    The Administrator role holds every permission in code (it has no rows), so its users count.
    """
    if not is_valid_permission(permission):
        raise ValueError(f"unknown permission: {permission}")
    statement = (
        select(User.id)
        .join(Role, Role.id == User.role_id)
        .where(
            User.organization_id == organization_id,
            User.status == "active",
            or_(
                Role.is_system.is_(True),
                exists().where(
                    RolePermission.role_id == Role.id, RolePermission.permission == permission
                ),
            ),
        )
        .order_by(User.id)
        .limit(limit)
    )
    return list((await session.scalars(statement)).all())


async def is_active_user(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID
) -> bool:
    """Whether this person is an active user of the organization."""
    found = await session.scalar(
        select(User.id).where(
            User.id == user_id, User.organization_id == organization_id, User.status == "active"
        )
    )
    return found is not None
