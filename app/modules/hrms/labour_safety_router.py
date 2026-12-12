"""HTTP endpoints for HRMS contract labour and safety compliance."""

import uuid
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse, ForbiddenError
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    ModuleCaller,
    SettingsDep,
    record_audit,
    require_module_caller,
    require_module_permission,
)
from app.modules.hrms.contractor_portal_router import contractor_router
from app.modules.hrms.labour_safety_schemas import (
    ContractorCreate,
    ContractorRead,
    ContractorStatus,
    ContractorUpdate,
    DeploymentCreate,
    DeploymentRead,
    DeploymentStatus,
    DeploymentUpdate,
    HrmsSummary,
    IncidentStatus,
    MusterRollCreate,
    MusterRollRead,
    PermitCreate,
    PermitRead,
    PermitStatus,
    PermitUpdate,
    RevealRequest,
    RevealResponse,
    SafetyIncidentCreate,
    SafetyIncidentRead,
    SafetyIncidentUpdate,
    ToolboxTalkCreate,
    ToolboxTalkRead,
)
from app.modules.hrms.labour_safety_service import HrmsService
from app.modules.hrms.me_router import me_router
from app.modules.hrms.ops_router import ops_router
from app.modules.hrms.scope import site_scope
from app.modules.hrms.sealed import FieldVault

router = APIRouter(
    prefix="/hrms",
    tags=["hrms"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)

Viewer = require_module_permission("hrms", "hrms:view")
LabourWriter = require_module_permission("hrms", "hrms:labour")
SafetyWriter = require_module_permission("hrms", "hrms:safety")
SafetyViewerCaller = require_module_caller("hrms", "hrms:view", "hrms:safety_site", any_of=True)
SafetyWriterCaller = require_module_caller("hrms", "hrms:safety", "hrms:safety_site", any_of=True)
NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}


async def _scoped_safety_project(
    service: HrmsService,
    caller: ModuleCaller,
    project_id: uuid.UUID | None,
    *,
    full_perm: str,
) -> tuple[uuid.UUID | None, set[uuid.UUID] | None]:
    if caller.can(full_perm):
        return project_id, None
    s = await site_scope(service.session, caller)
    scoped = s.project_ids()
    if scoped is None:
        return project_id, None
    if project_id is not None:
        if project_id not in scoped:
            raise ForbiddenError("Project is outside your site scope.")
        return project_id, scoped
    return None, scoped


def get_vault(settings: SettingsDep) -> FieldVault:
    return FieldVault(settings.pan_keys, settings.owners_pan_hash_key.get_secret_value().encode())


VaultDep = Annotated[FieldVault, Depends(get_vault)]


def get_service(session: SessionDep, vault: VaultDep) -> HrmsService:
    return HrmsService(session, vault)


ServiceDep = Annotated[HrmsService, Depends(get_service)]


