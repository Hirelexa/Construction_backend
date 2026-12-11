"""HTTP only: parameters in, schemas out. The rules live in the services.

Customers belong to the organization (``/customers``). Anything about a booking sits under
``/projects/{project_id}``. Every call is scoped to the caller's organization, and another
organization's ids return 404. Lists use keyset pagination with a limit of at most 100.
"""

import re
import uuid
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    Path,
    Query,
    Response,
    UploadFile,
    status,
)
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, StreamingResponse

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse, UnprocessableError
from app.core.file_links import FileLinkOut
from app.core.files import FileStorage
from app.core.storage import document_storage
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    SettingsDep,
    require_module_permission,
)
from app.modules.owners.booking_service import BookingOwnersService
from app.modules.owners.communications import router as communications_router
from app.modules.owners.postsales_ops import router as postsales_ops_router
from app.modules.owners.contract_service import ContractService
from app.modules.owners.contracts import PLACEHOLDERS
from app.modules.owners.crypto import PanVault
from app.modules.owners.document_service import DocumentService
from app.modules.owners.export import MEDIA_TYPES, ExportFormat
from app.modules.owners.links import DocumentLinks
from app.modules.owners.postsales_ops import router as postsales_ops_router
from app.modules.owners.repository import BookingFilters, CustomerFilters
from app.modules.owners.schemas import (
    ContractDetail,
    ContractGenerate,
    CustomerActionRequest,
    CustomerActionResult,
    CustomerCreate,
    CustomerDetail,
    CustomerListItem,
    CustomerOut,
    CustomerStats,
    CustomerUpdate,
    DetailsOut,
    DetailsUpdate,
    DocType,
    DocumentLink,
    DocumentOut,
    DuesPage,
    KeysetPage,
    OwnerBookingStats,
    PartiesReplace,
    PartyOut,
    TemplateCreate,
    TemplateDetail,
    TemplateInfo,
    TemplateOut,
    TemplateUpdate,
)
from app.modules.owners.service import CustomerService

_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_-]{8,60}$")

