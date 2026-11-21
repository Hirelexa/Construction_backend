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
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, StreamingResponse

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse, UnprocessableError
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    SettingsDep,
    require_permission,
)
from app.modules.owners.booking_service import BookingOwnersService
from app.modules.owners.contract_service import ContractService
from app.modules.owners.contracts import PLACEHOLDERS
from app.modules.owners.crypto import PanVault
from app.modules.owners.document_service import DocumentService
from app.modules.owners.errors import PayloadTooLargeError
from app.modules.owners.files import MAX_FILE_BYTES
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
    DocumentOut,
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
from app.modules.owners.storage import FileStorage, LocalStorage

_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_-]{8,60}$")
_MULTIPART_SLACK = 64 * 1024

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
Reader = require_permission("owners:view")
Editor = require_permission("owners:edit")
DetailsEditor = require_permission("owners:edit", "owners:view_extended")
Contractor = require_permission("owners:contracts")
TemplateManager = require_permission("owners:manage_templates")


# --- dependencies ---------------------------------------------------------------------------


def get_vault(settings: SettingsDep) -> PanVault:
    return PanVault(settings.pan_keys, settings.owners_pan_hash_key.get_secret_value().encode())


def get_storage(settings: SettingsDep) -> FileStorage:
    return LocalStorage(settings.storage_dir)


VaultDep = Annotated[PanVault, Depends(get_vault)]
StorageDep = Annotated[FileStorage, Depends(get_storage)]


def get_customers(session: SessionDep, vault: VaultDep, settings: SettingsDep) -> CustomerService:
    return CustomerService(
        session,
        vault,
        reveals_per_hour=settings.owners_pan_reveals_per_hour,
        two_person_kyc=settings.kyc_two_person,
    )


def get_bookings(session: SessionDep) -> BookingOwnersService:
    return BookingOwnersService(session)


def get_documents(session: SessionDep, storage: StorageDep) -> DocumentService:
    return DocumentService(session, storage)


def get_contracts(session: SessionDep, storage: StorageDep) -> ContractService:
    return ContractService(session, storage)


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
    unit_type_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    kyc_status: Annotated[
        list[Literal["pending", "submitted", "verified", "rejected"]] | None, Query()
    ] = None,
    loan_status: Annotated[
        list[Literal["not_applied", "applied", "sanctioned", "disbursed"]] | None, Query()
    ] = None,
    customer_id: Annotated[uuid.UUID | None, Query()] = None,
    q: Annotated[str | None, Query(max_length=60)] = None,
    sort: Annotated[str, Query(max_length=30)] = "-booked_on",
) -> BookingFilters:
    return BookingFilters(
        status=tuple(status or ()),
        tower_id=tuple(tower_id or ()),
        unit_type_id=tuple(unit_type_id or ()),
        kyc_status=tuple(kyc_status or ()),
        loan_status=tuple(loan_status or ()),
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


def _reject_oversize(request: Request) -> None:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_FILE_BYTES + _MULTIPART_SLACK:
        raise PayloadTooLargeError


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
) -> StreamingResponse:
    """CSV, streamed, at most 50,000 rows, formula cells neutralised, audited with the row count."""
    stream = await service.export(auth, client, filters)
    return StreamingResponse(stream, headers=_attachment("owners.csv", "text/csv; charset=utf-8"))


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


@router.get(f"{projects}/owner-bookings/export", dependencies=[Reader])
async def export_owner_bookings(
    project_id: uuid.UUID,
    service: BookingsDep,
    auth: CurrentAuth,
    client: ClientDep,
    filters: BookingFiltersDep,
) -> StreamingResponse:
    stream = await service.export(auth, client, project_id, filters)
    return StreamingResponse(
        stream, headers=_attachment("owner-bookings.csv", "text/csv; charset=utf-8")
    )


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


@router.get("/documents", response_model=list[DocumentOut], dependencies=[Reader])
async def list_documents(
    service: DocumentsDep,
    auth: CurrentAuth,
    customer_id: Annotated[uuid.UUID | None, Query()] = None,
    booking_id: Annotated[uuid.UUID | None, Query()] = None,
    history: Annotated[bool, Query()] = False,
) -> list[DocumentOut]:
    """Metadata only. Give ``customer_id`` or ``booking_id``."""
    return await service.list_documents(
        auth, customer_id=customer_id, booking_id=booking_id, history=history
    )


@router.get("/documents/{document_id}/download", dependencies=[Reader], responses=CONFLICT)
async def download_document(
    document_id: uuid.UUID, service: DocumentsDep, auth: CurrentAuth, client: ClientDep
) -> StreamingResponse:
    doc, stream = await service.download(auth, client, document_id)
    headers = _attachment(doc.file_name, doc.content_type)
    headers["Content-Length"] = str(doc.size_bytes)
    return StreamingResponse(stream, headers=headers)


@router.post(
    "/documents",
    response_model=DocumentOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Editor],
    responses={413: {"model": ErrorResponse}, 415: {"model": ErrorResponse}},
)
async def upload_document(
    request: Request,
    service: DocumentsDep,
    auth: CurrentAuth,
    client: ClientDep,
    file: Annotated[UploadFile, File()],
    doc_type: Annotated[DocType, Form()],
    customer_id: Annotated[uuid.UUID | None, Form()] = None,
    booking_id: Annotated[uuid.UUID | None, Form()] = None,
) -> DocumentOut:
    """One request, at most 10 MB, PDF, PNG or JPEG (checked from the first bytes)."""
    _reject_oversize(request)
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
    request: Request,
    service: DocumentsDep,
    auth: CurrentAuth,
    client: ClientDep,
    file: Annotated[UploadFile, File()],
) -> DocumentOut:
    _reject_oversize(request)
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
    request: Request,
    service: ContractsDep,
    auth: CurrentAuth,
    client: ClientDep,
    file: Annotated[UploadFile, File()],
) -> DocumentOut:
    """The scan of the signed paper, attached to the latest generation. It is set once."""
    _reject_oversize(request)
    return await service.attach_signed_copy(auth, client, contract_id, file)
