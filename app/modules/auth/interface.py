"""The auth module's public interface for other modules (read-only).

Other modules call these functions and never reach into auth's models or repository. Request
authorisation lives in ``dependencies.py``; this file is for a service that needs to know who
holds a permission (for example to tell the right people about an event). Nothing here commits.
"""

import uuid

from sqlalchemy import ColumnElement, String, cast, exists, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.catalogue import CUSTOM_PREFIX, module_of, role_keys_with
from app.modules.auth.models import CustomRole, ModuleMembership, OrganizationModule, Role, User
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
    """The active users of the organization who hold ``permission``.

    Administration keys belong to organization admins; module keys to the users whose role in a
    module enabled for the organization includes the key: a pre-defined role (catalogue.py) or one
    of the organization's custom roles for that module.
    """
    if not is_valid_permission(permission):
        raise ValueError(f"unknown permission: {permission}")
    module_id = module_of(permission)
    holder: ColumnElement[bool]
    if module_id is None:
        holder = Role.is_system.is_(True)
    else:
        keys = [key for module, key in role_keys_with(permission) if module == module_id]
        custom_keys = select(literal(CUSTOM_PREFIX) + cast(CustomRole.id, String)).where(
            CustomRole.organization_id == organization_id,
            CustomRole.module_id == module_id,
            CustomRole.permissions.contains([permission]),
        )
        holder = exists().where(
            ModuleMembership.account_id == User.account_id,
            ModuleMembership.organization_id == User.organization_id,
            ModuleMembership.module_id == module_id,
            ModuleMembership.status == "active",
            or_(ModuleMembership.role_key.in_(keys), ModuleMembership.role_key.in_(custom_keys)),
            exists().where(
                OrganizationModule.organization_id == User.organization_id,
                OrganizationModule.module_id == module_id,
                OrganizationModule.status == "active",
            ),
        )
    statement = (
        select(User.id)
        .join(Role, Role.id == User.role_id)
        .where(User.organization_id == organization_id, User.status == "active", holder)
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
