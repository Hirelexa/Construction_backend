"""HTTP only: RC4.3. Every operation id starts with ``rc43`` and none replaces an earlier one."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse

from app.api.deps import SessionDep
from app.modules.auth.dependencies import ModuleCaller
from app.modules.fpna.contract import Rc4Error, Rc4Match
from app.modules.fpna.rc43 import (
    Rc43Comparison,
    Rc43MatchEdit,
    Rc43MyScope,
    Rc43Recalculation,
    Rc43Scope,
    Rc43ScopeInput,
    Rc43ScopePage,
    Rc43Version,
    Rc43VersionPage,
)
from app.modules.fpna.scope import scoped_gate
from app.modules.fpna.service import Rc4Service
from app.modules.planhub.interface import respond

router = APIRouter(prefix="/projects/{project_id}/fpna", tags=["rc4_3"])
ERR: dict[int | str, dict[str, object]] = {
    c: {"model": Rc4Error, "description": d}
    for c, d in (
        (403, "Forbidden"),
        (404, "Missing or outside scope"),
        (409, "Stale version, wrong state or duplicate"),
        (422, "Validation failed"),
    )
}
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)]


def _service(session: SessionDep) -> Rc4Service:
    return Rc4Service(session)


Service = Annotated[Rc4Service, Depends(_service)]
CLOSED = {
    p: scoped_gate("closed", p)
    for p in (
        "fpna_bank:match",
        "fpna_setup:view",
        "fpna_setup:manage",
        "fpna_forecast:view",
        "fpna_forecast:run",
    )
}
MINE = scoped_gate("rc43MyScope", "fpna_access:view")


def perm(key: str) -> dict[str, str]:
    return {"x-permission": key}


@router.put(
    "/matches/{id}",
    operation_id="rc43UpdateMatch",
    response_model=Rc4Match,
    responses=ERR,
    openapi_extra=perm("fpna_bank:match"),
)
async def rc43_update_match(
    project_id: UUID, id: UUID, body: Rc43MatchEdit, idempotency_key: Key,
    caller: Annotated[ModuleCaller, CLOSED["fpna_bank:match"]], service: Service,
) -> JSONResponse:  # fmt: skip
    return respond(await service.rc43_update_match(caller, project_id, id, body, idempotency_key))


@router.get(
    "/department-scopes",
    operation_id="rc43ListDepartmentScopes",
    response_model=Rc43ScopePage,
    responses=ERR,
    openapi_extra=perm("fpna_setup:view"),
)
async def rc43_list_scopes(
    project_id: UUID, caller: Annotated[ModuleCaller, CLOSED["fpna_setup:view"]], service: Service,
    user_id: UUID | None = None,
) -> Rc43ScopePage:  # fmt: skip
    return await service.rc43_list_scopes(caller, project_id, user_id=user_id)


@router.get(
    "/department-scopes/me",
    operation_id="rc43MyScope",
    response_model=Rc43MyScope,
    responses=ERR,
    openapi_extra=perm("fpna_access:view"),
)
async def rc43_my_scope(
    project_id: UUID, caller: Annotated[ModuleCaller, MINE], service: Service
) -> Rc43MyScope:
    return await service.rc43_my_scope(caller, project_id)


@router.post(
    "/department-scopes",
    operation_id="rc43CreateDepartmentScope",
    status_code=201,
    response_model=Rc43Scope,
    responses=ERR,
    openapi_extra=perm("fpna_setup:manage"),
)
async def rc43_create_scope(
    project_id: UUID, body: Rc43ScopeInput, idempotency_key: Key,
    caller: Annotated[ModuleCaller, CLOSED["fpna_setup:manage"]], service: Service,
) -> JSONResponse:  # fmt: skip
    return respond(await service.rc43_create_scope(caller, project_id, body, idempotency_key))


@router.delete(
    "/department-scopes/{id}",
    operation_id="rc43DeleteDepartmentScope",
    response_model=Rc43Scope,
    responses=ERR,
    openapi_extra=perm("fpna_setup:manage"),
)
async def rc43_delete_scope(
    project_id: UUID, id: UUID, idempotency_key: Key,
    caller: Annotated[ModuleCaller, CLOSED["fpna_setup:manage"]], service: Service,
) -> JSONResponse:  # fmt: skip
    return respond(await service.rc43_delete_scope(caller, project_id, id, idempotency_key))


@router.get(
    "/forecast-versions",
    operation_id="rc43ListForecastVersions",
    response_model=Rc43VersionPage,
    responses=ERR,
    openapi_extra=perm("fpna_forecast:view"),
)
async def rc43_list_versions(
    project_id: UUID, caller: Annotated[ModuleCaller, CLOSED["fpna_forecast:view"]], service: Service,
    kind: Literal["planning", "collections"] = "collections",
    cursor: Annotated[str | None, Query(max_length=300)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Rc43VersionPage:  # fmt: skip
    return await service.rc43_list_forecast_versions(
        caller, project_id, kind=kind, cursor=cursor, limit=limit
    )


@router.get(
    "/forecast-versions/compare",
    operation_id="rc43CompareForecasts",
    response_model=Rc43Comparison,
    responses=ERR,
    openapi_extra=perm("fpna_forecast:view"),
)
async def rc43_compare(
    project_id: UUID, left: UUID, right: UUID,
    caller: Annotated[ModuleCaller, CLOSED["fpna_forecast:view"]], service: Service,
) -> Rc43Comparison:  # fmt: skip
    return await service.rc43_compare_forecasts(caller, project_id, left, right)


@router.get(
    "/forecast-versions/{id}",
    operation_id="rc43GetForecastVersion",
    response_model=Rc43Version,
    responses=ERR,
    openapi_extra=perm("fpna_forecast:view"),
)
async def rc43_get_version(
    project_id: UUID,
    id: UUID,
    caller: Annotated[ModuleCaller, CLOSED["fpna_forecast:view"]],
    service: Service,
) -> Rc43Version:
    return await service.rc43_get_forecast_version(caller, project_id, id)


@router.post(
    "/forecast-versions/{id}/recalculate",
    operation_id="rc43RecalculateForecast",
    status_code=202,
    response_model=Rc43Recalculation,
    responses=ERR,
    openapi_extra=perm("fpna_forecast:run"),
)
async def rc43_recalculate(
    project_id: UUID, id: UUID, idempotency_key: Key,
    caller: Annotated[ModuleCaller, CLOSED["fpna_forecast:run"]], service: Service,
) -> JSONResponse:  # fmt: skip
    return respond(await service.rc43_recalculate_forecast(caller, project_id, id, idempotency_key))
