"""Support-only endpoints, mounted at /internal/v1 (not under /api, hidden from the OpenAPI docs).

Authenticated by ``X-Support-Key`` (a support operator, not a user). 404 when no key is configured,
so the endpoint does not exist on a deployment that has not enabled it.
"""

import re
import uuid
from typing import Annotated

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Header,
    Query,
    Response,
    UploadFile,
    status,
)

from app.api.deps import EmailSenderDep
from app.core.errors import NotFoundError, UnprocessableError
from app.modules.auth.access_requests import AccessRequestService
from app.modules.auth.dependencies import ClientDep, SettingsDep
from app.modules.auth.errors import InvalidSupportKeyError
from app.modules.auth.flows_router import InvitationsDep
from app.modules.auth.logo_router import LogoServiceDep
from app.modules.auth.mail import send_quietly
from app.modules.auth.schemas import LogoVersionOut
from app.modules.auth.schemas_flows import (
    OrganizationModuleOut,
    OrganizationModulesUpdate,
    OrganizationRegistered,
    OrganizationRegistration,
)
from app.modules.auth.schemas_requests import AccessRequestOut, AccessRequestReject
from app.modules.auth.service import AuditContext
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
    """Create an organization with its paid modules and invite its first admin. Retry-safe."""
    if idempotency_key is None or not _IDEMPOTENCY_KEY.match(idempotency_key):
        raise UnprocessableError(
            "An Idempotency-Key header of 8 to 100 letters, digits, '-' or '_' is required."
        )
    code, body, email = await support.register_organization(
        name=data.name,
        admin_name=data.admin_name,
        admin_email=data.admin_email,
        modules=data.modules,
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


@router.get("/organizations/{organization_id}/modules", response_model=list[OrganizationModuleOut])
async def list_organization_modules(
    organization_id: uuid.UUID, support: SupportDep, key_id: SupportKeyDep
) -> list[OrganizationModuleOut]:
    """The modules the organization pays for (active) or used to (suspended)."""
    rows = await support.list_modules(organization_id)
    return [OrganizationModuleOut(module_id=m.module_id, status=m.status) for m in rows]


@router.put("/organizations/{organization_id}/modules", response_model=list[OrganizationModuleOut])
async def set_organization_modules(
    organization_id: uuid.UUID,
    data: OrganizationModulesUpdate,
    support: SupportDep,
    key_id: SupportKeyDep,
    client: ClientDep,
) -> list[OrganizationModuleOut]:
    """Set exactly which modules the organization pays for. Removed ones are suspended."""
    rows = await support.set_modules(
        organization_id, data.modules, key_id=key_id, ip=client.ip, request_id=client.request_id
    )
    return [OrganizationModuleOut(module_id=m.module_id, status=m.status) for m in rows]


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


@router.put("/organizations/{organization_id}/logo", response_model=LogoVersionOut)
async def set_organization_logo(
    organization_id: uuid.UUID,
    service: LogoServiceDep,
    key_id: SupportKeyDep,
    client: ClientDep,
    file: Annotated[UploadFile, File()],
) -> LogoVersionOut:
    """Set or replace an organization's logo (same file rules as the Administrator's own PUT)."""
    version = await service.replace(
        organization_id,
        file,
        AuditContext(actor_label=f"support:{key_id}", ip=client.ip, request_id=client.request_id),
    )
    return LogoVersionOut(logo_version=version)


# --- access requests: what the public form collected --------------------------------------------


def get_requests(
    support: SupportDep, invitations: InvitationsDep, settings: SettingsDep
) -> AccessRequestService:
    return AccessRequestService(support, invitations.identity, settings.support_notify_email)


RequestsDep = Annotated[AccessRequestService, Depends(get_requests)]


@router.get("/access-requests", response_model=list[AccessRequestOut])
async def list_access_requests(
    service: RequestsDep,
    _: SupportKeyDep,
    status_filter: Annotated[
        str | None, Query(alias="status", pattern="^(pending|approved|rejected)$")
    ] = "pending",
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[AccessRequestOut]:
    rows = await service.list(status_filter, limit)
    return [AccessRequestOut.model_validate(r, from_attributes=True) for r in rows]


@router.post("/access-requests/{request_id}/approve", response_model=AccessRequestOut)
async def approve_access_request(
    request_id: uuid.UUID,
    background: BackgroundTasks,
    service: RequestsDep,
    key_id: SupportKeyDep,
    client: ClientDep,
    sender: EmailSenderDep,
) -> AccessRequestOut:
    """Register the organization for this request and email its first Administrator."""
    request, email = await service.approve(
        request_id, key_id=key_id, ip=client.ip, request_ref=client.request_id
    )
    background.add_task(send_quietly, sender, email)
    return AccessRequestOut.model_validate(request, from_attributes=True)


@router.post("/access-requests/{request_id}/reject", response_model=AccessRequestOut)
async def reject_access_request(
    request_id: uuid.UUID,
    data: AccessRequestReject,
    service: RequestsDep,
    key_id: SupportKeyDep,
    client: ClientDep,
) -> AccessRequestOut:
    request = await service.reject(
        request_id, data.reason, key_id=key_id, ip=client.ip, request_ref=client.request_id
    )
    return AccessRequestOut.model_validate(request, from_attributes=True)
