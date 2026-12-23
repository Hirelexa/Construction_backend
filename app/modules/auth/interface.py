"""The auth module's public interface for other modules (read-only).

Other modules call these functions and never reach into auth's models or repository. Request
authorisation lives in ``dependencies.py``; this file is for a service that needs to know who
holds a permission (for example to tell the right people about an event). Nothing here commits.
"""

import logging
import uuid

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.core.files import FileStorage
from app.modules.auth.models import (
    ModuleMembership,
    ModuleRolePermission,
    Role,
    RolePermission,
    User,
)
from app.modules.auth.modules import module_of_permissions
from app.modules.auth.organization_logo import OrganizationLogoService
from app.modules.auth.organization_signature import OrganizationSignatureService, Signature
from app.modules.auth.permissions import is_valid_permission
from app.modules.auth.repository import AuthRepository
from app.modules.auth.schemas import SignatureOut as SignatureOut

logger = logging.getLogger(__name__)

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

    Module-scoped permissions require an active membership and role in that module (plus the
    Administrator system role), so users without CRM access never receive CRM/Finance notices.
    """
    if not is_valid_permission(permission):
        raise ValueError(f"unknown permission: {permission}")
    module = module_of_permissions(frozenset({permission}), require_all=True)
    if module is not None:
        return await active_user_ids_with_module_permission(
            session, organization_id, module, permission, limit=limit
        )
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


async def active_user_ids_with_module_permission(
    session: AsyncSession,
    organization_id: uuid.UUID,
    module_id: str,
    permission: str,
    *,
    limit: int = MAX_RECIPIENTS,
) -> list[uuid.UUID]:
    """Active users whose role in ``module_id`` holds ``permission``, and the Administrator."""
    statement = (
        select(User.id)
        .join(Role, Role.id == User.role_id)
        .where(
            User.organization_id == organization_id,
            User.status == "active",
            or_(
                Role.is_system.is_(True),
                exists().where(
                    ModuleMembership.account_id == User.account_id,
                    ModuleMembership.organization_id == organization_id,
                    ModuleMembership.module_id == module_id,
                    ModuleMembership.status == "active",
                    ModuleRolePermission.role_id == ModuleMembership.role_id,
                    ModuleRolePermission.permission == permission,
                ),
            ),
        )
        .order_by(User.id)
        .limit(limit)
    )
    return list((await session.scalars(statement)).all())


async def user_has_module_access(
    session: AsyncSession,
    organization_id: uuid.UUID,
    account_id: uuid.UUID | None,
    module_id: str,
    *,
    is_system: bool = False,
) -> bool:
    """Whether a caller can access ``module_id`` (enabled in org and held by user)."""
    repo = AuthRepository(session)
    if not await repo.is_module_enabled(organization_id, module_id):
        return False
    if is_system:
        return True
    if account_id is None:
        return False
    return bool(await repo.module_permissions(account_id, organization_id, module_id))


async def active_user_ids_for_accounts(
    session: AsyncSession, organization_id: uuid.UUID, account_ids: list[uuid.UUID]
) -> list[uuid.UUID]:
    """The active users of the organization behind these accounts (a person may hold several)."""
    if not account_ids:
        return []
    statement = (
        select(User.id)
        .where(
            User.organization_id == organization_id,
            User.account_id.in_(account_ids),
            User.status == "active",
        )
        .limit(MAX_RECIPIENTS)
    )
    return list((await session.scalars(statement)).all())


async def accounts_of_users(
    session: AsyncSession, organization_id: uuid.UUID, user_ids: set[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    """The account behind each active user of the organization (user id -> account id)."""
    if not user_ids:
        return {}
    rows = await session.execute(
        select(User.id, User.account_id).where(
            User.organization_id == organization_id,
            User.id.in_(user_ids),
            User.status == "active",
        )
    )
    return {user_id: account_id for user_id, account_id in rows}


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


async def module_permissions(
    session: AsyncSession, organization_id: uuid.UUID, account_id: uuid.UUID, module_id: str
) -> frozenset[str]:
    """What the person's role in ``module_id`` lets them do (empty when they have none)."""
    return await AuthRepository(session).module_permissions(account_id, organization_id, module_id)


async def organization_logo(
    session: AsyncSession, storage: FileStorage, organization_id: uuid.UUID
) -> tuple[bytes, str] | None:
    """The organization's logo and its type, for printing on a document. None when there is none or
    it cannot be read: a document is never refused for its logo."""
    logos = OrganizationLogoService(session, storage)
    try:
        info = await logos.info(organization_id)
    except NotFoundError:
        return None
    try:
        return await logos.load(info), info.content_type
    except Exception:
        logger.warning("The logo could not be read for a document", exc_info=True)
        return None


async def organization_signature(
    session: AsyncSession, storage: FileStorage, organization_id: uuid.UUID
) -> SignatureOut | None:
    """The authorised signatory's signature, for printing on a document. None when there is none."""
    found = await OrganizationSignatureService(session, storage).get(organization_id)
    return SignatureOut.model_validate(found) if found else None


async def organization_signature_file(
    session: AsyncSession, storage: FileStorage, organization_id: uuid.UUID
) -> Signature | None:
    """The same signature with the picture's own bytes, for a PDF made on the server. None also when
    it cannot be read: a document is never refused for its signature."""
    try:
        return await OrganizationSignatureService(session, storage).get(organization_id)
    except Exception:
        logger.warning("The signature could not be read for a document", exc_info=True)
        return None
