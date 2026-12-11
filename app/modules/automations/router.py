"""HTTP only for automations, under ``/api/v1/projects/{project_id}``.

Seeing automations, their previews and their run history needs ``marketing:view``; creating,
changing, switching on or off and "Run now" need ``marketing:campaign``. Lead names in previews and
in the history follow the leads visibility rules.
"""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    SettingsDep,
    require_module_permission,
)
from app.modules.automations.outbox import (
    OutboxEventOut,
    OutboxProcessor,
    OutboxProcessReport,
)
from app.modules.automations.schemas import (
    AutomationCreate,
    AutomationOut,
    AutomationRule,
    AutomationUpdate,
    PreviewOut,
    RunOut,
    RunReport,
    RunStatus,
    VersionBody,
)
from app.modules.automations.service import AutomationService

ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}

Viewer = require_module_permission("crm", "marketing:view")
Manager = require_module_permission("crm", "marketing:campaign")


def get_service(session: SessionDep, settings: SettingsDep) -> AutomationService:
    return AutomationService(session, settings)


ServiceDep = Annotated[AutomationService, Depends(get_service)]

router = APIRouter(prefix="/projects/{project_id}", tags=["automations"], responses=ERRORS)


@router.get("/automations", response_model=Page[AutomationOut], dependencies=[Viewer])
async def list_automations(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    page: PageQuery,
    q: Annotated[str | None, Query(max_length=80)] = None,
) -> Page[AutomationOut]:
    """By name, each with its runs of the last 7 days."""
    return await service.list_automations(auth, project_id, (q or "").strip() or None, page)


@router.post(
    "/automations",
    response_model=AutomationOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def create_automation(
    project_id: uuid.UUID,
    data: AutomationCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> AutomationOut:
    """Created switched off."""
    return await service.create(auth, client, project_id, data)


@router.post("/automations/preview", response_model=PreviewOut, dependencies=[Viewer])
async def preview_draft(
    project_id: uuid.UUID, data: AutomationRule, service: ServiceDep, auth: CurrentAuth
) -> PreviewOut:
    """Who an automation not saved yet would catch if it were switched on now. Saves nothing."""
    return await service.preview_draft(auth, project_id, data)


@router.get("/automations/{automation_id}", response_model=AutomationOut, dependencies=[Viewer])
async def get_automation(
    project_id: uuid.UUID, automation_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> AutomationOut:
    return await service.get(auth, project_id, automation_id)


@router.patch(
    "/automations/{automation_id}",
    response_model=AutomationOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def update_automation(
    project_id: uuid.UUID,
    automation_id: uuid.UUID,
    data: AutomationUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> AutomationOut:
    """Needs the ``version`` it was based on. A new trigger, conditions or ``include_existing``
    on an automation that is on starts it afresh from now."""
    return await service.update(auth, client, project_id, automation_id, data)


@router.delete(
    "/automations/{automation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Manager],
)
async def delete_automation(
    project_id: uuid.UUID,
    automation_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    """Its run history goes with it; its messages not sent yet are stopped."""
    await service.delete(auth, client, project_id, automation_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/automations/{automation_id}/activate",
    response_model=AutomationOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def activate_automation(
    project_id: uuid.UUID,
    automation_id: uuid.UUID,
    data: VersionBody,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> AutomationOut:
    """Switch on: from now on. A state trigger leaves the leads that already match alone unless
    ``include_existing``."""
    return await service.activate(auth, client, project_id, automation_id, data.version)


@router.post(
    "/automations/{automation_id}/deactivate",
    response_model=AutomationOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def deactivate_automation(
    project_id: uuid.UUID,
    automation_id: uuid.UUID,
    data: VersionBody,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> AutomationOut:
    return await service.deactivate(auth, client, project_id, automation_id, data.version)


@router.post(
    "/automations/{automation_id}/preview", response_model=PreviewOut, dependencies=[Viewer]
)
async def preview_automation(
    project_id: uuid.UUID, automation_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> PreviewOut:
    """Who it would catch if it ran now, and what its messages would do. Writes nothing."""
    return await service.preview(auth, project_id, automation_id)


@router.post(
    "/automations/{automation_id}/run-now",
    response_model=RunReport,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def run_automation_now(
    project_id: uuid.UUID,
    automation_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> RunReport:
    """One run, exactly as the scheduled runner does it (409 when it is switched off)."""
    return await service.run_now(auth, client, project_id, automation_id)


@router.get("/automations/{automation_id}/runs", response_model=Page[RunOut], dependencies=[Viewer])
async def automation_runs(
    project_id: uuid.UUID,
    automation_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    page: PageQuery,
    status_: Annotated[list[RunStatus] | None, Query(alias="status")] = None,
) -> Page[RunOut]:
    """Newest first; the leads left alone when it was switched on (baseline) are not listed."""
    return await service.runs(auth, project_id, automation_id, list(status_ or []), page)


@router.get("/outbox-events", response_model=Page[OutboxEventOut], dependencies=[Viewer])
async def list_outbox_events(
    project_id: uuid.UUID,
    session: SessionDep,
    auth: CurrentAuth,
    page: PageQuery,
    status_: Annotated[str | None, Query(alias="status", max_length=16)] = None,
    event_type: Annotated[str | None, Query(max_length=64)] = None,
) -> Page[OutboxEventOut]:
    """List transactional CRM domain events queued for this project (newest first)."""
    return await OutboxProcessor(session).list_events(
        auth, project_id, page, status=status_, event_type=event_type
    )


@router.post("/outbox-events/process", response_model=OutboxProcessReport, dependencies=[Manager])
async def process_project_outbox(
    project_id: uuid.UUID,
    session: SessionDep,
    auth: CurrentAuth,
) -> OutboxProcessReport:
    """Drain pending/retrying outbox events for this project."""
    processor = OutboxProcessor(session)
    await processor._assert_project(auth.organization.id, project_id)
    return await processor.process_batch(
        project_id=project_id, organization_id=auth.organization.id
    )
