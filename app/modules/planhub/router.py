"""HTTP only: the planning hub (RC2).

Access, approvals, audit, exceptions, configuration and files."""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse

from app.api.deps import SessionDep
from app.core import planning_contract as c
from app.core.files import MAX_MULTIPART_BYTES, content_disposition
from app.core.storage import document_storage
from app.modules.auth.dependencies import ModuleCaller, SettingsDep, require_module_caller
from app.modules.planhub import consumers as _consumers  # noqa: F401  (registers the handlers)
from app.modules.planhub.files import PlanningFiles
from app.modules.planhub.lookups import LookupPage, LookupService, PermissionCatalogue
from app.modules.planhub.service import PlanHubService
from app.modules.planhub.support import STANDARD_ERRORS, Cursor, IdemKey, Limit, respond
from app.modules.planhub.transfer import TransferService

router = APIRouter(prefix="/projects/{project_id}", tags=["planning"], responses=STANDARD_ERRORS)
View = require_module_caller("crm", "planning:view")
Review = require_module_caller("crm", "planning:review")
Audit = require_module_caller("crm", "planning:audit")
Resolve = require_module_caller("crm", "planning:resolve")
Configure = require_module_caller("crm", "planning:configure")
Upload = require_module_caller("crm", "planning:upload")
Download = require_module_caller("crm", "planning:download", "fpna_report:export", any_of=True)
Importer = require_module_caller("crm", "planning:import")
Exporter = require_module_caller("crm", "planning:export")


def _service(session: SessionDep) -> PlanHubService:
    return PlanHubService(session)


def _files(session: SessionDep, settings: SettingsDep) -> PlanningFiles:
    return PlanningFiles(session, document_storage(settings))


def _transfer(session: SessionDep, settings: SettingsDep) -> TransferService:
    return TransferService(session, settings, document_storage(settings))


Transfer = Annotated[TransferService, Depends(_transfer)]
Service = Annotated[PlanHubService, Depends(_service)]
Files = Annotated[PlanningFiles, Depends(_files)]


@router.get("/planning-access", response_model=c.Access, operation_id="getPlanningAccess")
async def planning_access(
    project_id: uuid.UUID, service: Service, caller: Annotated[ModuleCaller, View]
) -> c.Access:
    return await service.access(caller, project_id)


@router.get(
    "/planning-approvals", response_model=c.ApprovalPage, operation_id="listPlanningApprovals"
)
async def planning_approvals(
    project_id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, Review],
    cursor: Cursor = None,
    limit: Limit = 50,
    source_id: uuid.UUID | None = None,
) -> c.ApprovalPage:
    return await service.approvals(
        caller, project_id, cursor=cursor, limit=limit, source_id=source_id
    )


@router.get("/planning-audit", response_model=c.AuditPage, operation_id="listPlanningAudit")
async def planning_audit(
    project_id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, Audit],
    source_id: uuid.UUID,
    cursor: Cursor = None,
    limit: Limit = 50,
) -> c.AuditPage:
    return await service.audit(caller, project_id, cursor=cursor, limit=limit, source_id=source_id)


@router.get(
    "/planning-exceptions", response_model=c.ExceptionItemPage, operation_id="listExceptions"
)
async def planning_exceptions(
    project_id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, View],
    cursor: Cursor = None,
    limit: Limit = 50,
    owner_id: uuid.UUID | None = None,
) -> c.ExceptionItemPage:
    return await service.exceptions(
        caller, project_id, cursor=cursor, limit=limit, owner_id=owner_id
    )


@router.post(
    "/planning-exceptions/{id}/actions",
    response_model=c.ExceptionItem,
    operation_id="actException",
)
async def act_exception(
    project_id: uuid.UUID,
    id: uuid.UUID,
    body: c.ExceptionAction,
    service: Service,
    caller: Annotated[ModuleCaller, Resolve],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.act_exception(caller, project_id, id, body, idempotency_key))


