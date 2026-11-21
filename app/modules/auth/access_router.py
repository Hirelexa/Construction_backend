"""The public "request access" form. Anyone may ask; nothing is created until support approves."""

from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, status

from app.api.deps import EmailSenderDep
from app.core.errors import ErrorResponse
from app.modules.auth.access_requests import AccessRequestService
from app.modules.auth.dependencies import ClientDep, SettingsDep
from app.modules.auth.flows_router import InvitationsDep
from app.modules.auth.mail import send_all
from app.modules.auth.schemas_requests import AccessRequestCreate
from app.modules.auth.support import SupportService

router = APIRouter(
    prefix="/access-requests",
    tags=["access requests"],
    responses={422: {"model": ErrorResponse}, 429: {"model": ErrorResponse}},
)


def get_access_requests(invitations: InvitationsDep, settings: SettingsDep) -> AccessRequestService:
    return AccessRequestService(
        SupportService(invitations), invitations.identity, settings.support_notify_email
    )


AccessRequestsDep = Annotated[AccessRequestService, Depends(get_access_requests)]


@router.post("", status_code=status.HTTP_202_ACCEPTED)
async def request_access(
    data: AccessRequestCreate,
    background: BackgroundTasks,
    service: AccessRequestsDep,
    client: ClientDep,
    sender: EmailSenderDep,
) -> dict[str, str]:
    """Always 202, so the form never shows whether an address already asked or has an account."""
    emails = await service.submit(data, client.ip)
    background.add_task(send_all, sender, emails)
    return {"detail": "Thank you. Our team will review your request and email you."}
