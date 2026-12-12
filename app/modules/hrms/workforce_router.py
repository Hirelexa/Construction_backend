"""HTTP endpoints for the contract workforce: trades, workers, work orders, rates, allocations."""

import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, UploadFile, status
from fastapi.responses import StreamingResponse

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse, NotFoundError
from app.core.files import FileStorage, content_disposition
from app.core.pagination import Page, PageQuery
from app.core.storage import document_storage
from app.modules.auth.dependencies import ModuleCaller, SettingsDep, require_module_caller
from app.modules.hrms.audit import Audit
from app.modules.hrms.scope import contractor_scope, site_scope
from app.modules.hrms.sealed import FieldVault
from app.modules.hrms.worker_document_files import WorkerDocumentFiles
from app.modules.hrms.workforce_models import ContractorWorker
from app.modules.hrms.workforce_schemas import (
    AllocationCreate,
    AllocationEnd,
    AllocationRead,
    AllocationUpdate,
    ContractorOptionRead,
    ContractorUserRead,
    DocumentCreate,
    DocumentDecision,
    DocumentRead,
    InboxCounts,
    RateCreate,
    RateRead,
    RateUpdate,
    TradeCreate,
    TradeRead,
    TradeUpdate,
    WorkerCreate,
    WorkerRead,
    WorkerReason,
    WorkerStatus,
    WorkerUpdate,
    WorkOrderCreate,
    WorkOrderRead,
    WorkOrderStatus,
    WorkOrderUpdate,
)
from app.modules.hrms.workforce_service import WorkforceService

router = APIRouter(
    prefix="/hrms/workforce",
    tags=["hrms-workforce"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)

NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}

# Anyone who works with workers, orders or allocations may read the lists.
READERS = (
    "hrms:view",
    "hrms:worker_initiate",
    "hrms:worker_submit",
    "hrms:worker_verify",
    "hrms:allocation_manage",
    "hrms:attendance_record",
    "hrms:attendance_audit",
)
Reader = require_module_caller("hrms", *READERS, any_of=True)
Manager = require_module_caller("hrms", "hrms:manage")
Initiator = require_module_caller("hrms", "hrms:worker_initiate", "hrms:worker_submit", any_of=True)
Verifier = require_module_caller("hrms", "hrms:worker_verify")
Allocator = require_module_caller("hrms", "hrms:allocation_manage")
RateReader = require_module_caller("hrms", "hrms:wage_rate_view")
RateWriter = require_module_caller("hrms", "hrms:wage_manage")

ReaderDep = Annotated[ModuleCaller, Reader]
ManagerDep = Annotated[ModuleCaller, Manager]
InitiatorDep = Annotated[ModuleCaller, Initiator]
VerifierDep = Annotated[ModuleCaller, Verifier]
AllocatorDep = Annotated[ModuleCaller, Allocator]
RateReaderDep = Annotated[ModuleCaller, RateReader]
RateWriterDep = Annotated[ModuleCaller, RateWriter]


def get_service(session: SessionDep, settings: SettingsDep) -> WorkforceService:
    vault = FieldVault(settings.pan_keys, settings.owners_pan_hash_key.get_secret_value().encode())
    return WorkforceService(session, vault)


ServiceDep = Annotated[WorkforceService, Depends(get_service)]


async def _worker_reads(
    service: WorkforceService, org: uuid.UUID, rows: Sequence[ContractorWorker]
) -> list[WorkerRead]:
    compliance = await service.compliance(org, [r.id for r in rows])
    return [
        WorkerRead.model_validate(r).model_copy(update={"compliance_status": compliance[r.id]})
        for r in rows
    ]


async def _worker_read(
    service: WorkforceService, org: uuid.UUID, row: ContractorWorker
) -> WorkerRead:
    return (await _worker_reads(service, org, [row]))[0]


def _order_read(row: Any, allocated: int) -> WorkOrderRead:
    return WorkOrderRead.model_validate(row).model_copy(
        update={
            "allocated": allocated,
            "balance": max(row.authorised_manpower - allocated, 0),
        }
    )


# ---- trades -------------------------------------------------------------------------------------


