"""HTTP endpoints for daily physical progress logs, productivity, and shift handovers."""

import uuid
from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, Query, UploadFile, status
from fastapi.responses import StreamingResponse

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.files import FileStorage, content_disposition
from app.core.pagination import Page, PageQuery
from app.core.storage import document_storage
from app.modules.auth.dependencies import ModuleCaller, SettingsDep, require_module_caller
from app.modules.hrms.audit import Audit
from app.modules.hrms.progress_schemas import (
    HandoverAck,
    HandoverCreate,
    HandoverRead,
    ProductivityRow,
    ProgressCreate,
    ProgressRead,
    SiteActivityCreate,
    SiteActivityRead,
    SiteActivityUpdate,
    SiteLocationCreate,
    SiteLocationRead,
    SiteLocationUpdate,
)
from app.modules.hrms.progress_service import SiteProgressService
from app.modules.hrms.scope import site_scope

router = APIRouter(
    prefix="/hrms",
    tags=["hrms-progress-handover"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)

ProgressWriter = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:progress_record")]
ProgressReader = Annotated[
    ModuleCaller,
    require_module_caller("hrms", "hrms:progress_record", "hrms:view", any_of=True),
]
ProductivityReader = Annotated[
    ModuleCaller,
    require_module_caller(
        "hrms",
        "hrms:progress_record",
        "hrms:view",
        "hrms:wage_view",
        "hrms:wage_rate_view",
        any_of=True,
    ),
]
HandoverUser = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:handover_manage")]
HandoverReader = Annotated[
    ModuleCaller,
    require_module_caller("hrms", "hrms:handover_manage", "hrms:view", any_of=True),
]
SiteSetupUser = Annotated[
    ModuleCaller,
    require_module_caller("hrms", "hrms:allocation_manage", "hrms:manage", any_of=True),
]
SiteSetupReader = Annotated[
    ModuleCaller,
    require_module_caller(
        "hrms",
        "hrms:allocation_manage",
        "hrms:manage",
        "hrms:attendance_record",
        "hrms:progress_record",
        "hrms:view",
        any_of=True,
    ),
]
NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}


def get_service(session: SessionDep, settings: SettingsDep) -> SiteProgressService:
    storage: FileStorage = document_storage(settings)
    return SiteProgressService(session, storage)


ServiceDep = Annotated[SiteProgressService, Depends(get_service)]


@router.post(
    "/site/progress",
    response_model=ProgressRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
)
async def create_progress(
    caller: ProgressWriter, session: SessionDep, service: ServiceDep, body: ProgressCreate
) -> ProgressRead:
    scope = await site_scope(session, caller)
    return await service.record_progress(
        caller.organization_id, caller.account_id, body, scope, Audit(session, caller)
    )


@router.get("/site/progress", response_model=Page[ProgressRead])
async def list_progress(
    caller: ProgressReader,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    project_id: uuid.UUID | None = None,
    work_site_id: uuid.UUID | None = None,
    activity_id: uuid.UUID | None = None,
    date_from: Annotated[date | None, Query(alias="from")] = None,
    date_to: Annotated[date | None, Query(alias="to")] = None,
) -> Page[ProgressRead]:
    scope = await site_scope(session, caller)
    items, total = await service.list_progress(
        caller.organization_id,
        scope,
        project_id=project_id,
        work_site_id=work_site_id,
        activity_id=activity_id,
        date_from=date_from,
        date_to=date_to,
        limit=page.limit,
        offset=page.offset,
    )
    return Page[ProgressRead](items=items, total=total, limit=page.limit, offset=page.offset)


@router.post(
    "/site/progress/{progress_id}/photos",
    response_model=ProgressRead,
    responses={
        **NOT_FOUND,
        **CONFLICT,
        413: {"model": ErrorResponse},
        415: {"model": ErrorResponse},
    },
)
async def upload_progress_photo(
    progress_id: uuid.UUID,
    caller: ProgressWriter,
    session: SessionDep,
    service: ServiceDep,
    file: Annotated[UploadFile, File()],
) -> ProgressRead:
    scope = await site_scope(session, caller)
    return await service.attach_photo(
        caller.organization_id, progress_id, file, scope, Audit(session, caller)
    )