@router.get(
    "/planning-configuration",
    response_model=c.Configuration,
    operation_id="getPlanningConfiguration",
)
async def planning_configuration(
    project_id: uuid.UUID, service: Service, caller: Annotated[ModuleCaller, View]
) -> c.Configuration:
    return await service.configuration(caller, project_id)


@router.patch(
    "/planning-configuration",
    response_model=c.Configuration,
    operation_id="updatePlanningConfiguration",
)
async def update_planning_configuration(
    project_id: uuid.UUID,
    body: c.ConfigurationUpdate,
    service: Service,
    caller: Annotated[ModuleCaller, Configure],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.update_configuration(caller, project_id, body, idempotency_key))


@router.post(
    "/planning-files",
    response_model=c.Document,
    status_code=201,
    operation_id="uploadPlanningFile",
    responses={413: {"description": "Too large"}, 415: {"description": "Unsupported type"}},
)
async def upload_planning_file(
    project_id: uuid.UUID,
    files: Files,
    caller: Annotated[ModuleCaller, Upload],
    file: Annotated[UploadFile, File()],
    purpose: Annotated[Literal["import_xlsx", "payment_proof", "settlement_evidence"], Form()],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    raw = await file.read(MAX_MULTIPART_BYTES + 1)
    return respond(
        await files.upload(caller, project_id, raw, file.filename, purpose, idempotency_key)
    )


@router.get(
    "/planning-files/{document_id}/download",
    operation_id="downloadPlanningFile",
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "The file, as an attachment.",
            "content": {
                mt: {"schema": {"type": "string", "format": "binary"}}
                for mt in (
                    "application/octet-stream",
                    "application/pdf",
                    "image/png",
                    "image/jpeg",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        }
    },
)
async def download_planning_file(
    project_id: uuid.UUID,
    document_id: uuid.UUID,
    files: Files,
    caller: Annotated[ModuleCaller, Download],
) -> StreamingResponse:
    row, stream = await files.download(caller, project_id, document_id)
    return StreamingResponse(
        stream,
        media_type=row.media_type,
        headers={
            "Content-Disposition": content_disposition("attachment", row.file_name),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            "Content-Length": str(row.size_bytes),
        },
    )


@router.post(
    "/planning-imports/preview", response_model=c.ImportPreview, operation_id="previewImport"
)
async def preview_import(
    project_id: uuid.UUID,
    body: c.ImportInput,
    service: Transfer,
    caller: Annotated[ModuleCaller, Importer],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.preview_import(caller, project_id, body, idempotency_key))


@router.post(
    "/planning-imports/confirm",
    response_model=c.ImportResult,
    status_code=201,
    operation_id="confirmImport",
)
async def confirm_import(
    project_id: uuid.UUID,
    body: c.BatchCreate,
    service: Transfer,
    caller: Annotated[ModuleCaller, Importer],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.confirm_import(caller, project_id, body, idempotency_key))


@router.post(
    "/planning-exports", response_model=c.Document, status_code=201, operation_id="createExport"
)
async def create_export(
    project_id: uuid.UUID,
    body: c.ExportInput,
    service: Transfer,
    caller: Annotated[ModuleCaller, Exporter],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.export(caller, project_id, body, idempotency_key))


def _lookups(session: SessionDep) -> LookupService:
    return LookupService(session)


Lookups = Annotated[LookupService, Depends(_lookups)]


@router.get(
    "/planning-lookups/users", response_model=LookupPage, operation_id="lookupPlanningUsers"
)
async def lookup_users(
    project_id: uuid.UUID,
    service: Lookups,
    caller: Annotated[ModuleCaller, View],
    q: str | None = None,
    cursor: Cursor = None,
    limit: Limit = 50,
) -> LookupPage:
    return await service.users(caller, project_id, q=q, cursor=cursor, limit=limit)


@router.get(
    "/planning-permission-catalogue",
    response_model=PermissionCatalogue,
    operation_id="planningPermissionCatalogue",
)
async def permission_catalogue(
    project_id: uuid.UUID, service: Lookups, caller: Annotated[ModuleCaller, View]
) -> PermissionCatalogue:
    return await service.catalogue(caller, project_id)
