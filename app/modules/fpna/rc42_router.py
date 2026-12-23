"""HTTP only: RC4.2, transfers of money between two projects of one organization. Every operation id
starts with ``rc42``; the project in the path is the source project (a transfer is also readable from its
destination project)."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse

from app.api.deps import SessionDep
from app.modules.auth.dependencies import ModuleCaller
from app.modules.fpna.contract import Rc4Decision, Rc4Error
from app.modules.fpna.rc42 import (
    Rc42Comparison,
    Rc42History,
    Rc42Preview,
    Rc42Reconcile,
    Rc42Reconciled,
    Rc42Record,
    Rc42Reverse,
    Rc42Transfer,
    Rc42TransferInput,
    Rc42TransferPage,
)
from app.modules.fpna.scope import scoped_gate
from app.modules.fpna.service import Rc4Service
from app.modules.planhub.interface import respond

router = APIRouter(prefix="/projects/{project_id}/fpna", tags=["rc4_2"])
GATES = {
    p: scoped_gate("closed", p)
    for p in (
        "fpna_fundtransfer:view",
        "fpna_fundtransfer:create",
        "fpna_fundtransfer:act",
        "fpna_fundtransfer:record",
        "fpna_fundtransfer:reverse",
        "fpna_forecast:view",
    )
}
ERR: dict[int | str, dict[str, object]] = {
    c: {"model": Rc4Error, "description": d}
    for c, d in (
        (403, "Forbidden"),
        (404, "Missing or outside scope"),
        (409, "Stale version, closed period or duplicate"),
        (422, "Validation failed"),
    )
}
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)]


def _service(session: SessionDep) -> Rc4Service:
    return Rc4Service(session)


Service = Annotated[Rc4Service, Depends(_service)]


def perm(key: str) -> dict[str, str]:
    return {"x-permission": key}


@router.get(
    "/transfers",
    operation_id="rc42ListTransfers",
    response_model=Rc42TransferPage,
    responses=ERR,
    openapi_extra=perm("fpna_fundtransfer:view"),
)
async def rc42_list_transfers(
    project_id: UUID,
    caller: Annotated[ModuleCaller, GATES["fpna_fundtransfer:view"]],
    service: Service,
    direction: Literal["outgoing", "incoming", "all"] = "all",
    status: Annotated[str | None, Query(max_length=12)] = None,
    cursor: Annotated[str | None, Query(max_length=300)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Rc42TransferPage:
    return await service.rc42_list_transfers(
        caller, project_id, direction=direction, status=status, cursor=cursor, limit=limit
    )


@router.post(
    "/transfers",
    operation_id="rc42CreateTransfer",
    status_code=201,
    response_model=Rc42Transfer,
    responses=ERR,
    openapi_extra=perm("fpna_fundtransfer:create"),
)
async def rc42_create_transfer(
    project_id: UUID,
    body: Rc42TransferInput,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, GATES["fpna_fundtransfer:create"]],
    service: Service,
) -> JSONResponse:
    return respond(await service.rc42_create_transfer(caller, project_id, body, idempotency_key))


@router.post(
    "/transfers/preview",
    operation_id="rc42PreviewTransfer",
    response_model=Rc42Preview,
    responses=ERR,
    openapi_extra=perm("fpna_fundtransfer:create"),
)
async def rc42_preview_transfer(
    project_id: UUID,
    body: Rc42TransferInput,
    caller: Annotated[ModuleCaller, GATES["fpna_fundtransfer:create"]],
    service: Service,
) -> Rc42Preview:
    return await service.rc42_preview_transfer(caller, project_id, body)


@router.get(
    "/transfers/{id}",
    operation_id="rc42GetTransfer",
    response_model=Rc42Transfer,
    responses=ERR,
    openapi_extra=perm("fpna_fundtransfer:view"),
)
async def rc42_get_transfer(
    project_id: UUID,
    id: UUID,
    caller: Annotated[ModuleCaller, GATES["fpna_fundtransfer:view"]],
    service: Service,
) -> Rc42Transfer:
    return await service.rc42_get_transfer(caller, project_id, id)


@router.post(
    "/transfers/{id}/actions",
    operation_id="rc42ActTransfer",
    response_model=Rc42Transfer,
    responses=ERR,
    openapi_extra=perm("fpna_fundtransfer:view"),
)
async def rc42_act_transfer(
    project_id: UUID,
    id: UUID,
    body: Rc4Decision,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, GATES["fpna_fundtransfer:view"]],
    service: Service,
) -> JSONResponse:
    return respond(await service.rc42_act_transfer(caller, project_id, id, body, idempotency_key))


@router.post(
    "/transfers/{id}/record",
    operation_id="rc42RecordTransfer",
    response_model=Rc42Transfer,
    responses=ERR,
    openapi_extra=perm("fpna_fundtransfer:record"),
)
async def rc42_record_transfer(
    project_id: UUID,
    id: UUID,
    body: Rc42Record,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, GATES["fpna_fundtransfer:record"]],
    service: Service,
) -> JSONResponse:
    return respond(
        await service.rc42_record_transfer(caller, project_id, id, body, idempotency_key)
    )


@router.post(
    "/transfers/{id}/reconcile",
    operation_id="rc42ReconcileTransfer",
    status_code=201,
    response_model=Rc42Reconciled,
    responses=ERR,
    openapi_extra=perm("fpna_fundtransfer:view"),
)
async def rc42_reconcile_transfer(
    project_id: UUID,
    id: UUID,
    body: Rc42Reconcile,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, GATES["fpna_fundtransfer:view"]],
    service: Service,
) -> JSONResponse:
    return respond(
        await service.rc42_reconcile_transfer(caller, project_id, id, body, idempotency_key)
    )


@router.post(
    "/transfers/{id}/reverse",
    operation_id="rc42ReverseTransfer",
    response_model=Rc42Transfer,
    responses=ERR,
    openapi_extra=perm("fpna_fundtransfer:reverse"),
)
async def rc42_reverse_transfer(
    project_id: UUID,
    id: UUID,
    body: Rc42Reverse,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, GATES["fpna_fundtransfer:reverse"]],
    service: Service,
) -> JSONResponse:
    return respond(
        await service.rc42_reverse_transfer(caller, project_id, id, body, idempotency_key)
    )


@router.get(
    "/transfers/{id}/history",
    operation_id="rc42TransferHistory",
    response_model=Rc42History,
    responses=ERR,
    openapi_extra=perm("fpna_fundtransfer:view"),
)
async def rc42_transfer_history(
    project_id: UUID,
    id: UUID,
    caller: Annotated[ModuleCaller, GATES["fpna_fundtransfer:view"]],
    service: Service,
) -> Rc42History:
    return await service.rc42_transfer_history(caller, project_id, id)


@router.get(
    "/forecast-comparison",
    operation_id="rc42CompareForecast",
    response_model=Rc42Comparison,
    responses=ERR,
    openapi_extra=perm("fpna_forecast:view"),
)
async def rc42_compare_forecast(
    project_id: UUID,
    forecast_id: UUID,
    caller: Annotated[ModuleCaller, GATES["fpna_forecast:view"]],
    service: Service,
) -> Rc42Comparison:
    return await service.rc42_compare_forecast(caller, project_id, forecast_id)
