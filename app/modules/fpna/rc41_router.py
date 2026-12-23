"""HTTP only: RC4.1, additions to the RC4 contract (lenders, source mappings, source coverage, basis
snapshots, debt evidence, cash state). Every operation id starts with ``rc41`` and none replaces an RC4 one."""

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, Header, Query, UploadFile
from fastapi.responses import JSONResponse

from app.api.deps import SessionDep
from app.core.files import MAX_MULTIPART_BYTES
from app.core.planning_contract import Document
from app.core.storage import document_storage
from app.modules.auth.dependencies import ModuleCaller, SettingsDep
from app.modules.fpna.contract import Rc4Error
from app.modules.fpna.rc41 import (
    Rc41Basis,
    Rc41BasisPage,
    Rc41CashState,
    Rc41FinancialSourcePage,
    Rc41Freshness,
    Rc41LenderInput,
    Rc41LenderPage,
    Rc41LenderPatch,
    Rc41MappingChange,
    Rc41MappingInput,
    Rc41MappingPage,
    Rc41PersonPage,
)
from app.modules.fpna.scope import scoped_gate
from app.modules.fpna.service import Rc4Service
from app.modules.planhub.files import PlanningFiles
from app.modules.planhub.interface import respond

router = APIRouter(prefix="/projects/{project_id}/fpna", tags=["rc4_1"])
GATES = {
    p: scoped_gate("closed", p)
    for p in (
        "fpna_setup:view",
        "fpna_setup:manage",
        "fpna_budget:view",
        "fpna_debt:record",
        "fpna_cash:view",
        "fpna_access:view",
        "fpna_forecast:view",
    )
}
PEOPLE_GATE = scoped_gate("rc41ResolvePeople", "fpna_access:view")
ERR: dict[int | str, dict[str, object]] = {
    c: {"model": Rc4Error, "description": d}
    for c, d in (
        (403, "Forbidden"),
        (404, "Missing or outside scope"),
        (409, "Stale version or conflict"),
        (422, "Validation failed"),
    )
}
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)]


def _service(session: SessionDep) -> Rc4Service:
    return Rc4Service(session)


Service = Annotated[Rc4Service, Depends(_service)]


@router.get(
    "/lenders",
    operation_id="rc41ListLenders",
    response_model=Rc41LenderPage,
    responses=ERR,
    openapi_extra={"x-permission": "fpna_setup:view"},
)
async def rc41_list_lenders(
    project_id: UUID,
    caller: Annotated[ModuleCaller, GATES["fpna_setup:view"]],
    service: Service,
    active: bool | None = None,
    cursor: Annotated[str | None, Query(max_length=300)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Rc41LenderPage:
    return await service.rc41_list_lenders(
        caller, project_id, active=active, cursor=cursor, limit=limit
    )


@router.post(
    "/lenders",
    operation_id="rc41CreateLender",
    status_code=201,
    response_model=None,
    responses=ERR,
    openapi_extra={"x-permission": "fpna_setup:manage"},
)
async def rc41_create_lender(
    project_id: UUID,
    body: Rc41LenderInput,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, GATES["fpna_setup:manage"]],
    service: Service,
) -> JSONResponse:
    return respond(await service.rc41_create_lender(caller, project_id, body, idempotency_key))


@router.patch(
    "/lenders/{id}",
    operation_id="rc41UpdateLender",
    response_model=None,
    responses=ERR,
    openapi_extra={"x-permission": "fpna_setup:manage"},
)
async def rc41_update_lender(
    project_id: UUID,
    id: UUID,
    body: Rc41LenderPatch,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, GATES["fpna_setup:manage"]],
    service: Service,
) -> JSONResponse:
    return respond(await service.rc41_update_lender(caller, project_id, id, body, idempotency_key))


@router.get(
    "/sources",
    operation_id="rc41ListSources",
    response_model=Rc41FinancialSourcePage,
    responses=ERR,
    openapi_extra={"x-permission": "fpna_setup:view"},
)
async def rc41_list_sources(
    project_id: UUID, caller: Annotated[ModuleCaller, GATES["fpna_setup:view"]], service: Service
) -> Rc41FinancialSourcePage:
    return await service.rc41_list_sources(caller, project_id)


