"""Authentication and authorisation dependencies. This is the module's public interface.

Other modules protect their routes with ``require_permission(...)`` and never reach into this
module's models or repository. Deny by default (docs/AUTH_REQUIREMENTS.md section 1): a route with
no dependency is public, so every new route declares who may call it.
"""

import uuid
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import PasswordServiceDep, SessionDep, TokenServiceDep
from app.core.config import Settings
from app.core.errors import ForbiddenError, UnauthorizedError
from app.modules.auth.auth_service import AuthContext, AuthService, ClientInfo
from app.modules.auth.errors import ModuleNotEnabledError
from app.modules.auth.modules import MODULE_HEAD_PERMISSIONS, module_of_permissions
from app.modules.auth.permissions import unknown_permissions
from app.modules.auth.repository import AuthRepository

# auto_error=False so a missing header gets our error envelope, not FastAPI's plain 403.
_bearer = HTTPBearer(auto_error=False, description="Access token from POST /api/v1/auth/login")


def get_settings_from_app(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


SettingsDep = Annotated[Settings, Depends(get_settings_from_app)]


def client_info(request: Request) -> ClientInfo:
    """Who is calling. The IP comes from the connection (uvicorn applies trusted proxy headers
    only for the hosts in ``--forwarded-allow-ips``), never from a header this code reads itself."""
    return ClientInfo(
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        request_id=getattr(request.state, "request_id", None),
    )


ClientDep = Annotated[ClientInfo, Depends(client_info)]


def get_auth_service(
    session: SessionDep,
    passwords: PasswordServiceDep,
    tokens: TokenServiceDep,
    settings: SettingsDep,
) -> AuthService:
    return AuthService(
        session,
        passwords,
        tokens,
        access_ttl_seconds=settings.access_token_ttl_minutes * 60,
    )


AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]


async def get_auth_context(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    service: AuthServiceDep,
) -> AuthContext:
    if credentials is None:
        raise UnauthorizedError
    return await service.authenticate(credentials.credentials)


CurrentAuth = Annotated[AuthContext, Depends(get_auth_context)]


async def record_audit(
    session: AsyncSession,
    context: AuthContext,
    client: ClientInfo,
    *,
    category: str,
    action: str,
    detail: str = "",
    target_type: str | None = None,
    target_id: uuid.UUID | None = None,
) -> None:
    """Append an audit entry for the caller's organization, in the caller's transaction.

    This is how other modules write to the audit log without reaching into this module's internals.
    """
    await AuthRepository(session).add_audit(
        organization_id=context.organization_id,
        actor_id=context.actor_id,
        actor_label=context.actor_label,
        category=category,
        action=action,
        target_type=target_type,
        target_id=target_id,
        detail=detail[:500],
        ip=client.ip,
        request_id=client.request_id,
    )


def require_permission(*needed: str) -> Any:
    """Dependency factory: the caller must hold every listed permission.

    Unknown keys fail at import time, so a typo can never silently allow or deny everything.
    """
    if not needed:
        raise ValueError("require_permission needs at least one permission")
    if bad := unknown_permissions(set(needed)):
        raise ValueError(f"unknown permission(s): {sorted(bad)}")

    module = module_of_permissions(frozenset(needed), require_all=True)

    async def check(context: CurrentAuth, session: SessionDep) -> AuthContext:
        if not set(needed) <= context.permissions:
            raise ForbiddenError
        if module is not None:
            await require_module_enabled(session, context.organization.id, module)
        return context

    return Depends(check)


def require_any_permission(*options: str) -> Any:
    """Dependency factory: the caller must hold at least one of the listed permissions."""
    if not options:
        raise ValueError("require_any_permission needs at least one permission")
    if bad := unknown_permissions(set(options)):
        raise ValueError(f"unknown permission(s): {sorted(bad)}")

    module = module_of_permissions(frozenset(options), require_all=False)

    async def check(context: CurrentAuth, session: SessionDep) -> AuthContext:
        if not set(options) & context.permissions:
            raise ForbiddenError
        if module is not None:
            await require_module_enabled(session, context.organization.id, module)
        return context

    return Depends(check)


async def require_module_enabled(
    session: AsyncSession, organization_id: uuid.UUID, module_id: str
) -> None:
    if not await AuthRepository(session).is_module_enabled(organization_id, module_id):
        raise ModuleNotEnabledError


def require_module_permission(module_id: str, *needed: str) -> Any:
    """Require active module membership and every listed module permission."""
    if not needed:
        raise ValueError("require_module_permission needs at least one permission")

    async def check(context: CurrentAuth, session: SessionDep) -> AuthContext:
        if context.account is None:
            raise ForbiddenError
        await require_module_enabled(session, context.organization.id, module_id)
        membership = await AuthRepository(session).get_module_membership(
            context.account.id, context.organization.id, module_id
        )
        if membership is None or membership.status != "active":
            raise ForbiddenError
        held = await AuthRepository(session).module_permissions(
            context.account.id, context.organization.id, module_id
        )
        if not set(needed) <= held:
            raise ForbiddenError
        return context

    return Depends(check)


