"""HTTP endpoints for manpower plans, manpower requisitions and worker transfers.

``hrms:manpower_plan`` (HR) plans headcount and decides requests and transfers.
``hrms:manpower_request`` (Site Manager, HR) raises requests and transfers inside its site scope.
"""

import uuid
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import ModuleCaller, require_module_caller
from app.modules.hrms.audit import Audit
from app.modules.hrms.manpower_schemas import (
    CoverageRead,
    DeployedWorker,
    PlanCreate,
    PlanOptions,
    PlanRead,
    PlanStatus,
    PlanUpdate,
    RequisitionCreate,
    RequisitionDecision,
    RequisitionRead,
    RequisitionStatus,
    SiteOption,
    TransferCreate,
    TransferDecision,
    TransferRead,
    TransferStatus,
    TransferTarget,
)
from app.modules.hrms.manpower_service import PLANNER, ManpowerService, today
from app.modules.hrms.scope import site_scope

router = APIRouter(
    prefix="/hrms",
    tags=["hrms-manpower"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)

NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}

PlannerDep = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:manpower_plan")]
RequesterDep = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:manpower_request")]
EitherDep = Annotated[
    ModuleCaller,
    require_module_caller("hrms", "hrms:manpower_plan", "hrms:manpower_request", any_of=True),
]


def get_service(session: SessionDep) -> ManpowerService:
    return ManpowerService(session)


ServiceDep = Annotated[ManpowerService, Depends(get_service)]


# ---- manpower plans -----------------------------------------------------------------------------


@router.get("/manpower-plans", response_model=Page[PlanRead])
async def list_plans(
    caller: EitherDep,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    project_id: uuid.UUID | None = None,
    work_site_id: uuid.UUID | None = None,
    plan_status: PlanStatus | None = None,
) -> Page[PlanRead]:
    items, total = await service.list_plans(
        caller.organization_id,
        await site_scope(session, caller),
        project_id=project_id,
        work_site_id=work_site_id,
        status=plan_status,
        limit=page.limit,
        offset=page.offset,
    )
    return Page[PlanRead](items=items, total=total, limit=page.limit, offset=page.offset)