@router.get(
    "/source-mappings",
    operation_id="rc41ListMappings",
    response_model=Rc41MappingPage,
    responses=ERR,
    openapi_extra={"x-permission": "fpna_setup:view"},
)
async def rc41_list_mappings(
    project_id: UUID,
    caller: Annotated[ModuleCaller, GATES["fpna_setup:view"]],
    service: Service,
    module: Annotated[str | None, Query(max_length=30)] = None,
    cursor: Annotated[str | None, Query(max_length=300)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Rc41MappingPage:
    return await service.rc41_list_mappings(
        caller, project_id, module=module, cursor=cursor, limit=limit
    )


@router.post(
    "/source-mappings",
    operation_id="rc41CreateMapping",
    status_code=201,
    response_model=None,
    responses=ERR,
    openapi_extra={"x-permission": "fpna_setup:manage"},
)
async def rc41_create_mapping(
    project_id: UUID,
    body: Rc41MappingInput,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, GATES["fpna_setup:manage"]],
    service: Service,
) -> JSONResponse:
    return respond(await service.rc41_create_mapping(caller, project_id, body, idempotency_key))


@router.put(
    "/source-mappings/{id}",
    operation_id="rc41UpdateMapping",
    response_model=None,
    responses=ERR,
    openapi_extra={"x-permission": "fpna_setup:manage"},
)
async def rc41_update_mapping(
    project_id: UUID,
    id: UUID,
    body: Rc41MappingChange,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, GATES["fpna_setup:manage"]],
    service: Service,
) -> JSONResponse:
    return respond(await service.rc41_update_mapping(caller, project_id, id, body, idempotency_key))


@router.delete(
    "/source-mappings/{id}",
    operation_id="rc41DeleteMapping",
    response_model=None,
    responses=ERR,
    openapi_extra={"x-permission": "fpna_setup:manage"},
)
async def rc41_delete_mapping(
    project_id: UUID,
    id: UUID,
    idempotency_key: Key,
    caller: Annotated[ModuleCaller, GATES["fpna_setup:manage"]],
    service: Service,
    expected_version: Annotated[int, Query(ge=1)],
) -> JSONResponse:
    return respond(
        await service.rc41_delete_mapping(caller, project_id, id, expected_version, idempotency_key)
    )


@router.get(
    "/basis-snapshots",
    operation_id="rc41ListBasisSnapshots",
    response_model=Rc41BasisPage,
    responses=ERR,
    openapi_extra={"x-permission": "fpna_budget:view"},
)
async def rc41_list_basis(
    project_id: UUID,
    caller: Annotated[ModuleCaller, GATES["fpna_budget:view"]],
    service: Service,
    method: Literal["seasonal", "sales", "milestone", "history"],
    fiscal_start: date,
) -> Rc41BasisPage:
    return await service.rc41_list_basis(
        caller, project_id, method=method, fiscal_start=fiscal_start
    )


def _files(session: SessionDep, settings: SettingsDep) -> PlanningFiles:
    return PlanningFiles(session, document_storage(settings))


@router.post(
    "/facilities/{id}/evidence",
    operation_id="rc41UploadDebtEvidence",
    status_code=201,
    response_model=Document,
    responses=ERR,
    openapi_extra={"x-permission": "fpna_debt:record"},
)
async def rc41_upload_debt_evidence(
    project_id: UUID,
    id: UUID,
    file: Annotated[UploadFile, File()],
    caller: Annotated[ModuleCaller, GATES["fpna_debt:record"]],
    service: Service,
    files: Annotated[PlanningFiles, Depends(_files)],
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", min_length=8, max_length=128)
    ] = None,
) -> JSONResponse:
    raw = await file.read(MAX_MULTIPART_BYTES + 1)
    return respond(
        await service.rc41_upload_debt_evidence(
            caller, project_id, id, raw, file.filename, idempotency_key, files
        )
    )


@router.get(
    "/cash/{id}/state",
    operation_id="rc41GetCashState",
    response_model=Rc41CashState,
    responses=ERR,
    openapi_extra={"x-permission": "fpna_cash:view"},
)
async def rc41_get_cash_state(
    project_id: UUID,
    id: UUID,
    caller: Annotated[ModuleCaller, GATES["fpna_cash:view"]],
    service: Service,
) -> Rc41CashState:
    return await service.rc41_get_cash_state(caller, project_id, id)


__all__ = ["Rc41Basis", "router"]


@router.get(
    "/people",
    operation_id="rc41ResolvePeople",
    response_model=Rc41PersonPage,
    responses=ERR,
    openapi_extra={"x-permission": "fpna_access:view"},
)
async def rc41_resolve_people(
    project_id: UUID,
    caller: Annotated[ModuleCaller, PEOPLE_GATE],
    service: Service,
    ids: Annotated[list[UUID], Query(min_length=1, max_length=100)],
) -> Rc41PersonPage:
    return await service.rc41_resolve_people(caller, project_id, ids)


@router.get(
    "/forecasts/{id}/freshness",
    operation_id="rc41GetForecastFreshness",
    response_model=Rc41Freshness,
    responses=ERR,
    openapi_extra={"x-permission": "fpna_forecast:view"},
)
async def rc41_get_forecast_freshness(
    project_id: UUID,
    id: UUID,
    caller: Annotated[ModuleCaller, GATES["fpna_forecast:view"]],
    service: Service,
) -> Rc41Freshness:
    return await service.rc41_get_forecast_freshness(caller, project_id, id)
