"""HTTP only: sales plans (RC2). Parameters in, the contract's schemas out; the rules are in
``plan_service``. Every write takes an ``Idempotency-Key`` and, where a version is shown, the
``expected_version`` it was read at."""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from app.api.deps import SessionDep
from app.core import planning_contract as c
from app.modules.auth.dependencies import ModuleCaller, require_module_caller
from app.modules.planhub.interface import STANDARD_ERRORS, Cursor, IdemKey, Limit, respond
from app.modules.sales.plan_service import SalesPlanService

router = APIRouter(
    prefix="/projects/{project_id}", tags=["sales_planning"], responses=STANDARD_ERRORS
)
View = require_module_caller("crm", "sales_planning:view")
Create = require_module_caller("crm", "sales_planning:create")
Edit = require_module_caller("crm", "sales_planning:edit")
Act = require_module_caller("crm", "sales_planning:action")


def _service(session: SessionDep) -> SalesPlanService:
    return SalesPlanService(session)


Service = Annotated[SalesPlanService, Depends(_service)]


@router.get("/sales-plans", response_model=c.PlanPage, operation_id="listSalesPlans")
async def list_sales_plans(
    project_id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, View],
    cursor: Cursor = None,
    limit: Limit = 50,
    date_from: date | None = None,
    date_to: date | None = None,
    status: c.State | None = None,
    scenario_id: uuid.UUID | None = None,
) -> c.PlanPage:
    return await service.list_plans(
        caller,
        project_id,
        cursor=cursor,
        limit=limit,
        date_from=date_from,
        date_to=date_to,
        status=status,
        scenario_id=scenario_id,
    )


@router.post(
    "/sales-plans",
    response_model=c.Plan,
    status_code=201,
    operation_id="createSalesPlan",
)
async def create_sales_plan(
    project_id: uuid.UUID,
    body: c.PlanDraft,
    service: Service,
    caller: Annotated[ModuleCaller, Create],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.create(caller, project_id, body, idempotency_key))


@router.post("/sales-plans/preview", response_model=c.PlanPreview, operation_id="previewSalesPlan")
async def preview_sales_plan(
    project_id: uuid.UUID,
    body: c.PlanDraft,
    service: Service,
    caller: Annotated[ModuleCaller, View],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.preview(caller, project_id, body, idempotency_key))


@router.get("/sales-plans/{plan_id}", response_model=c.Plan, operation_id="getSalesPlan")
async def get_sales_plan(
    project_id: uuid.UUID,
    plan_id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, View],
) -> c.Plan:
    return await service.get(caller, project_id, plan_id)


@router.patch("/sales-plans/{plan_id}", response_model=c.Plan, operation_id="updateSalesPlan")
async def update_sales_plan(
    project_id: uuid.UUID,
    plan_id: uuid.UUID,
    body: c.PlanUpdate,
    service: Service,
    caller: Annotated[ModuleCaller, Edit],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.update(caller, project_id, plan_id, body, idempotency_key))


@router.post("/sales-plans/{plan_id}/actions", response_model=c.Plan, operation_id="actSalesPlan")
async def act_sales_plan(
    project_id: uuid.UUID,
    plan_id: uuid.UUID,
    body: c.PlanAction,
    service: Service,
    caller: Annotated[ModuleCaller, Act],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.act(caller, project_id, plan_id, body, idempotency_key))


@router.get(
    "/sales-plans/{plan_id}/performance",
    response_model=c.PerformancePage,
    operation_id="salesPerformance",
)
async def sales_performance(
    project_id: uuid.UUID,
    plan_id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, View],
    cursor: Cursor = None,
    limit: Limit = 50,
    tower_id: uuid.UUID | None = None,
    month: Annotated[date | None, Query()] = None,
    assignee_id: uuid.UUID | None = None,
    channel_id: uuid.UUID | None = None,
) -> c.PerformancePage:
    return await service.performance(
        caller,
        project_id,
        plan_id,
        cursor=cursor,
        limit=limit,
        tower_id=tower_id,
        month=month,
        assignee_id=assignee_id,
        channel_id=channel_id,
    )
