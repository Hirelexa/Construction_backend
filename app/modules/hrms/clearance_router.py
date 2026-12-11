"""HTTP endpoints for safety clearances, QR gate passes and daily zone safety checklists.

HR sees every project; a site manager sees the projects and sites they are assigned to
(``site_scope``); a contractor login reads its own workers' passes and clearances.
"""

import uuid
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import ModuleCaller, require_module_caller
from app.modules.hrms.audit import Audit
from app.modules.hrms.clearance_schemas import (
    ChecklistCreate,
    ChecklistRead,
    ChecklistStatus,
    ClearancePage,
    ClearanceRead,
    ClearanceUpdate,
    GatePassCreate,
    GatePassRead,
    GatePassRevoke,
    GatePassStatus,
)
from app.modules.hrms.clearance_service import ClearanceService
from app.modules.hrms.contractor_workspace_service import require_contractors
from app.modules.hrms.scope import SiteScope, contractor_scope, site_scope

router = APIRouter(
    prefix="/hrms",
    tags=["hrms-safety-clearance"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)

NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}

CLEARANCE = "hrms:clearance_manage"
# A contractor login is limited to its own firm's workers, wherever they are deployed.
EVERY_PROJECT = SiteScope(None)
Reader = Annotated[
    ModuleCaller,
    require_module_caller(
        "hrms", CLEARANCE, "hrms:view", "hrms:worker_verify", "hrms:safety", any_of=True
    ),
]
Manager = Annotated[ModuleCaller, require_module_caller("hrms", CLEARANCE)]
ChecklistReader = Annotated[
    ModuleCaller, require_module_caller("hrms", CLEARANCE, "hrms:safety", "hrms:view", any_of=True)
]
ChecklistWriter = Annotated[
    ModuleCaller, require_module_caller("hrms", CLEARANCE, "hrms:safety", any_of=True)
]
Contractor = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:worker_submit")]


def get_service(session: SessionDep) -> ClearanceService:
    return ClearanceService(session)


ServiceDep = Annotated[ClearanceService, Depends(get_service)]


# ---- clearances ---------------------------------------------------------------------------------


@router.get("/workforce/clearances", response_model=ClearancePage)
async def readiness_matrix(
    caller: Reader,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    project_id: uuid.UUID | None = None,
    contractor_id: uuid.UUID | None = None,
    only_warnings: bool = False,
    q: Annotated[str | None, Query(max_length=60)] = None,
) -> ClearancePage:
    """Every worker deployed today with their readiness: the site's readiness matrix."""
    return await service.readiness_matrix(
        caller.organization_id,
        await site_scope(session, caller),
        project_id=project_id,
        contractor_id=contractor_id,
        contractors=None,
        only_warnings=only_warnings,
        limit=page.limit,
        offset=page.offset,
        search=q,
    )


@router.get(
    "/workforce/workers/{worker_id}/clearance", response_model=ClearanceRead, responses=NOT_FOUND
)
async def get_clearance(
    worker_id: uuid.UUID,
    caller: Reader,
    session: SessionDep,
    service: ServiceDep,
    project_id: uuid.UUID | None = None,
) -> ClearanceRead:
    """Documents, induction, medical fitness and PPE in one answer. Without ``project_id`` it is
    the project the worker is deployed on today."""
    return await service.clearance(
        caller.organization_id,
        worker_id,
        project_id,
        await site_scope(session, caller),
        await contractor_scope(session, caller),
    )


@router.put(
    "/workforce/workers/{worker_id}/clearance", response_model=ClearanceRead, responses=NOT_FOUND
)
async def put_clearance(
    worker_id: uuid.UUID,
    caller: Manager,
    session: SessionDep,
    service: ServiceDep,
    body: ClearanceUpdate,
) -> ClearanceRead:
    return await service.update_clearance(
        caller.organization_id,
        worker_id,
        body,
        await site_scope(session, caller),
        caller.account_id,
        Audit(session, caller),
    )


# ---- gate passes --------------------------------------------------------------------------------


@router.get("/workforce/gate-passes", response_model=Page[GatePassRead])
async def list_gate_passes(
    caller: Reader,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    project_id: uuid.UUID | None = None,
    worker_id: uuid.UUID | None = None,
    contractor_id: uuid.UUID | None = None,
    pass_status: GatePassStatus | None = None,
    q: Annotated[str | None, Query(max_length=60)] = None,
) -> Page[GatePassRead]:
    items, total = await service.list_passes(
        caller.organization_id,
        await site_scope(session, caller),
        contractors=await contractor_scope(session, caller),
        project_id=project_id,
        worker_id=worker_id,
        contractor_id=contractor_id,
        status=pass_status,
        limit=page.limit,
        offset=page.offset,
        search=q,
    )
    return Page[GatePassRead](items=items, total=total, limit=page.limit, offset=page.offset)


