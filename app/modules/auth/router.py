import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Cookie, Request, Response, status

from app.core.config import Settings
from app.core.errors import AppError, ErrorResponse, UnauthorizedError
from app.db.tenancy import bind_account, bind_tenant
from app.modules.auth.auth_service import AuthContext, AuthService, IssuedSession
from app.modules.auth.dependencies import (
    AuthServiceDep,
    ClientDep,
    CurrentAuth,
    SettingsDep,
)
from app.modules.auth.modules import MODULE_IDS
from app.modules.auth.repository import AuthRepository
from app.modules.auth.schemas import (
    LoginRequest,
    OrganizationOut,
    RoleOut,
    SessionOut,
    UserOut,
)

router = APIRouter(
    prefix="/auth",
    tags=["auth"],
    responses={422: {"model": ErrorResponse}, 429: {"model": ErrorResponse}},
)

REFRESH_COOKIE = "refresh_token"
COOKIE_PATH = "/api/v1/auth"  # the browser sends the cookie to these endpoints only
CSRF_HEADER = "X-Requested-With"
CSRF_VALUE = "construction-web"
UNAUTHORIZED: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse}}


class CsrfError(AppError):
    status_code = 403
    code = "csrf_failed"
    message = "The request was not accepted."


def enforce_csrf(request: Request, settings: Settings) -> None:
    """Protect the cookie-authenticated endpoints from cross-site requests.

    Three layers (docs/AUTH_REQUIREMENTS.md section 4): the cookie is ``SameSite``; a browser
    ``Origin`` must be on the allowlist; and a custom header is required, which a cross-site form or
    image request cannot send and which forces a CORS preflight for anything else.
    """
    if request.headers.get(CSRF_HEADER) != CSRF_VALUE:
        raise CsrfError
    origin = request.headers.get("origin")
    if origin is not None and origin not in settings.cors_origins:
        raise CsrfError


def _set_refresh_cookie(response: Response, settings: Settings, issued: IssuedSession) -> None:
    remaining = int((issued.refresh_expires_at - datetime.now(UTC)).total_seconds())
    response.set_cookie(
        REFRESH_COOKIE,
        issued.refresh_token,
        # A session cookie unless the person asked to be remembered; the server-side lifetime
        # (30 days absolute, 7 days idle) applies either way.
        max_age=max(1, remaining) if issued.persistent else None,
        path=COOKIE_PATH,
        domain=settings.auth_cookie_domain,
        secure=settings.auth_cookie_secure,
        httponly=True,
        samesite=settings.auth_cookie_samesite,
    )


def _clear_refresh_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        REFRESH_COOKIE,
        path=COOKIE_PATH,
        domain=settings.auth_cookie_domain,
        secure=settings.auth_cookie_secure,
        httponly=True,
        samesite=settings.auth_cookie_samesite,
    )


async def user_out(context: AuthContext, repository: AuthRepository) -> UserOut:
    user, organization = context.user, context.organization
    if user.role is None:
        raise UnauthorizedError
    scoped_permissions = (
        await repository.module_permissions_by_module(context.account.id, organization.id)
        if context.account is not None
        else {}
    )
    module_roles = (
        await repository.module_role_names(context.account.id, organization.id)
        if context.account is not None
        else {}
    )
    module_ids = MODULE_IDS
    enabled = set(await repository.list_enabled_modules(organization.id))
    return UserOut(
        id=user.id,
        name=user.name,
        email=user.email,
        status=user.status,
        role=RoleOut(id=user.role.id, name=user.role.name, is_system=user.role.is_system),
        organization=OrganizationOut(
            id=organization.id,
            name=organization.name,
            slug=organization.slug,
            logo_version=organization.logo_version if organization.logo_key else None,
        ),
        permissions=sorted(context.permissions),
        modules=[
            module_id
            for module_id in module_ids
            if module_id in enabled and scoped_permissions.get(module_id)
        ],
        module_permissions={
            module_id: sorted(scoped_permissions.get(module_id, ())) for module_id in module_ids
        },
        module_roles={
            module_id: module_roles[module_id]
            for module_id in module_ids
            if module_id in module_roles
        },
        last_login_at=user.last_login_at,
    )


