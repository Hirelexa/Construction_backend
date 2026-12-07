"""Authentication and authorisation dependencies. This is the module's public interface.

Other modules protect their routes with ``require_permission(...)`` and never reach into this
module's models or repository. Deny by default (docs/AUTH_REQUIREMENTS.md section 1): a route with
no dependency is public, so every new route declares who may call it.
"""

import uuid
from typing import Annotated, Any

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import PasswordServiceDep, SessionDep, TokenServiceDep
from app.core.config import Settings
from app.core.errors import ForbiddenError, UnauthorizedError
from app.modules.auth.auth_service import AuthContext, AuthService, ClientInfo
from app.modules.auth.catalogue import MODULE_IDS, module_of
from app.modules.auth.errors import ModuleNotEnabledError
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
        organization_id=context.organization.id,
        actor_id=context.user.id,
        actor_label=context.user.name,
        category=category,
        action=action,
        target_type=target_type,
        target_id=target_id,
        detail=detail[:500],
        ip=client.ip,
        request_id=client.request_id,
    )


def _check_enabled(context: AuthContext, keys: set[str]) -> None:
    """403 ``module_not_enabled`` when every listed key is in a module the organization lacks."""
    modules = {module_of(k) for k in keys} - {None}
    if modules and not modules & context.enabled_modules:
        raise ModuleNotEnabledError


def require_permission(*needed: str) -> Any:
    """Dependency factory: the caller must hold every listed permission.

    Permissions already reflect the enabled modules (catalogue.resolve). Unknown keys fail at import
    time, so a typo can never silently allow or deny everything.
    """
    if not needed:
        raise ValueError("require_permission needs at least one permission")
    if bad := unknown_permissions(set(needed)):
        raise ValueError(f"unknown permission(s): {sorted(bad)}")

    async def check(context: CurrentAuth) -> AuthContext:
        if not set(needed) <= context.permissions:
            _check_enabled(context, set(needed))
            raise ForbiddenError
        return context

    return Depends(check)


def require_any_permission(*options: str) -> Any:
    """Dependency factory: the caller must hold at least one of the listed permissions."""
    if not options:
        raise ValueError("require_any_permission needs at least one permission")
    if bad := unknown_permissions(set(options)):
        raise ValueError(f"unknown permission(s): {sorted(bad)}")

    async def check(context: CurrentAuth) -> AuthContext:
        if not set(options) & context.permissions:
            _check_enabled(context, set(options))
            raise ForbiddenError
        return context

    return Depends(check)


def require_module_permission(module_id: str, *needed: str) -> Any:
    """Like ``require_permission``, for keys that must all belong to ``module_id``.

    Kept so routers read as "this is a CRM route"; the module is checked when the route is defined.
    """
    if not needed:
        raise ValueError("require_module_permission needs at least one permission")
    if module_id not in MODULE_IDS:
        raise ValueError(f"unknown module: {module_id}")
    if foreign := {k for k in needed if module_of(k) != module_id}:
        raise ValueError(f"permission(s) {sorted(foreign)} are not in module {module_id}")
    return require_permission(*needed)


def require_module_access(module_id: str) -> Any:
    """Dependency factory: the module is enabled for the organization and the caller holds any
    role in it, even one with no permissions (self-service, such as checking in or applying for
    leave). 403 ``module_not_enabled`` when the module is off; plain 403 without a role in it."""
    if module_id not in MODULE_IDS:
        raise ValueError(f"unknown module: {module_id}")

    async def check(context: CurrentAuth) -> AuthContext:
        if module_id not in context.enabled_modules:
            raise ModuleNotEnabledError
        if module_id not in context.modules:
            raise ForbiddenError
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
    "record_audit",
    "record_system_audit",
    "require_any_permission",
    "require_module_access",
    "require_module_permission",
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