@router.get(
    "/site/progress/{progress_id}/photos",
    response_class=StreamingResponse,
    responses=NOT_FOUND,
)
async def download_progress_photo(
    progress_id: uuid.UUID,
    key: Annotated[str, Query(min_length=10, max_length=120)],
    caller: ProgressReader,
    session: SessionDep,
    service: ServiceDep,
) -> StreamingResponse:
    scope = await site_scope(session, caller)
    opened = await service.open_photo(caller.organization_id, progress_id, key, scope)
    return StreamingResponse(
        opened.chunks,
        media_type=opened.content_type,
        headers={
            "Content-Disposition": content_disposition("attachment", opened.name),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/labour-productivity", response_model=list[ProductivityRow])
async def labour_productivity(
    caller: ProductivityReader,
    session: SessionDep,
    service: ServiceDep,
    project_id: uuid.UUID | None = None,
    date_from: Annotated[date | None, Query(alias="from")] = None,
    date_to: Annotated[date | None, Query(alias="to")] = None,
) -> list[ProductivityRow]:
    scope = await site_scope(session, caller)
    show_costs = caller.can("hrms:wage_rate_view") or caller.can("hrms:wage_view")
    return await service.labour_productivity(
        caller.organization_id,
        scope,
        project_id=project_id,
        date_from=date_from,
        date_to=date_to,
        show_costs=show_costs,
    )


@router.post(
    "/site/handovers",
    response_model=HandoverRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
)
async def create_handover(
    caller: HandoverUser, session: SessionDep, service: ServiceDep, body: HandoverCreate
) -> HandoverRead:
    scope = await site_scope(session, caller)
    return await service.create_handover(
        caller.organization_id, caller.account_id, body, scope, Audit(session, caller)
    )


@router.get("/site/handovers", response_model=Page[HandoverRead])
async def list_handovers(
    caller: HandoverReader,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    project_id: uuid.UUID | None = None,
    work_site_id: uuid.UUID | None = None,
    handover_status: Annotated[
        Literal["submitted", "acknowledged"] | None, Query(alias="status")
    ] = None,
) -> Page[HandoverRead]:
    scope = await site_scope(session, caller)
    items, total = await service.list_handovers(
        caller.organization_id,
        scope,
        project_id=project_id,
        work_site_id=work_site_id,
        handover_status=handover_status,
        limit=page.limit,
        offset=page.offset,
    )
    return Page[HandoverRead](items=items, total=total, limit=page.limit, offset=page.offset)


@router.post(
    "/site/handovers/{handover_id}/acknowledge",
    response_model=HandoverRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def acknowledge_handover(
    handover_id: uuid.UUID,
    caller: HandoverUser,
    session: SessionDep,
    service: ServiceDep,
    body: HandoverAck,
) -> HandoverRead:
    scope = await site_scope(session, caller)
    return await service.acknowledge_handover(
        caller.organization_id,
        caller.account_id,
        handover_id,
        body,
        scope,
        Audit(session, caller),
    )


@router.get("/site/locations", response_model=list[SiteLocationRead])
async def list_site_locations(
    caller: SiteSetupReader,
    session: SessionDep,
    service: ServiceDep,
    work_site_id: uuid.UUID | None = None,
) -> list[SiteLocationRead]:
    scope = await site_scope(session, caller)
    return await service.list_locations(caller.organization_id, scope, work_site_id=work_site_id)


@router.post(
    "/site/locations",
    response_model=SiteLocationRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
)
async def create_site_location(
    body: SiteLocationCreate,
    caller: SiteSetupUser,
    session: SessionDep,
    service: ServiceDep,
) -> SiteLocationRead:
    scope = await site_scope(session, caller)
    return await service.create_location(
        caller.organization_id, body, scope, Audit(session, caller)
    )


@router.patch(
    "/site/locations/{location_id}",
    response_model=SiteLocationRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def update_site_location(
    location_id: uuid.UUID,
    body: SiteLocationUpdate,
    caller: SiteSetupUser,
    session: SessionDep,
    service: ServiceDep,
) -> SiteLocationRead:
    scope = await site_scope(session, caller)
    return await service.update_location(
        caller.organization_id, location_id, body, scope, Audit(session, caller)
    )


@router.get("/site/activities", response_model=list[SiteActivityRead])
async def list_site_activities(
    caller: SiteSetupReader,
    session: SessionDep,
    service: ServiceDep,
    project_id: uuid.UUID | None = None,
    activity_status: Annotated[
        Literal["active", "archived"] | None, Query(alias="status")
    ] = "active",
) -> list[SiteActivityRead]:
    scope = await site_scope(session, caller)
    return await service.list_activities(
        caller.organization_id,
        scope,
        project_id=project_id,
        activity_status=activity_status,
    )


@router.post(
    "/site/activities",
    response_model=SiteActivityRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
)
async def create_site_activity(
    body: SiteActivityCreate,
    caller: SiteSetupUser,
    session: SessionDep,
    service: ServiceDep,
) -> SiteActivityRead:
    scope = await site_scope(session, caller)
    return await service.create_activity(
        caller.organization_id, body, scope, Audit(session, caller)
    )


@router.patch(
    "/site/activities/{activity_id}",
    response_model=SiteActivityRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def update_site_activity(
    activity_id: uuid.UUID,
    body: SiteActivityUpdate,
    caller: SiteSetupUser,
    session: SessionDep,
    service: ServiceDep,
) -> SiteActivityRead:
    scope = await site_scope(session, caller)
    return await service.update_activity(
        caller.organization_id, activity_id, body, scope, Audit(session, caller)
    )