@router.post(
    "/workforce/gate-passes",
    response_model=GatePassRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
)
async def issue_gate_pass(
    caller: Manager, session: SessionDep, service: ServiceDep, body: GatePassCreate
) -> GatePassRead:
    """Issue a QR gate pass. Missing clearances come back as ``warnings``; they do not block."""
    return await service.issue_pass(
        caller.organization_id,
        body,
        await site_scope(session, caller),
        caller.account_id,
        Audit(session, caller),
    )


@router.get(
    "/workforce/gate-passes/scan/{qr_token}", response_model=GatePassRead, responses=NOT_FOUND
)
async def scan_gate_pass(
    qr_token: str, caller: Reader, session: SessionDep, service: ServiceDep
) -> GatePassRead:
    """What the gate sees when it scans a pass: who it is, whether it is valid, and any warnings."""
    return await service.scan(caller.organization_id, qr_token, await site_scope(session, caller))


@router.get("/workforce/gate-passes/{pass_id}", response_model=GatePassRead, responses=NOT_FOUND)
async def get_gate_pass(
    pass_id: uuid.UUID, caller: Reader, session: SessionDep, service: ServiceDep
) -> GatePassRead:
    return await service.get_pass(
        caller.organization_id, pass_id, await site_scope(session, caller)
    )


@router.post(
    "/workforce/gate-passes/{pass_id}/revoke",
    response_model=GatePassRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def revoke_gate_pass(
    pass_id: uuid.UUID,
    caller: Manager,
    session: SessionDep,
    service: ServiceDep,
    body: GatePassRevoke,
) -> GatePassRead:
    return await service.revoke_pass(
        caller.organization_id,
        pass_id,
        body.reason,
        await site_scope(session, caller),
        caller.account_id,
        Audit(session, caller),
    )


# ---- the contractor's read-only view ------------------------------------------------------------


@router.get("/contractor/gate-passes", response_model=Page[GatePassRead])
async def contractor_gate_passes(
    caller: Contractor,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    project_id: uuid.UUID | None = None,
    pass_status: GatePassStatus | None = None,
    q: Annotated[str | None, Query(max_length=60)] = None,
) -> Page[GatePassRead]:
    mine = require_contractors(await contractor_scope(session, caller))
    items, total = await service.list_passes(
        caller.organization_id,
        EVERY_PROJECT,  # the contractor scope is their own firm
        contractors=mine,
        project_id=project_id,
        worker_id=None,
        contractor_id=None,
        status=pass_status,
        limit=page.limit,
        offset=page.offset,
        search=q,
    )
    return Page[GatePassRead](items=items, total=total, limit=page.limit, offset=page.offset)


@router.get("/contractor/clearances", response_model=ClearancePage)
async def contractor_clearances(
    caller: Contractor,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    project_id: uuid.UUID | None = None,
    q: Annotated[str | None, Query(max_length=60)] = None,
) -> ClearancePage:
    """Which of the contractor's deployed workers are cleared, and what each one still needs."""
    mine = require_contractors(await contractor_scope(session, caller))
    return await service.readiness_matrix(
        caller.organization_id,
        EVERY_PROJECT,  # the contractor scope is their own firm
        project_id=project_id,
        contractor_id=None,
        contractors=mine,
        only_warnings=False,
        limit=page.limit,
        offset=page.offset,
        search=q,
    )


# ---- zone safety checklists ---------------------------------------------------------------------


@router.get("/safety/checklists", response_model=Page[ChecklistRead])
async def list_checklists(
    caller: ChecklistReader,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    project_id: uuid.UUID | None = None,
    work_site_id: uuid.UUID | None = None,
    overall_status: ChecklistStatus | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> Page[ChecklistRead]:
    items, total = await service.list_checklists(
        caller.organization_id,
        await site_scope(session, caller),
        project_id=project_id,
        work_site_id=work_site_id,
        overall_status=overall_status,
        date_from=date_from,
        date_to=date_to,
        limit=page.limit,
        offset=page.offset,
    )
    return Page[ChecklistRead](items=items, total=total, limit=page.limit, offset=page.offset)


@router.post(
    "/safety/checklists",
    response_model=ChecklistRead,
    status_code=status.HTTP_201_CREATED,
    responses=NOT_FOUND,
)
async def create_checklist(
    caller: ChecklistWriter, session: SessionDep, service: ServiceDep, body: ChecklistCreate
) -> ChecklistRead:
    return await service.create_checklist(
        caller.organization_id,
        body,
        await site_scope(session, caller),
        caller.account_id,
        Audit(session, caller),
    )
