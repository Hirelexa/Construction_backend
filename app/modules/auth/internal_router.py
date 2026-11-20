"""Support-only endpoints, mounted at /internal/v1 (not under /api, hidden from the OpenAPI docs).

Authenticated by ``X-Support-Key`` (a support operator, not a user). 404 when no key is configured,
so the endpoint does not exist on a deployment that has not enabled it.
"""

import re
import uuid
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Response, status

from app.api.deps import EmailSenderDep
from app.core.errors import NotFoundError, UnprocessableError
from app.modules.auth.dependencies import ClientDep, SettingsDep
from app.modules.auth.errors import InvalidSupportKeyError
from app.modules.auth.flows_router import InvitationsDep
from app.modules.auth.mail import send_quietly
from app.modules.auth.schemas_flows import OrganizationRegistered, OrganizationRegistration
from app.modules.auth.support import SupportService, verify_support_key

router = APIRouter(prefix="/internal/v1", include_in_schema=False)
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_-]{8,100}$")


def get_support(invitations: InvitationsDep) -> SupportService:
    return SupportService(invitations)


SupportDep = Annotated[SupportService, Depends(get_support)]


async def support_key_id(
    settings: SettingsDep,
    support: SupportDep,
    client: ClientDep,
    x_support_key: Annotated[str | None, Header()] = None,
) -> str:
    """Throttle first (so guessing is slow), then check the key in constant time."""
    if not settings.support_key_hashes:
        raise NotFoundError("Not Found")
    await support.throttle(client.ip)
    key_id = verify_support_key(x_support_key, settings)
    if key_id is None:
        raise InvalidSupportKeyError
    return key_id


SupportKeyDep = Annotated[str, Depends(support_key_id)]


@router.post(
    "/organizations", response_model=OrganizationRegistered, status_code=status.HTTP_201_CREATED
)
async def register_organization(
    data: OrganizationRegistration,
    response: Response,
    background: BackgroundTasks,
    support: SupportDep,
    key_id: SupportKeyDep,
    client: ClientDep,
    sender: EmailSenderDep,
    idempotency_key: Annotated[str | None, Header()] = None,
) -> OrganizationRegistered:
    """Create an organization and invite its first Administrator. Retry-safe (Idempotency-Key)."""
    if idempotency_key is None or not _IDEMPOTENCY_KEY.match(idempotency_key):
        raise UnprocessableError(
            "An Idempotency-Key header of 8 to 100 letters, digits, '-' or '_' is required."
        )
    code, body, email = await support.register_organization(
        name=data.name,
        admin_name=data.admin_name,
        admin_email=data.admin_email,
        idempotency_key=idempotency_key,
        key_id=key_id,
        ip=client.ip,
        request_id=client.request_id,
    )
    response.status_code = code
    background.add_task(send_quietly, sender, email)
    return OrganizationRegistered(
        organization_id=uuid.UUID(body["organization_id"]), admin_email=body["admin_email"]
    )


@router.post("/organizations/{organization_id}/admin-invite", status_code=status.HTTP_202_ACCEPTED)
async def resend_admin_invite(
    organization_id: uuid.UUID,
    background: BackgroundTasks,
    support: SupportDep,
    key_id: SupportKeyDep,
    client: ClientDep,
    sender: EmailSenderDep,
) -> dict[str, str]:
    """Revoke the first Administrator's old invitation and email a new one."""
    email = await support.resend_admin_invite(
        organization_id, key_id=key_id, ip=client.ip, request_id=client.request_id
    )
    background.add_task(send_quietly, sender, email)
    return {"detail": "A new invitation is on its way."}