@router.get("/manpower-plans/coverage", response_model=CoverageRead)
async def plan_coverage(
    caller: EitherDep,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    project_id: uuid.UUID | None = None,
    work_site_id: uuid.UUID | None = None,
    on: date | None = None,
) -> CoverageRead:
    """Planned against deployed (active allocations) and present (today's attendance) per line.
    A Site Manager sees only the lines of their own sites."""
    return await service.coverage(
        caller.organization_id,
        await site_scope(session, caller),
        on=on or today(),
        project_id=project_id,
        work_site_id=work_site_id,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/manpower-plans/projects", response_model=list[SiteOption])
async def plan_projects(
    caller: EitherDep, session: SessionDep, service: ServiceDep
) -> list[SiteOption]:
    """Projects for the plan and request forms: every project for HR, assigned ones otherwise."""
    return await service.plan_projects(caller.organization_id, await site_scope(session, caller))


@router.get("/manpower-plans/options", response_model=PlanOptions, responses=NOT_FOUND)
async def plan_options(
    caller: EitherDep, session: SessionDep, service: ServiceDep, project_id: uuid.UUID
) -> PlanOptions:
    """Sites in the caller's scope, activities and shifts, for the plan and request forms."""
    return await service.plan_options(
        caller.organization_id, await site_scope(session, caller), project_id
    )


@router.post(
    "/manpower-plans",
    response_model=PlanRead,
    status_code=status.HTTP_201_CREATED,
    responses=NOT_FOUND,
)
async def create_plan(
    caller: PlannerDep, session: SessionDep, service: ServiceDep, body: PlanCreate
) -> PlanRead:
    return await service.create_plan(
        caller.organization_id, caller.account_id, body, Audit(session, caller)
    )


@router.patch("/manpower-plans/{plan_id}", response_model=PlanRead, responses=NOT_FOUND)
async def update_plan(
    plan_id: uuid.UUID,
    caller: PlannerDep,
    session: SessionDep,
    service: ServiceDep,
    body: PlanUpdate,
) -> PlanRead:
    return await service.update_plan(caller.organization_id, plan_id, body, Audit(session, caller))


# ---- manpower requisitions ----------------------------------------------------------------------


@router.get("/manpower-requisitions", response_model=Page[RequisitionRead])
async def list_requisitions(
    caller: EitherDep,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    project_id: uuid.UUID | None = None,
    requisition_status: RequisitionStatus | None = None,
) -> Page[RequisitionRead]:
    items, total = await service.list_requisitions(
        caller.organization_id,
        caller.account_id,
        await site_scope(session, caller),
        project_id=project_id,
        status=requisition_status,
        planner=caller.can(PLANNER),
        limit=page.limit,
        offset=page.offset,
    )
    return Page[RequisitionRead](items=items, total=total, limit=page.limit, offset=page.offset)


@router.post(
    "/manpower-requisitions",
    response_model=RequisitionRead,
    status_code=status.HTTP_201_CREATED,
    responses=NOT_FOUND,
)
async def create_requisition(
    caller: RequesterDep, session: SessionDep, service: ServiceDep, body: RequisitionCreate
) -> RequisitionRead:
    return await service.create_requisition(
        caller.organization_id,
        caller.account_id,
        await site_scope(session, caller),
        body,
        Audit(session, caller),
        planner=caller.can(PLANNER),
    )


@router.post(
    "/manpower-requisitions/{requisition_id}/decision",
    response_model=RequisitionRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def decide_requisition(
    requisition_id: uuid.UUID,
    caller: EitherDep,
    session: SessionDep,
    service: ServiceDep,
    body: RequisitionDecision,
) -> RequisitionRead:
    """HR approves, rejects (with a note) or marks fulfilled; the requester or HR may cancel."""
    return await service.decide_requisition(caller, requisition_id, body, Audit(session, caller))


# ---- worker transfers ---------------------------------------------------------------------------


@router.get("/workforce/transfers", response_model=Page[TransferRead])
async def list_transfers(
    caller: EitherDep,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    transfer_status: TransferStatus | None = None,
) -> Page[TransferRead]:
    items, total = await service.list_transfers(
        caller.organization_id,
        caller.account_id,
        await site_scope(session, caller),
        status=transfer_status,
        planner=caller.can(PLANNER),
        limit=page.limit,
        offset=page.offset,
    )
    return Page[TransferRead](items=items, total=total, limit=page.limit, offset=page.offset)


@router.get("/workforce/transfers/deployed", response_model=Page[DeployedWorker])
async def deployed_workers(
    caller: RequesterDep,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    project_id: uuid.UUID | None = None,
) -> Page[DeployedWorker]:
    """The deployed workers inside the caller's scope that a transfer can start from."""
    items, total = await service.deployed_workers(
        caller.organization_id,
        await site_scope(session, caller),
        project_id=project_id,
        limit=page.limit,
        offset=page.offset,
    )
    return Page[DeployedWorker](items=items, total=total, limit=page.limit, offset=page.offset)


@router.get(
    "/workforce/transfers/targets", response_model=list[TransferTarget], responses=NOT_FOUND
)
async def transfer_targets(
    caller: RequesterDep, session: SessionDep, service: ServiceDep, allocation_id: uuid.UUID
) -> list[TransferTarget]:
    """Active work orders of the worker's own contractor, with their project's sites."""
    return await service.transfer_targets(
        caller.organization_id, await site_scope(session, caller), allocation_id
    )


@router.post(
    "/workforce/transfers",
    response_model=TransferRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
)
async def request_transfer(
    caller: RequesterDep, session: SessionDep, service: ServiceDep, body: TransferCreate
) -> TransferRead:
    return await service.request_transfer(
        caller.organization_id,
        caller.account_id,
        await site_scope(session, caller),
        body,
        Audit(session, caller),
        planner=caller.can(PLANNER),
    )


@router.post(
    "/workforce/transfers/{transfer_id}/decision",
    response_model=TransferRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def decide_transfer(
    transfer_id: uuid.UUID,
    caller: EitherDep,
    session: SessionDep,
    service: ServiceDep,
    body: TransferDecision,
) -> TransferRead:
    """HR approves or rejects (with a note); the requester or HR may cancel. Approving ends the
    old allocation and starts the new one in one transaction."""
    return await service.decide_transfer(caller, transfer_id, body, Audit(session, caller))