@router.get("/trades", response_model=Page[TradeRead])
async def list_trades(caller: ReaderDep, service: ServiceDep, page: PageQuery) -> Page[TradeRead]:
    rows, total = await service.list_trades(
        caller.organization_id, limit=page.limit, offset=page.offset
    )
    return Page[TradeRead](
        items=[TradeRead.model_validate(r) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/contractors", response_model=Page[ContractorOptionRead])
async def list_contractor_options(
    caller: ReaderDep,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    contractor_status: str | None = None,
) -> Page[ContractorOptionRead]:
    rows, total = await service.list_contractor_options(
        caller.organization_id,
        contractor_ids=await contractor_scope(session, caller),
        contractor_status=contractor_status,
        limit=page.limit,
        offset=page.offset,
    )
    return Page[ContractorOptionRead](
        items=[ContractorOptionRead.model_validate(r) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "/trades", response_model=TradeRead, status_code=status.HTTP_201_CREATED, responses=CONFLICT
)
async def create_trade(
    caller: ManagerDep, session: SessionDep, service: ServiceDep, body: TradeCreate
) -> TradeRead:
    row = await service.create_trade(caller.organization_id, body, Audit(session, caller))
    return TradeRead.model_validate(row)


@router.patch("/trades/{trade_id}", response_model=TradeRead, responses=NOT_FOUND)
async def update_trade(
    trade_id: uuid.UUID,
    caller: ManagerDep,
    session: SessionDep,
    service: ServiceDep,
    body: TradeUpdate,
) -> TradeRead:
    row = await service.update_trade(caller.organization_id, trade_id, body, Audit(session, caller))
    return TradeRead.model_validate(row)


# ---- workers ------------------------------------------------------------------------------------


@router.post(
    "/workers",
    response_model=WorkerRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
)
async def create_worker(
    caller: InitiatorDep, session: SessionDep, service: ServiceDep, body: WorkerCreate
) -> WorkerRead:
    by_contractor = not caller.can("hrms:worker_initiate")
    row = await service.create_worker(
        caller.organization_id,
        caller.account_id,
        body,
        Audit(session, caller),
        by_contractor=by_contractor,
    )
    return await _worker_read(service, caller.organization_id, row)


@router.get("/workers", response_model=Page[WorkerRead])
async def list_workers(
    caller: ReaderDep,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    contractor_id: uuid.UUID | None = None,
    worker_status: WorkerStatus | None = None,
    q: str | None = None,
) -> Page[WorkerRead]:
    rows, total = await service.list_workers(
        caller.organization_id,
        contractor_id=contractor_id,
        contractor_ids=await contractor_scope(session, caller),
        status=worker_status,
        search=q,
        limit=page.limit,
        offset=page.offset,
    )
    return Page[WorkerRead](
        items=await _worker_reads(service, caller.organization_id, rows),
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/workers/{worker_id}", response_model=WorkerRead, responses=NOT_FOUND)
async def get_worker(
    worker_id: uuid.UUID, caller: ReaderDep, session: SessionDep, service: ServiceDep
) -> WorkerRead:
    row = await service.get_worker(caller.organization_id, worker_id)
    contractors = await contractor_scope(session, caller)
    if contractors is not None and row.contractor_id not in contractors:
        raise NotFoundError("Worker not found.")
    return await _worker_read(service, caller.organization_id, row)


@router.patch(
    "/workers/{worker_id}", response_model=WorkerRead, responses={**NOT_FOUND, **CONFLICT}
)
async def update_worker(
    worker_id: uuid.UUID,
    caller: InitiatorDep,
    session: SessionDep,
    service: ServiceDep,
    body: WorkerUpdate,
) -> WorkerRead:
    row = await service.update_worker(
        caller.organization_id,
        worker_id,
        body,
        Audit(session, caller),
        contractors=await contractor_scope(session, caller),
    )
    return await _worker_read(service, caller.organization_id, row)


def _transition(action: str, summary: str) -> None:
    async def endpoint(
        worker_id: uuid.UUID,
        caller: VerifierDep,
        session: SessionDep,
        service: ServiceDep,
        body: WorkerReason,
    ) -> WorkerRead:
        row = await service.worker_transition(
            caller.organization_id, worker_id, action, body.reason, Audit(session, caller)
        )
        return await _worker_read(service, caller.organization_id, row)

    endpoint.__name__ = f"{action}_worker"
    router.post(
        f"/workers/{{worker_id}}/{action}",
        response_model=WorkerRead,
        responses={**NOT_FOUND, **CONFLICT},
        summary=summary,
    )(endpoint)


for _action, _summary in (
    ("block", "Block a worker"),
    ("deactivate", "Deactivate a worker"),
    ("reactivate", "Reactivate a worker"),
    ("demobilise", "Demobilise a worker"),
):
    _transition(_action, _summary)


@router.post(
    "/workers/{worker_id}/verify",
    response_model=WorkerRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def verify_worker(
    worker_id: uuid.UUID, caller: VerifierDep, session: SessionDep, service: ServiceDep
) -> WorkerRead:
    row = await service.decide_worker(
        caller.organization_id,
        worker_id,
        caller.account_id,
        Audit(session, caller),
        approve=True,
    )
    return await _worker_read(service, caller.organization_id, row)


@router.post(
    "/workers/{worker_id}/reject",
    response_model=WorkerRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def reject_worker(
    worker_id: uuid.UUID, caller: VerifierDep, session: SessionDep, service: ServiceDep
) -> WorkerRead:
    row = await service.decide_worker(
        caller.organization_id,
        worker_id,
        caller.account_id,
        Audit(session, caller),
        approve=False,
    )
    return await _worker_read(service, caller.organization_id, row)


@router.get(
    "/workers/{worker_id}/documents", response_model=list[DocumentRead], responses=NOT_FOUND
)
async def list_worker_documents(
    worker_id: uuid.UUID, caller: ReaderDep, session: SessionDep, service: ServiceDep
) -> list[DocumentRead]:
    rows = await service.list_documents(
        caller.organization_id, worker_id, contractors=await contractor_scope(session, caller)
    )
    today = datetime.now(UTC).date()
    return [
        DocumentRead.model_validate(r).model_copy(
            update={"expired": r.expiry_date is not None and r.expiry_date < today}
        )
        for r in rows
    ]


@router.post(
    "/workers/{worker_id}/documents",
    response_model=DocumentRead,
    status_code=status.HTTP_201_CREATED,
    responses=NOT_FOUND,
)
async def add_worker_document(
    worker_id: uuid.UUID,
    caller: InitiatorDep,
    session: SessionDep,
    service: ServiceDep,
    body: DocumentCreate,
) -> DocumentRead:
    row = await service.add_document(
        caller.organization_id,
        worker_id,
        body,
        Audit(session, caller),
        contractors=await contractor_scope(session, caller),
    )
    return DocumentRead.model_validate(row)


@router.post(
    "/workers/{worker_id}/documents/{document_id}/decision",
    response_model=DocumentRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def decide_worker_document(
    worker_id: uuid.UUID,
    document_id: uuid.UUID,
    caller: VerifierDep,
    session: SessionDep,
    service: ServiceDep,
    body: DocumentDecision,
) -> DocumentRead:
    row = await service.decide_document(
        caller.organization_id,
        worker_id,
        document_id,
        caller.account_id,
        approve=body.approve,
        audit=Audit(session, caller),
    )
    return DocumentRead.model_validate(row)


@router.get("/workers/{worker_id}/allocation", response_model=AllocationRead, responses=NOT_FOUND)
async def worker_allocation(
    worker_id: uuid.UUID,
    caller: ReaderDep,
    session: SessionDep,
    service: ServiceDep,
    on: date | None = None,
) -> AllocationRead:
    row = await service.allocation_of_worker(
        caller.organization_id, worker_id, on or datetime.now(UTC).date()
    )
    (await site_scope(session, caller)).require(row.project_id, row.work_site_id)
    return AllocationRead.model_validate(row)


@router.get(
    "/contractors/{contractor_id}/users",
    response_model=list[ContractorUserRead],
    responses=NOT_FOUND,
)
async def list_contractor_users(
    contractor_id: uuid.UUID, caller: ManagerDep, service: ServiceDep
) -> list[ContractorUserRead]:
    rows = await service.list_contractor_users(caller.organization_id, contractor_id)
    return [ContractorUserRead(**r) for r in rows]


@router.delete(
    "/contractors/{contractor_id}/users/{account_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=NOT_FOUND,
)
async def remove_contractor_user(
    contractor_id: uuid.UUID,
    account_id: uuid.UUID,
    caller: ManagerDep,
    session: SessionDep,
    service: ServiceDep,
) -> None:
    await service.revoke_contractor_user(
        caller.organization_id, contractor_id, account_id, Audit(session, caller)
    )


@router.get("/inbox-counts", response_model=InboxCounts)
async def inbox_counts(caller: ReaderDep, service: ServiceDep) -> InboxCounts:
    return await service.inbox_counts(
        caller.organization_id,
        workers=caller.can("hrms:worker_verify"),
        muster=caller.can("hrms:muster_verify"),
        overtime=caller.can("hrms:attendance_audit"),
        invoices=caller.can("hrms:invoice_verify_records"),
    )


# ---- work orders and rates ----------------------------------------------------------------------


@router.post(
    "/work-orders",
    response_model=WorkOrderRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
)
async def create_work_order(
    caller: ManagerDep, session: SessionDep, service: ServiceDep, body: WorkOrderCreate
) -> WorkOrderRead:
    row = await service.create_work_order(caller.organization_id, body, Audit(session, caller))
    return _order_read(row, 0)


@router.get("/work-orders", response_model=Page[WorkOrderRead])
async def list_work_orders(
    caller: ReaderDep,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    contractor_id: uuid.UUID | None = None,
    order_status: WorkOrderStatus | None = None,
) -> Page[WorkOrderRead]:
    scope = await site_scope(session, caller)
    rows, counts, total = await service.list_work_orders(
        caller.organization_id,
        contractor_id=contractor_id,
        project_ids=scope.project_ids(),
        status=order_status,
        limit=page.limit,
        offset=page.offset,
    )
    items = [_order_read(r, counts.get(r.id, 0)) for r in rows]
    return Page[WorkOrderRead](items=items, total=total, limit=page.limit, offset=page.offset)


@router.get("/work-orders/{work_order_id}", response_model=WorkOrderRead, responses=NOT_FOUND)
async def get_work_order(
    work_order_id: uuid.UUID, caller: ReaderDep, session: SessionDep, service: ServiceDep
) -> WorkOrderRead:
    row = await service.get_work_order(caller.organization_id, work_order_id)
    (await site_scope(session, caller)).require(row.project_id)
    allocated = await service.repo.active_allocation_count(caller.organization_id, row.id)
    return _order_read(row, allocated)


@router.patch(
    "/work-orders/{work_order_id}",
    response_model=WorkOrderRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def update_work_order(
    work_order_id: uuid.UUID,
    caller: ManagerDep,
    session: SessionDep,
    service: ServiceDep,
    body: WorkOrderUpdate,
) -> WorkOrderRead:
    row = await service.update_work_order(
        caller.organization_id, work_order_id, body, Audit(session, caller)
    )
    allocated = await service.repo.active_allocation_count(caller.organization_id, row.id)
    return _order_read(row, allocated)


@router.post(
    "/work-orders/{work_order_id}/activate",
    response_model=WorkOrderRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def activate_work_order(
    work_order_id: uuid.UUID, caller: ManagerDep, session: SessionDep, service: ServiceDep
) -> WorkOrderRead:
    row = await service.activate_work_order(
        caller.organization_id, work_order_id, Audit(session, caller)
    )
    return _order_read(
        row, await service.repo.active_allocation_count(caller.organization_id, row.id)
    )


@router.post(
    "/work-orders/{work_order_id}/close",
    response_model=WorkOrderRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def close_work_order(
    work_order_id: uuid.UUID, caller: ManagerDep, session: SessionDep, service: ServiceDep
) -> WorkOrderRead:
    row = await service.close_work_order(
        caller.organization_id, work_order_id, Audit(session, caller)
    )
    return _order_read(
        row, await service.repo.active_allocation_count(caller.organization_id, row.id)
    )


@router.get(
    "/work-orders/{work_order_id}/rates", response_model=Page[RateRead], responses=NOT_FOUND
)
async def list_rates(
    work_order_id: uuid.UUID, caller: RateReaderDep, service: ServiceDep, page: PageQuery
) -> Page[RateRead]:
    rows, total = await service.list_rates(
        caller.organization_id, work_order_id, limit=page.limit, offset=page.offset
    )
    return Page[RateRead](
        items=[RateRead.model_validate(r) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "/work-orders/{work_order_id}/rates",
    response_model=RateRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
)
async def add_rate(
    work_order_id: uuid.UUID,
    caller: RateWriterDep,
    session: SessionDep,
    service: ServiceDep,
    body: RateCreate,
) -> RateRead:
    row = await service.add_rate(
        caller.organization_id, work_order_id, body, Audit(session, caller)
    )
    return RateRead.model_validate(row)


@router.patch(
    "/work-orders/{work_order_id}/rates/{rate_id}",
    response_model=RateRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def update_rate(
    work_order_id: uuid.UUID,
    rate_id: uuid.UUID,
    caller: RateWriterDep,
    session: SessionDep,
    service: ServiceDep,
    body: RateUpdate,
) -> RateRead:
    row = await service.update_rate(
        caller.organization_id, work_order_id, rate_id, body, Audit(session, caller)
    )
    return RateRead.model_validate(row)


# ---- allocations --------------------------------------------------------------------------------


@router.post(
    "/allocations",
    response_model=AllocationRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
)
async def allocate_worker(
    caller: AllocatorDep, session: SessionDep, service: ServiceDep, body: AllocationCreate
) -> AllocationRead:
    work_order = await service.get_work_order(caller.organization_id, body.work_order_id)
    (await site_scope(session, caller)).require(work_order.project_id, body.work_site_id)
    row, _ = await service.allocate(
        caller.organization_id,
        body,
        Audit(session, caller),
        can_override=caller.can("hrms:manage"),
    )
    return AllocationRead.model_validate(row)


@router.get("/allocations", response_model=Page[AllocationRead])
async def list_allocations(
    caller: ReaderDep,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    work_order_id: uuid.UUID | None = None,
    worker_id: uuid.UUID | None = None,
) -> Page[AllocationRead]:
    scope = await site_scope(session, caller)
    rows, total = await service.list_allocations(
        caller.organization_id,
        work_order_id=work_order_id,
        worker_id=worker_id,
        project_ids=scope.project_ids(),
        limit=page.limit,
        offset=page.offset,
    )
    return Page[AllocationRead](
        items=[AllocationRead.model_validate(r) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "/allocations/{allocation_id}/end",
    response_model=AllocationRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def end_allocation(
    allocation_id: uuid.UUID,
    caller: AllocatorDep,
    session: SessionDep,
    service: ServiceDep,
    body: AllocationEnd,
) -> AllocationRead:
    row = await service.end_allocation(
        caller.organization_id,
        allocation_id,
        body.end_date,
        Audit(session, caller),
        scope=await site_scope(session, caller),
    )
    return AllocationRead.model_validate(row)


@router.patch(
    "/allocations/{allocation_id}",
    response_model=AllocationRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def update_allocation(
    allocation_id: uuid.UUID,
    caller: AllocatorDep,
    session: SessionDep,
    service: ServiceDep,
    body: AllocationUpdate,
) -> AllocationRead:
    row = await service.update_allocation_defaults(
        caller.organization_id,
        allocation_id,
        body,
        Audit(session, caller),
        scope=await site_scope(session, caller),
    )
    return AllocationRead.model_validate(row)


def get_document_files(session: SessionDep, settings: SettingsDep) -> WorkerDocumentFiles:
    storage: FileStorage = document_storage(settings)
    return WorkerDocumentFiles(session, storage)


FilesDep = Annotated[WorkerDocumentFiles, Depends(get_document_files)]


@router.post(
    "/workers/{worker_id}/documents/{document_id}/file",
    response_model=DocumentRead,
    responses={**NOT_FOUND, 413: {"model": ErrorResponse}, 415: {"model": ErrorResponse}},
)
async def upload_worker_document_file(
    worker_id: uuid.UUID,
    document_id: uuid.UUID,
    caller: InitiatorDep,
    session: SessionDep,
    files: FilesDep,
    file: Annotated[UploadFile, File()],
) -> DocumentRead:
    """Attach the scanned document (PDF, PNG or JPEG, up to 10 MB). HR verifies it again."""
    row = await files.attach(
        caller.organization_id,
        worker_id,
        document_id,
        file,
        Audit(session, caller),
        contractors=await contractor_scope(session, caller),
    )
    return DocumentRead.model_validate(row)


@router.delete(
    "/workers/{worker_id}/documents/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={**NOT_FOUND, **CONFLICT},
)
async def delete_rejected_worker_document(
    worker_id: uuid.UUID,
    document_id: uuid.UUID,
    caller: VerifierDep,
    session: SessionDep,
    files: FilesDep,
) -> None:
    """Delete a document HR rejected (and its file). Verified and pending documents stay."""
    await files.remove_rejected(
        caller.organization_id, worker_id, document_id, Audit(session, caller)
    )


@router.get(
    "/workers/{worker_id}/documents/{document_id}/file",
    response_class=StreamingResponse,
    responses=NOT_FOUND,
)
async def download_worker_document_file(
    worker_id: uuid.UUID,
    document_id: uuid.UUID,
    caller: ReaderDep,
    session: SessionDep,
    files: FilesDep,
) -> StreamingResponse:
    opened = await files.open(
        caller.organization_id,
        worker_id,
        document_id,
        await contractor_scope(session, caller),
    )
    return StreamingResponse(
        opened.chunks,
        media_type=opened.content_type,
        headers={
            "Content-Disposition": content_disposition("attachment", opened.name),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )
