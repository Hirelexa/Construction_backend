"""Planning & Commercial HTTP routes."""

import uuid
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import CurrentAuth, require_permission
from app.modules.planning import schemas as s
from app.modules.planning.catalogue import REGISTERS, Register
from app.modules.planning.service import PlanningService

router = APIRouter(
    prefix="/projects",
    tags=["planning-commercial"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
Manager = require_permission("roles:manage")
Search = Annotated[str | None, Query(max_length=100)]
StatusFilter = Annotated[str | None, Query(alias="status", max_length=30)]


def get_service(session: SessionDep) -> PlanningService:
    return PlanningService(session)


ServiceDep = Annotated[PlanningService, Depends(get_service)]


def _add_register_routes(reg: Register) -> None:
    out = reg.data_out
    base = f"/{{project_id}}/{reg.path}"
    conflict: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}

    async def list_rows(
        project_id: uuid.UUID,
        page: PageQuery,
        service: ServiceDep,
        auth: CurrentAuth,
        q: Search = None,
        status_filter: StatusFilter = None,
        budget_version_id: uuid.UUID | None = None,
        parent_id: uuid.UUID | None = None,
        wbs_package_id: uuid.UUID | None = None,
        mapped: bool | None = None,
    ) -> Page[Any]:
        rows, total = await service.list(
            reg,
            auth.organization.id,
            project_id,
            text=q,
            status=status_filter,
            filters={
                "budget_version_id": budget_version_id,
                "parent_id": parent_id,
                "wbs_package_id": wbs_package_id,
                "mapped": mapped,
            },
            limit=page.limit,
            offset=page.offset,
        )
        return Page[Any](
            items=[
                out.model_validate(await service.output(reg, auth.organization.id, project_id, row))
                for row in rows
            ],
            total=total,
            limit=page.limit,
            offset=page.offset,
        )

    async def add_row(
        project_id: uuid.UUID, data: s.Strict, service: ServiceDep, auth: CurrentAuth
    ) -> Any:
        row = await service.create(reg, auth.organization.id, project_id, data)
        return out.model_validate(await service.output(reg, auth.organization.id, project_id, row))

    async def replace_row(
        project_id: uuid.UUID,
        row_id: uuid.UUID,
        data: s.Strict,
        service: ServiceDep,
        auth: CurrentAuth,
    ) -> Any:
        row = await service.replace(reg, auth.organization.id, project_id, row_id, data)
        return out.model_validate(await service.output(reg, auth.organization.id, project_id, row))

    async def remove_row(
        project_id: uuid.UUID, row_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
    ) -> Response:
        await service.delete(reg, auth.organization.id, project_id, row_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    add_row.__annotations__["data"] = reg.data_in
    replace_row.__annotations__["data"] = reg.data_in
    page_of_rows = cast(Any, Page)[out]
    router.add_api_route(
        base,
        list_rows,
        methods=["GET"],
        response_model=page_of_rows,
        dependencies=[Manager],
        responses=conflict,
    )
    router.add_api_route(
        base,
        add_row,
        methods=["POST"],
        response_model=out,
        status_code=status.HTTP_201_CREATED,
        dependencies=[Manager],
        responses=conflict,
    )
    router.add_api_route(
        base + "/{row_id}",
        replace_row,
        methods=["PUT"],
        response_model=out,
        dependencies=[Manager],
        responses=conflict,
    )
    router.add_api_route(
        base + "/{row_id}",
        remove_row,
        methods=["DELETE"],
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[Manager],
        responses=conflict,
    )


@router.get(
    "/{project_id}/planning-summary",
    response_model=s.PlanningSummary,
    dependencies=[Manager],
)
async def get_planning_summary(
    project_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> s.PlanningSummary:
    return await service.summary(auth.organization.id, project_id)


@router.get(
    "/{project_id}/feasibility-scenarios/defaults",
    response_model=s.FeasibilityDefaults,
    dependencies=[Manager],
)
async def get_feasibility_defaults(
    project_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> s.FeasibilityDefaults:
    return await service.feasibility_defaults(auth.organization.id, project_id)


@router.post(
    "/{project_id}/cost-codes/seed-standard",
    response_model=s.SeedResult,
    dependencies=[Manager],
    responses={409: {"model": ErrorResponse}},
)
async def seed_standard_cost_codes(
    project_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> s.SeedResult:
    return await service.seed_cost_codes(auth.organization.id, project_id)


@router.post(
    "/{project_id}/budget-versions/{version_id}/seed-standard",
    response_model=s.SeedResult,
    dependencies=[Manager],
    responses={409: {"model": ErrorResponse}},
)
async def seed_standard_budget_lines(
    project_id: uuid.UUID,
    version_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> s.SeedResult:
    return await service.seed_budget_lines(auth.organization.id, project_id, version_id)


@router.post(
    "/{project_id}/schedule-baselines",
    response_model=s.ScheduleBaselineOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses={409: {"model": ErrorResponse}},
)
async def create_schedule_baseline(
    project_id: uuid.UUID,
    data: s.ScheduleBaselineCreate,
    service: ServiceDep,
    auth: CurrentAuth,
) -> s.ScheduleBaselineOut:
    row = await service.create_baseline(auth.organization.id, project_id, data)
    return s.ScheduleBaselineOut.model_validate(row)


@router.get(
    "/{project_id}/schedule-baselines",
    response_model=list[s.ScheduleBaselineOut],
    dependencies=[Manager],
)
async def list_schedule_baselines(
    project_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> list[s.ScheduleBaselineOut]:
    rows = await service.list_baselines(auth.organization.id, project_id)
    return [s.ScheduleBaselineOut.model_validate(row) for row in rows]


@router.post(
    "/{project_id}/schedule-baselines/{baseline_id}/submit",
    response_model=s.ScheduleBaselineOut,
    dependencies=[Manager],
    responses={409: {"model": ErrorResponse}},
)
async def submit_schedule_baseline(
    project_id: uuid.UUID,
    baseline_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> s.ScheduleBaselineOut:
    row = await service.submit_baseline(auth.organization.id, project_id, baseline_id)
    return s.ScheduleBaselineOut.model_validate(row)


@router.post(
    "/{project_id}/schedule-baselines/{baseline_id}/approve",
    response_model=s.ScheduleBaselineOut,
    dependencies=[Manager],
    responses={409: {"model": ErrorResponse}},
)
async def approve_schedule_baseline(
    project_id: uuid.UUID,
    baseline_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> s.ScheduleBaselineOut:
    row = await service.approve_baseline(
        auth.organization.id, project_id, baseline_id, auth.user.id
    )
    return s.ScheduleBaselineOut.model_validate(row)


@router.post(
    "/{project_id}/inventory-batches/{batch_id}/validate",
    response_model=s.InventoryBatchOut,
    dependencies=[Manager],
)
async def validate_inventory_batch(
    project_id: uuid.UUID,
    batch_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> s.InventoryBatchOut:
    row = await service.validate_inventory_batch(auth.organization.id, project_id, batch_id)
    reg = next(item for item in REGISTERS if item.path == "inventory-batches")
    return s.InventoryBatchOut.model_validate(
        await service.output(reg, auth.organization.id, project_id, row)
    )


@router.post(
    "/{project_id}/mortgages/{mortgage_id}/release",
    response_model=s.MortgageOut,
    dependencies=[Manager],
    responses={409: {"model": ErrorResponse}},
)
async def release_mortgage(
    project_id: uuid.UUID,
    mortgage_id: uuid.UUID,
    data: s.MortgageReleaseIn,
    service: ServiceDep,
    auth: CurrentAuth,
) -> s.MortgageOut:
    row = await service.release_mortgage(auth.organization.id, project_id, mortgage_id, data)
    reg = next(item for item in REGISTERS if item.path == "mortgages")
    return s.MortgageOut.model_validate(
        await service.output(reg, auth.organization.id, project_id, row)
    )


for _register in REGISTERS:
    _add_register_routes(_register)