router = APIRouter(
    tags=["owners"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}
Reader = require_module_permission("crm", "owners:view")
Editor = require_module_permission("crm", "owners:edit")
DetailsEditor = require_module_permission("crm", "owners:edit", "owners:view_extended")
Contractor = require_module_permission("crm", "owners:contracts")
TemplateManager = require_module_permission("crm", "owners:manage_templates")


# --- dependencies ---------------------------------------------------------------------------


def get_vault(settings: SettingsDep) -> PanVault:
    return PanVault(settings.pan_keys, settings.owners_pan_hash_key.get_secret_value().encode())


def get_storage(settings: SettingsDep) -> FileStorage:
    return document_storage(settings)


VaultDep = Annotated[PanVault, Depends(get_vault)]
StorageDep = Annotated[FileStorage, Depends(get_storage)]


def get_customers(session: SessionDep, vault: VaultDep, settings: SettingsDep) -> CustomerService:
    return CustomerService(
        session,
        vault,
        reveals_per_hour=settings.owners_pan_reveals_per_hour,
        two_person_kyc=settings.kyc_two_person,
        erasure_retention_days=settings.owners_erasure_retention_days,
    )


def get_bookings(session: SessionDep) -> BookingOwnersService:
    return BookingOwnersService(session)


def get_links(settings: SettingsDep) -> DocumentLinks:
    return DocumentLinks(
        settings.jwt_secret.get_secret_value().encode(), settings.document_link_ttl_seconds
    )


def get_documents(
    session: SessionDep,
    storage: StorageDep,
    links: Annotated[DocumentLinks, Depends(get_links)],
) -> DocumentService:
    return DocumentService(session, storage, links)


def get_contracts(
    session: SessionDep, storage: StorageDep, vault: Annotated[PanVault, Depends(get_vault)]
) -> ContractService:
    return ContractService(session, storage, vault)


CustomersDep = Annotated[CustomerService, Depends(get_customers)]
BookingsDep = Annotated[BookingOwnersService, Depends(get_bookings)]
DocumentsDep = Annotated[DocumentService, Depends(get_documents)]
ContractsDep = Annotated[ContractService, Depends(get_contracts)]

Limit = Annotated[int, Query(ge=1, le=100)]
Cursor = Annotated[str | None, Query(max_length=200)]


def customer_filters(
    project_id: Annotated[uuid.UUID | None, Query()] = None,
    tower_id: Annotated[uuid.UUID | None, Query()] = None,
    kyc_status: Annotated[
        list[Literal["pending", "submitted", "verified", "rejected"]] | None, Query()
    ] = None,
    is_nri: Annotated[bool | None, Query()] = None,
    min_units: Annotated[int | None, Query(ge=0, le=100)] = None,
    q: Annotated[str | None, Query(max_length=60)] = None,
    include_archived: Annotated[bool, Query()] = False,
) -> CustomerFilters:
    return CustomerFilters(
        project_id=project_id,
        tower_id=tower_id,
        kyc_status=tuple(kyc_status or ()),
        is_nri=is_nri,
        min_units=min_units,
        q=(q or "").strip() or None,
        include_archived=include_archived,
    )


def booking_filters(
    status: Annotated[list[Literal["booked", "registered", "cancelled"]] | None, Query()] = None,
    tower_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    floor: Annotated[list[int] | None, Query()] = None,
    unit_type_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    kyc_status: Annotated[
        list[Literal["pending", "submitted", "verified", "rejected"]] | None, Query()
    ] = None,
    loan_status: Annotated[
        list[Literal["not_applied", "applied", "sanctioned", "disbursed"]] | None, Query()
    ] = None,
    crm_executive_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    document: Annotated[list[Literal["agreement_signed", "sale_deed"]] | None, Query()] = None,
    customer_id: Annotated[uuid.UUID | None, Query()] = None,
    q: Annotated[str | None, Query(max_length=60)] = None,
    sort: Annotated[str, Query(max_length=30)] = "-booked_on",
) -> BookingFilters:
    return BookingFilters(
        status=tuple(status or ()),
        tower_id=tuple(tower_id or ()),
        floor=tuple(floor or ()),
        unit_type_id=tuple(unit_type_id or ()),
        kyc_status=tuple(kyc_status or ()),
        loan_status=tuple(loan_status or ()),
        crm_executive_id=tuple(crm_executive_id or ()),
        document=tuple(document or ()),
        customer_id=customer_id,
        q=(q or "").strip() or None,
        sort=sort,
    )


CustomerFiltersDep = Annotated[CustomerFilters, Depends(customer_filters)]
BookingFiltersDep = Annotated[BookingFilters, Depends(booking_filters)]


def _attachment(name: str, media_type: str) -> dict[str, str]:
    safe = re.sub(r"[^A-Za-z0-9._ -]", "_", name) or "download"
    return {
        "Content-Disposition": f"attachment; filename=\"{safe}\"; filename*=UTF-8''{quote(name)}",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
        "Content-Type": media_type,
    }


Format = Annotated[ExportFormat, Query(alias="format")]


def _export(stream: Any, name: str, fmt: ExportFormat) -> StreamingResponse:
    return StreamingResponse(stream, headers=_attachment(f"{name}.{fmt}", MEDIA_TYPES[fmt]))


# --- customers: reads -----------------------------------------------------------------------


@router.get("/customers", response_model=KeysetPage[CustomerListItem], dependencies=[Reader])
async def list_customers(
    service: CustomersDep,
    auth: CurrentAuth,
    filters: CustomerFiltersDep,
    cursor: Cursor = None,
    limit: Limit = 20,
) -> KeysetPage[CustomerListItem]:
    """The owner directory. Includes the unit count; the PAN is never in a list."""
    return await service.list_customers(auth, filters, cursor=cursor, limit=limit)


@router.get("/customers/stats", response_model=CustomerStats, dependencies=[Reader])
async def customer_stats(
    service: CustomersDep, auth: CurrentAuth, filters: CustomerFiltersDep
) -> CustomerStats:
    return await service.stats(auth, filters)


@router.get("/customers/export", dependencies=[Reader])
async def export_customers(
    service: CustomersDep,
    auth: CurrentAuth,
    client: ClientDep,
    filters: CustomerFiltersDep,
    fmt: Format = "csv",
) -> StreamingResponse:
    """CSV or XLSX, streamed, at most 50,000 rows, formula cells neutralised, audited."""
    return _export(await service.export(auth, client, filters, fmt), "owners", fmt)


@router.get("/customers/{customer_id}", response_model=CustomerDetail, dependencies=[Reader])
async def get_customer(
    customer_id: uuid.UUID, service: CustomersDep, auth: CurrentAuth
) -> CustomerDetail:
    return await service.detail(auth, customer_id)


# --- customers: writes ----------------------------------------------------------------------


@router.post(
    "/customers",
    response_model=CustomerOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Editor],
    responses=CONFLICT,
)
async def create_customer(
    data: CustomerCreate,
    service: CustomersDep,
    auth: CurrentAuth,
    client: ClientDep,
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    """Create a customer. A retry with the same ``Idempotency-Key`` returns the first result."""
    if idempotency_key is not None and not _IDEMPOTENCY_KEY.match(idempotency_key):
        raise UnprocessableError("Idempotency-Key must be 8 to 60 letters, digits, '-' or '_'.")
    code, body = await service.create(auth, client, data, idempotency_key=idempotency_key)
    return JSONResponse(status_code=code, content=body)


@router.patch(
    "/customers/{customer_id}",
    response_model=CustomerOut,
    dependencies=[Editor],
    responses=CONFLICT,
)
async def update_customer(
    customer_id: uuid.UUID,
    data: CustomerUpdate,
    service: CustomersDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> CustomerOut:
    """Edit. Needs ``version``. Never touches KYC status or the archive state."""
    return await service.update(auth, client, customer_id, data)


@router.post(
    "/customers/{customer_id}/actions",
    response_model=CustomerActionResult,
    dependencies=[Reader],
    responses=CONFLICT,
)
async def customer_action(
    customer_id: uuid.UUID,
    body: CustomerActionRequest,
    service: CustomersDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> CustomerActionResult:
    """submit_kyc, verify_kyc, reject_kyc, archive, restore, reveal_pan (own permission each)."""
    return await service.act(auth, client, customer_id, body)


# --- bookings (owner view) ------------------------------------------------------------------

projects = "/projects/{project_id}"


@router.get(f"{projects}/owner-bookings", dependencies=[Reader])
async def list_owner_bookings(
    project_id: uuid.UUID,
    service: BookingsDep,
    auth: CurrentAuth,
    filters: BookingFiltersDep,
    cursor: Cursor = None,
    limit: Limit = 20,
) -> JSONResponse:
    """Extended fields only with ``owners:view_extended``; filtering or sorting by one is 403."""
    body = await service.list_bookings(auth, project_id, filters, cursor=cursor, limit=limit)
    return JSONResponse(content=body)


@router.get(
    f"{projects}/owner-bookings/stats",
    response_model=OwnerBookingStats,
    response_model_exclude_none=True,  # by_loan_status is absent without the permission
    dependencies=[Reader],
)
async def owner_booking_stats(
    project_id: uuid.UUID, service: BookingsDep, auth: CurrentAuth, filters: BookingFiltersDep
) -> OwnerBookingStats:
    return await service.stats(auth, project_id, filters)


@router.get(f"{projects}/owner-dues", response_model=DuesPage, dependencies=[Reader])
async def owner_dues(
    project_id: uuid.UUID,
    service: BookingsDep,
    auth: CurrentAuth,
    kind: Annotated[Literal["overdue", "due"], Query()] = "overdue",
    q: Annotated[str | None, Query(max_length=60)] = None,
    tower_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    rows: Annotated[Literal[20, 50, 100], Query()] = 20,
) -> DuesPage:
    """Overdue units (unpaid demand invoices past their due date) or due units (still to come),
    one row per unit with what is outstanding and the oldest due date."""
    return await service.dues(
        auth,
        project_id,
        overdue=kind == "overdue",
        q=(q or "").strip() or None,
        tower_ids=tuple(tower_id or ()),
        page=page,
        rows=rows,
    )


@router.get(f"{projects}/owner-bookings/export", dependencies=[Reader])
async def export_owner_bookings(
    project_id: uuid.UUID,
    service: BookingsDep,
    auth: CurrentAuth,
    client: ClientDep,
    filters: BookingFiltersDep,
    fmt: Format = "csv",
) -> StreamingResponse:
    """The same projection as the list: no extended column without the permission."""
    stream = await service.export(auth, client, project_id, filters, fmt)
    return _export(stream, "owner-bookings", fmt)


@router.get(f"{projects}/bookings/{{booking_id}}/owner-details", dependencies=[Reader])
async def owner_details(
    project_id: uuid.UUID, booking_id: uuid.UUID, service: BookingsDep, auth: CurrentAuth
) -> JSONResponse:
    return JSONResponse(content=await service.detail(auth, project_id, booking_id))


@router.put(
    f"{projects}/bookings/{{booking_id}}/parties",
    response_model=list[PartyOut],
    dependencies=[Editor],
    responses=CONFLICT,
)
async def replace_parties(
    project_id: uuid.UUID,
    booking_id: uuid.UUID,
    body: PartiesReplace,
    service: BookingsDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> list[PartyOut]:
    """Replace the whole set of buyers in one call, so the rules are checked together."""
    return await service.replace_parties(auth, client, project_id, booking_id, body)


@router.patch(
    f"{projects}/bookings/{{booking_id}}/details",
    response_model=DetailsOut,
    dependencies=[DetailsEditor],
    responses=CONFLICT,
)
async def update_details(
    project_id: uuid.UUID,
    booking_id: uuid.UUID,
    body: DetailsUpdate,
    service: BookingsDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> DetailsOut:
    """Edit extended details. Needs ``owners:edit``, ``owners:view_extended`` and ``version``."""
    return await service.update_details(auth, client, project_id, booking_id, body)


# --- documents ------------------------------------------------------------------------------


@router.get("/documents", response_model=KeysetPage[DocumentOut], dependencies=[Reader])
async def list_documents(
    service: DocumentsDep,
    auth: CurrentAuth,
    customer_id: Annotated[uuid.UUID | None, Query()] = None,
    booking_id: Annotated[uuid.UUID | None, Query()] = None,
    history: Annotated[bool, Query()] = False,
    cursor: Cursor = None,
    limit: Limit = 50,
) -> KeysetPage[DocumentOut]:
    """Metadata only, newest first. Give ``customer_id`` or ``booking_id``."""
    return await service.list_documents(
        auth,
        customer_id=customer_id,
        booking_id=booking_id,
        history=history,
        cursor=cursor,
        limit=limit,
    )


@router.get("/documents/{document_id}/download", dependencies=[Reader], responses=CONFLICT)
async def download_document(
    document_id: uuid.UUID, service: DocumentsDep, auth: CurrentAuth, client: ClientDep
) -> StreamingResponse:
    doc, stream = await service.download(auth, client, document_id)
    return _file(doc.file_name, doc.content_type, doc.size_bytes, stream)


@router.post(
    "/documents/{document_id}/link",
    response_model=DocumentLink,
    dependencies=[Reader],
    responses=CONFLICT,
)
async def document_link(
    document_id: uuid.UUID, service: DocumentsDep, auth: CurrentAuth, client: ClientDep
) -> DocumentLink:
    """A short-lived signed link to download the file without the bearer token (audited)."""
    return await service.create_link(auth, client, document_id)


# Public on purpose: the signed token is the permission. It names the organization and the
# document, cannot be edited, and expires after DOCUMENT_LINK_TTL_SECONDS.
@router.get("/document-links/{token}", responses=CONFLICT)
async def download_by_link(
    token: Annotated[str, Path(min_length=40, max_length=120, pattern=r"^[A-Za-z0-9_-]+$")],
    service: DocumentsDep,
) -> StreamingResponse:
    doc, stream = await service.download_by_link(token)
    return _file(doc.file_name, doc.content_type, doc.size_bytes, stream)


def _file(name: str, media_type: str, size: int, stream: Any) -> StreamingResponse:
    headers = _attachment(name, media_type)
    headers["Content-Length"] = str(size)
    return StreamingResponse(stream, headers=headers)


@router.post(
    "/documents",
    response_model=DocumentOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Editor],
    responses={413: {"model": ErrorResponse}, 415: {"model": ErrorResponse}},
)
async def upload_document(
    service: DocumentsDep,
    auth: CurrentAuth,
    client: ClientDep,
    file: Annotated[UploadFile, File()],
    doc_type: Annotated[DocType, Form()],
    customer_id: Annotated[uuid.UUID | None, Form()] = None,
    booking_id: Annotated[uuid.UUID | None, Form()] = None,
) -> DocumentOut:
    """One request, at most 10 MB, PDF, PNG or JPEG (checked from the first bytes)."""
    return await service.upload(
        auth, client, file, doc_type=doc_type, customer_id=customer_id, booking_id=booking_id
    )


@router.post(
    "/documents/{document_id}/replace",
    response_model=DocumentOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Editor],
    responses={**CONFLICT, 413: {"model": ErrorResponse}, 415: {"model": ErrorResponse}},
)
async def replace_document(
    document_id: uuid.UUID,
    service: DocumentsDep,
    auth: CurrentAuth,
    client: ClientDep,
    file: Annotated[UploadFile, File()],
) -> DocumentOut:
    return await service.replace(auth, client, document_id, file)


@router.delete(
    "/documents/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Editor],
    responses=CONFLICT,
)
async def delete_document(
    document_id: uuid.UUID, service: DocumentsDep, auth: CurrentAuth, client: ClientDep
) -> Response:
    await service.delete(auth, client, document_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- the files a project keeps for its sales team -------------------------------------------
# Brochures, cost sheets, plans and agreements. They belong to the project, so they are under it and
# follow the Sales permissions rather than the Owners ones.

ProjectFilesReader = require_module_permission("crm", "sales:view")
ProjectFilesEditor = require_module_permission("crm", "sales:edit")


@router.get(
    "/projects/{project_id}/documents",
    response_model=KeysetPage[DocumentOut],
    dependencies=[ProjectFilesReader],
)
async def list_project_documents(
    project_id: uuid.UUID,
    service: DocumentsDep,
    auth: CurrentAuth,
    cursor: Cursor = None,
    limit: Limit = 50,
) -> KeysetPage[DocumentOut]:
    """Metadata only, newest first."""
    return await service.list_project_documents(
        auth, project_id, media=False, cursor=cursor, limit=limit
    )


@router.post(
    "/projects/{project_id}/documents",
    response_model=DocumentOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[ProjectFilesEditor],
    responses={
        404: {"model": ErrorResponse},
        413: {"model": ErrorResponse},
        415: {"model": ErrorResponse},
    },
)
async def upload_project_document(
    project_id: uuid.UUID,
    service: DocumentsDep,
    auth: CurrentAuth,
    client: ClientDep,
    file: Annotated[UploadFile, File()],
    doc_type: Annotated[DocType, Form()],
) -> DocumentOut:
    """One file per request, at most 10 MB, PDF, PNG or JPEG (checked from the first bytes)."""
    return await service.upload_project_document(
        auth, client, project_id, file, doc_type=doc_type, media=False
    )


@router.get(
    "/projects/{project_id}/documents/{document_id}/download",
    dependencies=[ProjectFilesReader],
    responses=CONFLICT,
)
async def download_project_document(
    project_id: uuid.UUID, document_id: uuid.UUID, service: DocumentsDep, auth: CurrentAuth
) -> StreamingResponse:
    doc, stream = await service.download_project_document(
        auth, project_id, document_id, media=False
    )
    return _file(doc.file_name, doc.content_type, doc.size_bytes, stream)


@router.get(
    "/projects/{project_id}/documents/{document_id}/link",
    response_model=FileLinkOut,
    dependencies=[ProjectFilesReader],
    responses=CONFLICT,
)
async def link_project_document(
    project_id: uuid.UUID,
    document_id: uuid.UUID,
    service: DocumentsDep,
    auth: CurrentAuth,
    settings: SettingsDep,
) -> FileLinkOut:
    """A short-lived direct link for a brochure, plan or similar file; ``url`` is null for a
    file that must be streamed from the download route (agreements, the RERA document)."""
    return await service.link_project_document(
        auth, project_id, document_id, media=False, ttl_seconds=settings.file_link_ttl_seconds
    )


@router.delete(
    "/projects/{project_id}/documents/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[ProjectFilesEditor],
)
async def delete_project_document(
    project_id: uuid.UUID,
    document_id: uuid.UUID,
    service: DocumentsDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    await service.delete_project_document(auth, client, project_id, document_id, media=False)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- drawings, site layouts and the parking layout of the Inventory page ----------------------
# The same project files, kept apart from the sales team's: they follow the Inventory permissions.

MediaKind = Literal["drawing", "site_layout", "parking_layout", "media_other"]
MediaReader = require_module_permission("crm", "inventory:view")
MediaEditor = require_module_permission("crm", "inventory:open")


@router.get(
    "/projects/{project_id}/inventory-media",
    response_model=KeysetPage[DocumentOut],
    dependencies=[MediaReader],
)
async def list_inventory_media(
    project_id: uuid.UUID,
    service: DocumentsDep,
    auth: CurrentAuth,
    kind: Annotated[list[MediaKind] | None, Query()] = None,
    unit_id: Annotated[uuid.UUID | None, Query()] = None,
    cursor: Cursor = None,
    limit: Limit = 50,
) -> KeysetPage[DocumentOut]:
    """Newest first. ``kind`` narrows to some types; ``unit_id`` to one flat's drawings."""
    return await service.list_project_documents(
        auth, project_id, media=True, kinds=kind, unit_id=unit_id, cursor=cursor, limit=limit
    )


@router.post(
    "/projects/{project_id}/inventory-media",
    response_model=DocumentOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MediaEditor],
    responses={
        404: {"model": ErrorResponse},
        413: {"model": ErrorResponse},
        415: {"model": ErrorResponse},
    },
)
async def upload_inventory_media(
    project_id: uuid.UUID,
    service: DocumentsDep,
    auth: CurrentAuth,
    client: ClientDep,
    file: Annotated[UploadFile, File()],
    doc_type: Annotated[DocType, Form()],
    unit_id: Annotated[uuid.UUID | None, Form()] = None,
    description: Annotated[str | None, Form()] = None,
) -> DocumentOut:
    """A drawing (of one flat, so ``unit_id`` is required), a site layout, the parking layout or
    another picture (``media_other``, which needs a ``description``)."""
    return await service.upload_project_document(
        auth,
        client,
        project_id,
        file,
        doc_type=doc_type,
        media=True,
        unit_id=unit_id,
        description=description,
    )


@router.get(
    "/projects/{project_id}/inventory-media/{document_id}/download",
    dependencies=[MediaReader],
    responses=CONFLICT,
)
async def download_inventory_media(
    project_id: uuid.UUID, document_id: uuid.UUID, service: DocumentsDep, auth: CurrentAuth
) -> StreamingResponse:
    doc, stream = await service.download_project_document(auth, project_id, document_id, media=True)
    return _file(doc.file_name, doc.content_type, doc.size_bytes, stream)


@router.get(
    "/projects/{project_id}/inventory-media/{document_id}/link",
    response_model=FileLinkOut,
    dependencies=[MediaReader],
    responses=CONFLICT,
)
async def link_inventory_media(
    project_id: uuid.UUID,
    document_id: uuid.UUID,
    service: DocumentsDep,
    auth: CurrentAuth,
    settings: SettingsDep,
) -> FileLinkOut:
    return await service.link_project_document(
        auth, project_id, document_id, media=True, ttl_seconds=settings.file_link_ttl_seconds
    )


@router.delete(
    "/projects/{project_id}/inventory-media/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[MediaEditor],
)
async def delete_inventory_media(
    project_id: uuid.UUID,
    document_id: uuid.UUID,
    service: DocumentsDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    await service.delete_project_document(auth, client, project_id, document_id, media=True)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- contract templates and contracts -------------------------------------------------------


@router.get("/contract-templates", response_model=list[TemplateOut], dependencies=[Reader])
async def list_templates(
    project_id: Annotated[uuid.UUID, Query()],
    service: ContractsDep,
    auth: CurrentAuth,
    all_versions: Annotated[bool, Query()] = False,
) -> list[TemplateOut]:
    return await service.list_templates(auth, project_id, all_versions=all_versions)


@router.get("/contract-templates/placeholders", response_model=TemplateInfo, dependencies=[Reader])
async def template_placeholders() -> TemplateInfo:
    """The fixed list of placeholders a template may use."""
    return TemplateInfo(placeholders=list(PLACEHOLDERS))


@router.get(
    "/contract-templates/{template_id}", response_model=TemplateDetail, dependencies=[Reader]
)
async def get_template(
    template_id: uuid.UUID, service: ContractsDep, auth: CurrentAuth
) -> TemplateDetail:
    return await service.get_template(auth, template_id)


@router.post(
    "/contract-templates",
    response_model=TemplateDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=[TemplateManager],
    responses=CONFLICT,
)
async def create_template(
    data: TemplateCreate, service: ContractsDep, auth: CurrentAuth, client: ClientDep
) -> TemplateDetail:
    """Saving creates the next version and makes it active. Unknown placeholders are a 422."""
    return await service.create_template(auth, client, data)


@router.patch(
    "/contract-templates/{template_id}", response_model=TemplateOut, dependencies=[TemplateManager]
)
async def update_template(
    template_id: uuid.UUID,
    data: TemplateUpdate,
    service: ContractsDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> TemplateOut:
    del data  # the only allowed change is switching a version off
    return await service.deactivate_template(auth, client, template_id)


@router.get(f"{projects}/bookings/{{booking_id}}/contracts", dependencies=[Reader])
async def list_contracts(
    project_id: uuid.UUID, booking_id: uuid.UUID, service: ContractsDep, auth: CurrentAuth
) -> JSONResponse:
    items = await service.list_for_booking(auth, project_id, booking_id)
    return JSONResponse(content=jsonable_encoder(items))


@router.post(
    f"{projects}/bookings/{{booking_id}}/contracts",
    response_model=ContractDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Contractor],
    responses=CONFLICT,
)
async def generate_contract(
    project_id: uuid.UUID,
    booking_id: uuid.UUID,
    body: ContractGenerate,
    service: ContractsDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ContractDetail:
    """Fill the template and store the result. Generating again makes the next generation."""
    return await service.generate(auth, client, project_id, booking_id, body.template_id)


@router.get("/contracts/{contract_id}", response_model=ContractDetail, dependencies=[Reader])
async def get_contract(
    contract_id: uuid.UUID, service: ContractsDep, auth: CurrentAuth
) -> ContractDetail:
    return await service.get(auth, contract_id)


@router.get("/contracts/{contract_id}/document", dependencies=[Reader])
async def contract_document(
    contract_id: uuid.UUID,
    service: ContractsDep,
    auth: CurrentAuth,
    copies: Annotated[int, Query(ge=1, le=5)] = 2,
) -> Response:
    """The printable PDF, made from the stored text, with the number of copies asked for."""
    pdf = await service.pdf(auth, contract_id, copies)
    return Response(
        content=pdf, headers=_attachment(f"contract-{contract_id}.pdf", "application/pdf")
    )


@router.post(
    "/contracts/{contract_id}/signed-copy",
    response_model=DocumentOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Contractor],
    responses={**CONFLICT, 413: {"model": ErrorResponse}, 415: {"model": ErrorResponse}},
)
async def attach_signed_copy(
    contract_id: uuid.UUID,
    service: ContractsDep,
    auth: CurrentAuth,
    client: ClientDep,
    file: Annotated[UploadFile, File()],
) -> DocumentOut:
    """The scan of the signed paper, attached to the latest generation. It is set once."""
    return await service.attach_signed_copy(auth, client, contract_id, file)


# Communication with owners: its own module, served under the same tag.
router.include_router(communications_router)
router.include_router(postsales_ops_router)
router.include_router(postsales_ops_router)
