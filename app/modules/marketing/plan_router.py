"""HTTP only: marketing plans (RC2). The rules are in ``plan_service``."""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from app.api.deps import SessionDep
from app.core import planning_contract as c
from app.modules.auth.dependencies import ModuleCaller, require_module_caller
from app.modules.marketing.plan_service import MarketingPlanService
from app.modules.planhub.interface import STANDARD_ERRORS, Cursor, IdemKey, Limit, respond

router = APIRouter(
    prefix="/projects/{project_id}", tags=["marketing_planning"], responses=STANDARD_ERRORS
)
View = require_module_caller("crm", "marketing_planning:view")
Create = require_module_caller("crm", "marketing_planning:create")
Edit = require_module_caller("crm", "marketing_planning:edit")
Act = require_module_caller("crm", "marketing_planning:action")


def _service(session: SessionDep) -> MarketingPlanService:
    return MarketingPlanService(session)


Service = Annotated[MarketingPlanService, Depends(_service)]


@router.get(
    "/marketing-plans", response_model=c.MarketingPlanPage, operation_id="listMarketingPlans"
)
async def list_marketing_plans(
    project_id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, View],
    cursor: Cursor = None,
    limit: Limit = 50,
    sales_plan_id: uuid.UUID | None = None,
    month: date | None = None,
    status: c.State | None = None,
) -> c.MarketingPlanPage:
    return await service.list_plans(
        caller,
        project_id,
        cursor=cursor,
        limit=limit,
        sales_plan_id=sales_plan_id,
        month=month,
        status=status,
    )


@router.post(
    "/marketing-plans",
    response_model=c.MarketingPlan,
    status_code=201,
    operation_id="createMarketingPlan",
)
async def create_marketing_plan(
    project_id: uuid.UUID,
    body: c.MarketingDraft,
    service: Service,
    caller: Annotated[ModuleCaller, Create],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.create(caller, project_id, body, idempotency_key))


@router.post("/marketing-plans/preview", response_model=c.Funnel, operation_id="previewMarketing")
async def preview_marketing(
    project_id: uuid.UUID,
    body: c.MarketingDraft,
    service: Service,
    caller: Annotated[ModuleCaller, View],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.preview(caller, project_id, body, idempotency_key))


@router.get(
    "/marketing-plans/{id}", response_model=c.MarketingPlan, operation_id="getMarketingPlan"
)
async def get_marketing_plan(
    project_id: uuid.UUID,
    id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, View],
) -> c.MarketingPlan:
    return await service.get(caller, project_id, id)


@router.patch(
    "/marketing-plans/{id}", response_model=c.MarketingPlan, operation_id="updateMarketingPlan"
)
async def update_marketing_plan(
    project_id: uuid.UUID,
    id: uuid.UUID,
    body: c.MarketingUpdate,
    service: Service,
    caller: Annotated[ModuleCaller, Edit],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.update(caller, project_id, id, body, idempotency_key))


@router.post(
    "/marketing-plans/{id}/actions",
    response_model=c.MarketingPlan,
    operation_id="actMarketingPlan",
)
async def act_marketing_plan(
    project_id: uuid.UUID,
    id: uuid.UUID,
    body: c.PlanAction,
    service: Service,
    caller: Annotated[ModuleCaller, Act],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.act(caller, project_id, id, body, idempotency_key))


@router.get(
    "/marketing-plans/{id}/performance",
    response_model=c.MarketingResultPage,
    operation_id="marketingPerformance",
)
async def marketing_performance(
    project_id: uuid.UUID,
    id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, View],
    cursor: Cursor = None,
    limit: Limit = 50,
    date_from: date | None = None,
    date_to: date | None = None,
    channel_id: uuid.UUID | None = None,
) -> c.MarketingResultPage:
    return await service.performance(
        caller,
        project_id,
        id,
        cursor=cursor,
        limit=limit,
        date_from=date_from,
        date_to=date_to,
        channel_id=channel_id,
    )