async def session_out(issued: IssuedSession, service: AuthService) -> SessionOut:
    return SessionOut(
        access_token=issued.access_token,
        expires_in=issued.expires_in,
        user=await user_out(issued.context, service.repo),
    )


@router.post("/login", response_model=SessionOut, responses=UNAUTHORIZED)
async def login(
    data: LoginRequest,
    response: Response,
    service: AuthServiceDep,
    client: ClientDep,
    settings: SettingsDep,
) -> SessionOut:
    """Sign in. Every failure is the same 401, whatever the reason."""
    issued = await service.login(
        data.email,
        data.password,
        client,
        remember=data.remember_me,
        organization_id=data.organization_id,
    )
    _set_refresh_cookie(response, settings, issued)
    return await session_out(issued, service)


@router.post(
    "/refresh", response_model=SessionOut, responses={**UNAUTHORIZED, 403: {"model": ErrorResponse}}
)
async def refresh(
    request: Request,
    response: Response,
    service: AuthServiceDep,
    client: ClientDep,
    settings: SettingsDep,
    refresh_token: Annotated[str | None, Cookie(alias=REFRESH_COOKIE)] = None,
) -> SessionOut:
    """Trade the refresh cookie for a new access token (and a rotated cookie)."""
    enforce_csrf(request, settings)
    issued = await service.refresh(refresh_token, client)
    _set_refresh_cookie(response, settings, issued)  # persistence is carried on the session
    return await session_out(issued, service)


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={403: {"model": ErrorResponse}},
)
async def logout(
    request: Request,
    response: Response,
    service: AuthServiceDep,
    client: ClientDep,
    settings: SettingsDep,
    refresh_token: Annotated[str | None, Cookie(alias=REFRESH_COOKIE)] = None,
) -> None:
    """End this session everywhere it was used. Safe to call twice."""
    enforce_csrf(request, settings)
    await service.logout(refresh_token, client)
    _clear_refresh_cookie(response, settings)


@router.get("/me", response_model=UserOut, responses=UNAUTHORIZED)
async def me(context: CurrentAuth, service: AuthServiceDep) -> UserOut:
    """The signed-in user, with the permissions their role holds right now."""
    return await user_out(context, service.repo)


@router.get("/organizations", response_model=list[OrganizationOut], responses=UNAUTHORIZED)
async def organizations(context: CurrentAuth, service: AuthServiceDep) -> list[OrganizationOut]:
    """Organizations active for the global account."""
    if context.account is None:
        return []
    memberships = await service.repo.list_organization_memberships(context.account.id)
    rows: list[OrganizationOut] = []
    for membership in memberships:
        organization = await service.repo.get_organization(membership.organization_id)
        if organization is not None:
            rows.append(
                OrganizationOut(
                    id=organization.id,
                    name=organization.name,
                    slug=organization.slug,
                    logo_version=organization.logo_version if organization.logo_key else None,
                )
            )
    return rows


@router.post(
    "/switch-organization", response_model=SessionOut, responses={401: {"model": ErrorResponse}}
)
async def switch_organization(
    organization_id: uuid.UUID,
    context: CurrentAuth,
    service: AuthServiceDep,
    response: Response,
    client: ClientDep,
    settings: SettingsDep,
) -> SessionOut:
    if context.account is None:
        raise UnauthorizedError
    await bind_tenant(service.session, organization_id)
    await bind_account(service.session, context.account.id)
    membership = await service.repo.get_organization_membership(context.account.id, organization_id)
    if membership is None or membership.status != "active":
        raise UnauthorizedError
    user = await service.repo.get_user_by_account(organization_id, context.account.id)
    organization = await service.repo.get_organization(organization_id)
    if user is None or organization is None or organization.status != "active":
        raise UnauthorizedError
    issued = await service.issue_session(user, organization, client)
    await service.session.commit()
    _set_refresh_cookie(response, settings, issued)
    return await session_out(issued, service)
