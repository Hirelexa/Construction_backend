"""The company logo and the authorised signature of the caller's organization. HTTP only: the rules
are in ``organization_logo`` and ``organization_signature``.

GET is open to every signed-in user of the organization; changing or removing the logo needs
``roles:manage`` (Administrators). Support sets a logo through ``/internal/v1`` instead. Everything
about the signature needs the Administrator role itself; finance and payroll read it through their
own routes.
"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Header, Response, UploadFile, status
from pydantic import StringConstraints

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse, ForbiddenError
from app.core.files import FileStorage
from app.core.storage import document_storage
from app.modules.auth.auth_service import AuthContext
from app.modules.auth.dependencies import ClientDep, CurrentAuth, SettingsDep, require_permission
from app.modules.auth.organization_logo import OrganizationLogoService
from app.modules.auth.organization_signature import OrganizationSignatureService
from app.modules.auth.schemas import (
    LogoVersionOut,
    OrganizationOut,
    OrganizationUpdate,
    SignatureOut,
)

router = APIRouter(
    prefix="/organization",
    tags=["organization"],
    responses={401: {"model": ErrorResponse}},
)

ManageLogo: Any = require_permission("roles:manage")


async def _administrator(context: CurrentAuth) -> AuthContext:
    """Only the Administrator role (the system role) sets, reads or removes the signature."""
    if context.user.role is None or not context.user.role.is_system:
        raise ForbiddenError("Only an Administrator can manage the signature.")
    return context


ManageSignature: Any = Depends(_administrator)
UPLOAD_ERRORS: dict[int | str, dict[str, Any]] = {
    403: {"model": ErrorResponse},
    413: {"model": ErrorResponse},
    415: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}


def get_logo_storage(settings: SettingsDep) -> FileStorage:
    return document_storage(settings)


def get_logo_service(
    session: SessionDep, storage: Annotated[FileStorage, Depends(get_logo_storage)]
) -> OrganizationLogoService:
    return OrganizationLogoService(session, storage)


LogoServiceDep = Annotated[OrganizationLogoService, Depends(get_logo_service)]


def get_signature_service(
    session: SessionDep, storage: Annotated[FileStorage, Depends(get_logo_storage)]
) -> OrganizationSignatureService:
    return OrganizationSignatureService(session, storage)


SignatureServiceDep = Annotated[OrganizationSignatureService, Depends(get_signature_service)]
SignatoryName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
]
SignatoryTitle = Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)]


def etag_for(version: int) -> str:
    return f'"{version}"'


def matches(if_none_match: str | None, etag: str) -> bool:
    """Whether an ``If-None-Match`` header names this ETag (a weak ``W/`` prefix is ignored)."""
    if if_none_match is None:
        return False
    for candidate in if_none_match.split(","):
        candidate = candidate.strip()
        if candidate == "*" or candidate.removeprefix("W/") == etag:
            return True
    return False


@router.patch(
    "",
    response_model=OrganizationOut,
    responses={403: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
)
async def update_organization(
    data: OrganizationUpdate,
    context: Annotated[AuthContext, ManageLogo],
    service: LogoServiceDep,
    client: ClientDep,
) -> OrganizationOut:
    """Update the organization's display name."""
    org = await service.rename(
        context.organization.id,
        data.name,
        context.audit(ip=client.ip, request_id=client.request_id),
    )
    return OrganizationOut(
        id=org.id,
        name=org.name,
        slug=org.slug,
        logo_version=org.logo_version if org.logo_key else None,
    )


@router.get(
    "/logo",
    responses={
        200: {"content": {"image/png": {}, "image/jpeg": {}}},
        304: {"description": "The logo has not changed."},
        404: {"model": ErrorResponse},
    },
    response_class=Response,
)
async def get_logo(
    context: CurrentAuth,
    service: LogoServiceDep,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    """The logo's bytes. Cache by version: the ETag changes whenever the logo does.

    A ``?v=<n>`` query (a cache buster) is ignored.
    """
    info = await service.info(context.organization.id)
    etag = etag_for(info.version)
    headers = {
        "ETag": etag,
        "Cache-Control": "private, no-cache",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": "inline",
    }
    if matches(if_none_match, etag):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    return Response(content=await service.load(info), media_type=info.content_type, headers=headers)


@router.put("/logo", response_model=LogoVersionOut, responses=UPLOAD_ERRORS)
async def put_logo(
    context: Annotated[AuthContext, ManageLogo],
    service: LogoServiceDep,
    client: ClientDep,
    file: Annotated[UploadFile, File()],
) -> LogoVersionOut:
    """Set or replace the logo. A PNG or JPEG of at most 2 MB, 16 to 4000 pixels on each side."""
    version = await service.replace(
        context.organization.id, file, context.audit(ip=client.ip, request_id=client.request_id)
    )
    return LogoVersionOut(logo_version=version)


@router.delete(
    "/logo", status_code=status.HTTP_204_NO_CONTENT, responses={403: {"model": ErrorResponse}}
)
async def delete_logo(
    context: Annotated[AuthContext, ManageLogo], service: LogoServiceDep, client: ClientDep
) -> None:
    """Remove the logo. Safe to call when there is none."""
    await service.remove(
        context.organization.id, context.audit(ip=client.ip, request_id=client.request_id)
    )


@router.get(
    "/signature", response_model=SignatureOut | None, responses={403: {"model": ErrorResponse}}
)
async def get_signature(
    context: Annotated[AuthContext, ManageSignature], service: SignatureServiceDep
) -> SignatureOut | None:
    """The authorised signatory's signature, or null when there is none."""
    found = await service.get(context.organization.id)
    return SignatureOut.model_validate(found) if found else None


@router.put("/signature", status_code=status.HTTP_204_NO_CONTENT, responses=UPLOAD_ERRORS)
async def put_signature(
    context: Annotated[AuthContext, ManageSignature],
    service: SignatureServiceDep,
    client: ClientDep,
    name: Annotated[SignatoryName, Form()],
    title: Annotated[SignatoryTitle, Form()] = "",
    file: Annotated[UploadFile | None, File()] = None,
) -> None:
    """Set or replace the signature: a PNG or JPEG of at most 1 MB, 16 to 4000 pixels on each side.
    Without a file, only the name and designation of the existing signature change."""
    await service.save(
        context.organization.id,
        file,
        name,
        title or None,
        context.audit(ip=client.ip, request_id=client.request_id),
    )


@router.delete(
    "/signature", status_code=status.HTTP_204_NO_CONTENT, responses={403: {"model": ErrorResponse}}
)
async def delete_signature(
    context: Annotated[AuthContext, ManageSignature],
    service: SignatureServiceDep,
    client: ClientDep,
) -> None:
    """Remove the signature. Safe to call when there is none."""
    await service.remove(
        context.organization.id, context.audit(ip=client.ip, request_id=client.request_id)
    )