def _page[Model, Out](
    rows: Any, total: int, limit: int, offset: int, schema: type[Out]
) -> Page[Out]:
    return Page[Out](
        items=[schema.model_validate(r) for r in rows],  # type: ignore[attr-defined]
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/summary", response_model=HrmsSummary, dependencies=[Viewer])
async def get_summary(
    service: ServiceDep,
    auth: CurrentAuth,
    project_id: uuid.UUID | None = None,
) -> HrmsSummary:
    return await service.summary(auth.organization.id, project_id=project_id)


# --- Contract labour ----------------------------------------------------------------------------


@router.post(
    "/labour/contractors",
    response_model=ContractorRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[LabourWriter],
    responses={409: {"model": ErrorResponse}},
)
async def create_contractor(
    data: ContractorCreate, service: ServiceDep, auth: CurrentAuth
) -> ContractorRead:
    return ContractorRead.model_validate(
        await service.create_contractor(auth.organization.id, data)
    )


@router.get("/labour/contractors", response_model=Page[ContractorRead], dependencies=[Viewer])
async def list_contractors(
    page: PageQuery,
    service: ServiceDep,
    auth: CurrentAuth,
    contractor_status: Annotated[ContractorStatus | None, Query(alias="status")] = None,
) -> Page[ContractorRead]:
    rows, total = await service.list_contractors(
        auth.organization.id, status=contractor_status, limit=page.limit, offset=page.offset
    )
    return _page(rows, total, page.limit, page.offset, ContractorRead)


@router.patch(
    "/labour/contractors/{contractor_id}",
    response_model=ContractorRead,
    dependencies=[LabourWriter],
    responses={**NOT_FOUND, 409: {"model": ErrorResponse}},
)
async def update_contractor(
    contractor_id: uuid.UUID, data: ContractorUpdate, service: ServiceDep, auth: CurrentAuth
) -> ContractorRead:
    return ContractorRead.model_validate(
        await service.update_contractor(auth.organization.id, contractor_id, data)
    )


Revealer = require_module_permission("hrms", "hrms:sensitive_reveal")


@router.post(
    "/labour/contractors/{contractor_id}/reveal",
    response_model=RevealResponse,
    dependencies=[Revealer],
    responses=NOT_FOUND,
)
async def reveal_contractor_field(
    contractor_id: uuid.UUID,
    data: RevealRequest,
    service: ServiceDep,
    auth: CurrentAuth,
    session: SessionDep,
    client: ClientDep,
) -> RevealResponse:
    """Show a contractor's PAN or bank account number. Every reveal is written to the audit log
    (the value itself never is)."""
    value = await service.reveal_contractor_field(auth.organization.id, contractor_id, data.field)
    await record_audit(
        session,
        auth,
        client,
        category="HRMS",
        action="Contractor sensitive field revealed",
        detail=data.field,
        target_type="contractor",
        target_id=contractor_id,
    )
    await session.commit()
    return RevealResponse(field=data.field, value=value)


@router.post(
    "/labour/deployments",
    response_model=DeploymentRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[LabourWriter],
    responses=NOT_FOUND,
)
async def create_deployment(
    data: DeploymentCreate, service: ServiceDep, auth: CurrentAuth
) -> DeploymentRead:
    return DeploymentRead.model_validate(
        await service.create_deployment(auth.organization.id, data)
    )


@router.get("/labour/deployments", response_model=Page[DeploymentRead], dependencies=[Viewer])
async def list_deployments(
    page: PageQuery,
    service: ServiceDep,
    auth: CurrentAuth,
    project_id: uuid.UUID | None = None,
    deployment_status: Annotated[DeploymentStatus | None, Query(alias="status")] = None,
) -> Page[DeploymentRead]:
    rows, total = await service.list_deployments(
        auth.organization.id,
        project_id=project_id,
        status=deployment_status,
        limit=page.limit,
        offset=page.offset,
    )
    return _page(rows, total, page.limit, page.offset, DeploymentRead)


@router.patch(
    "/labour/deployments/{deployment_id}",
    response_model=DeploymentRead,
    dependencies=[LabourWriter],
    responses=NOT_FOUND,
)
async def update_deployment(
    deployment_id: uuid.UUID, data: DeploymentUpdate, service: ServiceDep, auth: CurrentAuth
) -> DeploymentRead:
    return DeploymentRead.model_validate(
        await service.update_deployment(auth.organization.id, deployment_id, data)
    )


@router.post(
    "/labour/muster-rolls",
    response_model=MusterRollRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[LabourWriter],
    responses={**NOT_FOUND, 409: {"model": ErrorResponse}},
)
async def create_muster_roll(
    data: MusterRollCreate, service: ServiceDep, auth: CurrentAuth
) -> MusterRollRead:
    return MusterRollRead.model_validate(
        await service.create_muster_roll(auth.organization.id, auth.user.id, data)
    )


@router.get("/labour/muster-rolls", response_model=Page[MusterRollRead], dependencies=[Viewer])
async def list_muster_rolls(
    page: PageQuery,
    service: ServiceDep,
    auth: CurrentAuth,
    project_id: uuid.UUID | None = None,
    work_date: date | None = None,
) -> Page[MusterRollRead]:
    rows, total = await service.list_muster_rolls(
        auth.organization.id,
        project_id=project_id,
        work_date=work_date,
        limit=page.limit,
        offset=page.offset,
    )
    return _page(rows, total, page.limit, page.offset, MusterRollRead)


# --- Safety & compliance ------------------------------------------------------------------------


@router.post(
    "/safety/permits",
    response_model=PermitRead,
    status_code=status.HTTP_201_CREATED,
    responses=NOT_FOUND,
)
async def create_permit(
    data: PermitCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    caller: Annotated[ModuleCaller, SafetyWriterCaller],
) -> PermitRead:
    await _scoped_safety_project(service, caller, data.project_id, full_perm="hrms:safety")
    return PermitRead.model_validate(
        await service.create_permit(auth.organization.id, auth.user.id, data)
    )


@router.get("/safety/permits", response_model=Page[PermitRead])
async def list_permits(
    page: PageQuery,
    service: ServiceDep,
    auth: CurrentAuth,
    caller: Annotated[ModuleCaller, SafetyViewerCaller],
    project_id: uuid.UUID | None = None,
    permit_status: Annotated[PermitStatus | None, Query(alias="status")] = None,
) -> Page[PermitRead]:
    target_project, allowed = await _scoped_safety_project(
        service, caller, project_id, full_perm="hrms:view"
    )
    rows, total = await service.list_permits(
        auth.organization.id,
        project_id=target_project,
        status=permit_status,
        limit=page.limit,
        offset=page.offset,
    )
    if allowed is not None:
        rows = [r for r in rows if r.project_id in allowed]
        total = len(rows)
    return _page(rows, total, page.limit, page.offset, PermitRead)


@router.patch(
    "/safety/permits/{permit_id}",
    response_model=PermitRead,
    responses=NOT_FOUND,
)
async def update_permit(
    permit_id: uuid.UUID,
    data: PermitUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    caller: Annotated[ModuleCaller, SafetyWriterCaller],
) -> PermitRead:
    return PermitRead.model_validate(
        await service.update_permit(auth.organization.id, permit_id, data)
    )


@router.post(
    "/safety/toolbox-talks",
    response_model=ToolboxTalkRead,
    status_code=status.HTTP_201_CREATED,
    responses=NOT_FOUND,
)
async def create_toolbox_talk(
    data: ToolboxTalkCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    caller: Annotated[ModuleCaller, SafetyWriterCaller],
) -> ToolboxTalkRead:
    await _scoped_safety_project(service, caller, data.project_id, full_perm="hrms:safety")
    return ToolboxTalkRead.model_validate(
        await service.create_toolbox_talk(auth.organization.id, data)
    )


@router.get("/safety/toolbox-talks", response_model=Page[ToolboxTalkRead])
async def list_toolbox_talks(
    page: PageQuery,
    service: ServiceDep,
    auth: CurrentAuth,
    caller: Annotated[ModuleCaller, SafetyViewerCaller],
    project_id: uuid.UUID | None = None,
) -> Page[ToolboxTalkRead]:
    target_project, allowed = await _scoped_safety_project(
        service, caller, project_id, full_perm="hrms:view"
    )
    rows, total = await service.list_toolbox_talks(
        auth.organization.id, project_id=target_project, limit=page.limit, offset=page.offset
    )
    if allowed is not None:
        rows = [r for r in rows if r.project_id in allowed]
        total = len(rows)
    return _page(rows, total, page.limit, page.offset, ToolboxTalkRead)


@router.post(
    "/safety/incidents",
    response_model=SafetyIncidentRead,
    status_code=status.HTTP_201_CREATED,
    responses=NOT_FOUND,
)
async def create_incident(
    data: SafetyIncidentCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    caller: Annotated[ModuleCaller, SafetyWriterCaller],
) -> SafetyIncidentRead:
    await _scoped_safety_project(service, caller, data.project_id, full_perm="hrms:safety")
    return SafetyIncidentRead.model_validate(
        await service.create_incident(auth.organization.id, data)
    )


@router.get("/safety/incidents", response_model=Page[SafetyIncidentRead])
async def list_incidents(
    page: PageQuery,
    service: ServiceDep,
    auth: CurrentAuth,
    caller: Annotated[ModuleCaller, SafetyViewerCaller],
    project_id: uuid.UUID | None = None,
    incident_status: Annotated[IncidentStatus | None, Query(alias="status")] = None,
) -> Page[SafetyIncidentRead]:
    target_project, allowed = await _scoped_safety_project(
        service, caller, project_id, full_perm="hrms:view"
    )
    rows, total = await service.list_incidents(
        auth.organization.id,
        project_id=target_project,
        status=incident_status,
        limit=page.limit,
        offset=page.offset,
    )
    if allowed is not None:
        rows = [r for r in rows if r.project_id in allowed]
        total = len(rows)
    return _page(rows, total, page.limit, page.offset, SafetyIncidentRead)


@router.patch(
    "/safety/incidents/{incident_id}",
    response_model=SafetyIncidentRead,
    responses=NOT_FOUND,
)
async def update_incident(
    incident_id: uuid.UUID,
    data: SafetyIncidentUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    caller: Annotated[ModuleCaller, SafetyWriterCaller],
) -> SafetyIncidentRead:
    return SafetyIncidentRead.model_validate(
        await service.update_incident(auth.organization.id, incident_id, data)
    )


router.include_router(ops_router)
router.include_router(me_router)
router.include_router(contractor_router)