@dataclass(frozen=True)
class ModuleCaller:
    """An authenticated caller together with the permissions their module role grants."""

    context: AuthContext
    account_id: uuid.UUID
    permissions: frozenset[str]
    client: ClientInfo

    @property
    def organization_id(self) -> uuid.UUID:
        return self.context.organization.id

    def can(self, permission: str) -> bool:
        return permission in self.permissions


def require_module_caller(module_id: str, *needed: str, any_of: bool = False) -> Any:
    """Like ``require_module_permission`` but hands the route the caller's module permissions, so a
    service can scope data by what the caller may do. ``any_of`` accepts any one permission."""
    if not needed:
        raise ValueError("require_module_caller needs at least one permission")

    async def check(context: CurrentAuth, session: SessionDep, client: ClientDep) -> ModuleCaller:
        if context.account is None:
            raise ForbiddenError
        await require_module_enabled(session, context.organization.id, module_id)
        held = await AuthRepository(session).module_permissions(
            context.account.id, context.organization.id, module_id
        )
        wanted = set(needed)
        if not (wanted & held if any_of else wanted <= held):
            raise ForbiddenError
        return ModuleCaller(
            context=context, account_id=context.account.id, permissions=held, client=client
        )

    return Depends(check)


async def ensure_org_or_module_head(
    session: AsyncSession,
    context: AuthContext,
    options: frozenset[str],
    module_id: str | None,
) -> None:
    """Pass for a holder of any listed organization permission, or for the head of ``module_id``.

    The head of a module (for example the HR Manager for HRMS) manages that module's people and
    nothing else, so a request that names no module, or another one, still needs the organization
    permission.
    """
    if options & context.permissions:
        return
    head = MODULE_HEAD_PERMISSIONS.get(module_id or "")
    if module_id is None or head is None or context.account is None:
        raise ForbiddenError
    await require_module_enabled(session, context.organization.id, module_id)
    held = await AuthRepository(session).module_permissions(
        context.account.id, context.organization.id, module_id
    )
    if head not in held:
        raise ForbiddenError


def require_org_or_module_head(*options: str) -> Any:
    """Like ``require_any_permission`` for the organization permissions in ``options``, but the head
    of the module named by the route's ``module_id`` (path or query) is let through as well."""
    if not options:
        raise ValueError("require_org_or_module_head needs at least one permission")
    if bad := unknown_permissions(set(options)):
        raise ValueError(f"unknown permission(s): {sorted(bad)}")
    wanted = frozenset(options)

    async def check(context: CurrentAuth, session: SessionDep, request: Request) -> AuthContext:
        module_id = request.path_params.get("module_id") or request.query_params.get("module_id")
        await ensure_org_or_module_head(session, context, wanted, module_id)
        return context

    return Depends(check)


def require_project_permission(project_id_param: str, *needed: str) -> Any:
    """Require active project membership and project role permissions."""
    if not needed:
        raise ValueError("require_project_permission needs at least one permission")

    async def check(
        context: CurrentAuth,
        session: SessionDep,
        request: Request,
    ) -> AuthContext:
        if context.account is None:
            raise ForbiddenError
        await require_module_enabled(session, context.organization.id, "crm")
        project_id = request.path_params.get(project_id_param)
        if project_id is None:
            raise ForbiddenError
        try:
            parsed = uuid.UUID(str(project_id))
        except (TypeError, ValueError) as exc:
            raise ForbiddenError from exc
        held = await AuthRepository(session).project_permissions(
            context.account.id, context.organization.id, parsed
        )
        if not set(needed) <= held:
            raise ForbiddenError
        return context

    return Depends(check)


__all__ = [
    "AuthContext",
    "AuthServiceDep",
    "ClientDep",
    "ClientInfo",
    "CurrentAuth",
    "SettingsDep",
    "ensure_org_or_module_head",
    "record_audit",
    "record_system_audit",
    "require_any_permission",
    "require_module_permission",
    "require_org_or_module_head",
    "require_permission",
    "require_project_permission",
]


async def record_system_audit(
    session: AsyncSession,
    organization_id: uuid.UUID,
    *,
    label: str,
    category: str,
    action: str,
    detail: str = "",
    target_type: str | None = None,
    target_id: uuid.UUID | None = None,
) -> None:
    """Append an audit entry made by a scheduled job, with no signed-in user and no request."""
    await AuthRepository(session).add_audit(
        organization_id=organization_id,
        actor_id=None,
        actor_label=label,
        category=category,
        action=action,
        target_type=target_type,
        target_id=target_id,
        detail=detail[:500],
        ip=None,
        request_id=None,
    )
