"""HTTP only: RC3 additions to sales plans (allocations, excluded flats, revision history)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from app.api.deps import SessionDep
from app.modules.auth.dependencies import ModuleCaller, require_module_caller
from app.modules.planhub.interface import STANDARD_ERRORS, Cursor, IdemKey, Limit, respond
from app.modules.sales.plan_rc3 import (
    AllocationSet,
    ExclusionSet,
    PlanAllocations,
    PlanExclusions,
    PlanExtras,
    RevisionHistory,
)
from app.modules.sales.plan_service import SalesPlanService

router = APIRouter(prefix="/projects/{project_id}", tags=["rc3"], responses=STANDARD_ERRORS)
View = require_module_caller("crm", "sales_planning:view")
Edit = require_module_caller("crm", "sales_planning:edit")


def _extras(session: SessionDep) -> PlanExtras:
    return PlanExtras(SalesPlanService(session))


Extras = Annotated[PlanExtras, Depends(_extras)]


@router.get(
    "/sales-plans/{plan_id}/allocations",
    response_model=PlanAllocations,
    operation_id="getPlanAllocations",
)
async def get_allocations(
    project_id: uuid.UUID,
    plan_id: uuid.UUID,
    service: Extras,
    caller: Annotated[ModuleCaller, View],
) -> PlanAllocations:
    return await service.allocations(caller, project_id, plan_id)


@router.put(
    "/sales-plans/{plan_id}/allocations",
    response_model=PlanAllocations,
    operation_id="setPlanAllocations",
)
async def set_allocations(
    project_id: uuid.UUID,
    plan_id: uuid.UUID,
    body: AllocationSet,
    service: Extras,
    caller: Annotated[ModuleCaller, Edit],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(
        await service.set_allocations(caller, project_id, plan_id, body, idempotency_key)
    )


@router.get(
    "/sales-plans/{plan_id}/inventory-exclusions",
    response_model=PlanExclusions,
    operation_id="getPlanExclusions",
)
async def get_exclusions(
    project_id: uuid.UUID,
    plan_id: uuid.UUID,
    service: Extras,
    caller: Annotated[ModuleCaller, View],
) -> PlanExclusions:
    return await service.exclusions(caller, project_id, plan_id)


@router.put(
    "/sales-plans/{plan_id}/inventory-exclusions",
    response_model=PlanExclusions,
    operation_id="setPlanExclusions",
)
async def set_exclusions(
    project_id: uuid.UUID,
    plan_id: uuid.UUID,
    body: ExclusionSet,
    service: Extras,
    caller: Annotated[ModuleCaller, Edit],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.set_exclusions(caller, project_id, plan_id, body, idempotency_key))


@router.get(
    "/sales-plans/{plan_id}/revisions",
    response_model=RevisionHistory,
    operation_id="listPlanRevisions",
)
async def list_revisions(
    project_id: uuid.UUID,
    plan_id: uuid.UUID,
    service: Extras,
    caller: Annotated[ModuleCaller, View],
    cursor: Cursor = None,
    limit: Limit = 50,
) -> RevisionHistory:
    return await service.revisions(caller, project_id, plan_id, cursor=cursor, limit=limit)
