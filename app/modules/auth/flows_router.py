"""Invitation acceptance, password reset and change, and the caller's own sessions."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Response, status

from app.api.deps import EmailSenderDep
from app.core.errors import ErrorResponse
from app.core.pagination import MAX_LIMIT, Page
from app.modules.auth.account_service import AccountService
from app.modules.auth.dependencies import (
    AuthServiceDep,
    ClientDep,
    CurrentAuth,
    SettingsDep,
)
from app.modules.auth.invitations import InvitationService
from app.modules.auth.mail import send_quietly
from app.modules.auth.router import _set_refresh_cookie, session_out
from app.modules.auth.schemas import SessionOut
from app.modules.auth.schemas_flows import (
    AcceptInvite,
    ChangePassword,
    ForgotPassword,
    InviteInfoOut,
    InviteInfoRequest,
    ResetPassword,
    SessionInfo,
)

router = APIRouter(
    prefix="/auth",
    tags=["auth"],
    responses={422: {"model": ErrorResponse}, 429: {"model": ErrorResponse}},
)
BAD_LINK: dict[int | str, dict[str, Any]] = {400: {"model": ErrorResponse}}


def get_invitations(auth: AuthServiceDep, settings: SettingsDep) -> InvitationService:
    return InvitationService(auth, settings.app_base_url)


def get_accounts(auth: AuthServiceDep, settings: SettingsDep) -> AccountService:
    return AccountService(auth, settings.app_base_url)


InvitationsDep = Annotated[InvitationService, Depends(get_invitations)]
AccountsDep = Annotated[AccountService, Depends(get_accounts)]


# --- invitations (the invited person is anonymous) ----------------------------------------------


@router.post("/invite-info", response_model=InviteInfoOut, responses=BAD_LINK)
async def invite_info(
    data: InviteInfoRequest, service: InvitationsDep, client: ClientDep
) -> InviteInfoOut:
    """Who an invitation is for. The token travels in the body, never in the URL."""
    info = await service.lookup(data.token, client)
    return InviteInfoOut(
        organization=info.organization, email=info.email, role=info.role, name=info.name
    )


@router.post("/accept-invite", response_model=SessionOut, responses=BAD_LINK)
async def accept_invite(
    data: AcceptInvite,
    response: Response,
    service: InvitationsDep,
    auth: AuthServiceDep,
    client: ClientDep,
    settings: SettingsDep,
) -> SessionOut:
    """Create the account, set the password and sign in, in one step."""
    issued = await service.accept(data.token, data.name, data.password, client)
    _set_refresh_cookie(response, settings, issued)
    return await session_out(issued, auth)


# --- password reset (anonymous) -----------------------------------------------------------------


@router.post("/forgot-password", status_code=status.HTTP_202_ACCEPTED)
async def forgot_password(
    data: ForgotPassword,
    background: BackgroundTasks,
    service: AccountsDep,
    client: ClientDep,
    sender: EmailSenderDep,
) -> dict[str, str]:
    """Always 202, whether or not the email has an account."""
    email = await service.forgot_password(data.email, client)
    background.add_task(send_quietly, sender, email)  # after the response: timing reveals nothing
    return {"detail": "If that email has an account, a reset link is on its way."}


@router.post("/reset-password", status_code=status.HTTP_204_NO_CONTENT, responses=BAD_LINK)
async def reset_password(data: ResetPassword, service: AccountsDep, client: ClientDep) -> None:
    await service.reset_password(data.token, data.password, client)


# --- the signed-in person ------------------------------------------------------------------------


@router.post("/change-password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    data: ChangePassword, context: CurrentAuth, service: AccountsDep, client: ClientDep
) -> None:
    """Change your password. Every other session is signed out."""
    await service.change_password(context, data.current_password, data.new_password, client)


@router.get("/sessions", response_model=Page[SessionInfo])
async def list_sessions(
    context: CurrentAuth,
    service: AccountsDep,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 5,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[SessionInfo]:
    rows, total = await service.list_sessions(context, limit=limit, offset=offset)
    return Page(
        items=[
            SessionInfo(
                id=r.id,
                started_at=r.started_at,
                last_used_at=r.last_used_at,
                user_agent=r.user_agent,
                ip=r.ip,
                current=r.current,
            )
            for r in rows
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_session(
    session_id: uuid.UUID, context: CurrentAuth, service: AccountsDep, client: ClientDep
) -> None:
    await service.revoke_session(context, session_id, client)
