"""HTTP only: the Project foundation registers of a project (land, legal, approvals).

Reading and changing both need ``roles:manage``, like the foundation's General Information page:
these are the project's legal and land records, for the people who manage projects. The registers
share one set of routes, built from the catalogue: list (with search, a status filter and paging),
add, replace and remove.
"""

import uuid
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, File, Query, Response, UploadFile, status
from fastapi.responses import StreamingResponse

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.files import MAX_MULTIPART_BYTES, FileStorage, content_disposition
from app.core.pagination import Page, PageQuery
from app.core.storage import document_storage
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    SettingsDep,
    record_audit,
    require_permission,
)
from app.modules.foundation import schemas as s
from app.modules.foundation.catalogue import (
    REGISTERS,
    TEAM_MEMBERS,
    TEAM_RESPONSIBILITIES,
    TEAM_ROLES,
    Register,
)
from app.modules.foundation.record_files import DOCUMENT_REGISTERS, INLINE, RecordFiles
from app.modules.foundation.service import AuditHook, FoundationService

router = APIRouter(
    prefix="/projects",
    tags=["foundation"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
Manager = require_permission("roles:manage")


def get_service(session: SessionDep) -> FoundationService:
    return FoundationService(session)


ServiceDep = Annotated[FoundationService, Depends(get_service)]


def get_files(session: SessionDep, settings: SettingsDep) -> RecordFiles:
    storage: FileStorage = document_storage(settings)
    return RecordFiles(session, storage)


FilesDep = Annotated[RecordFiles, Depends(get_files)]
Search = Annotated[str | None, Query(max_length=100)]
StatusFilter = Annotated[str | None, Query(max_length=30)]


def _audit_for(
    reg: Register, session: SessionDep, auth: CurrentAuth, client: ClientDep
) -> AuditHook | None:
    """Changes to the project team are written to the audit log; the other registers are not."""
    if reg not in (TEAM_ROLES, TEAM_MEMBERS, TEAM_RESPONSIBILITIES):
        return None

    async def hook(action: str, detail: str, target_id: uuid.UUID) -> None:
        await record_audit(
            session,
            auth,
            client,
            category="Organization",
            action=action,
            detail=detail,
            target_type="team",
            target_id=target_id,
        )

    return hook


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
        status: StatusFilter = None,
        parcel_id: uuid.UUID | None = None,
    ) -> Page[Any]:
        rows, total = await service.list(
            reg,
            auth.organization.id,
            project_id,
            text=q,
            status=status,
            parcel_id=parcel_id,
            limit=page.limit,
            offset=page.offset,
        )
        items = [out.model_validate(row) for row in rows]
        await service.decorate(reg, auth.organization.id, project_id, items)
        return Page[Any](
            items=items,
            total=total,
            limit=page.limit,
            offset=page.offset,
        )

    async def add_row(
        project_id: uuid.UUID,
        data: s.RegisterIn,
        service: ServiceDep,
        auth: CurrentAuth,
        session: SessionDep,
        client: ClientDep,
    ) -> Any:
        audit = _audit_for(reg, session, auth, client)
        actor = (auth.user.id, auth.user.name)
        row = await service.create(
            reg, auth.organization.id, project_id, data, audit=audit, actor=actor
        )
        item = out.model_validate(row)
        await service.decorate(reg, auth.organization.id, project_id, [item])
        return item

    async def replace_row(
        project_id: uuid.UUID,
        row_id: uuid.UUID,
        data: s.RegisterIn,
        service: ServiceDep,
        auth: CurrentAuth,
        session: SessionDep,
        client: ClientDep,
    ) -> Any:
        audit = _audit_for(reg, session, auth, client)
        actor = (auth.user.id, auth.user.name)
        row = await service.replace(
            reg, auth.organization.id, project_id, row_id, data, audit=audit, actor=actor
        )
        item = out.model_validate(row)
        await service.decorate(reg, auth.organization.id, project_id, [item])
        return item

    async def remove_row(
        project_id: uuid.UUID,
        row_id: uuid.UUID,
        service: ServiceDep,
        auth: CurrentAuth,
        session: SessionDep,
        client: ClientDep,
        files: FilesDep,
    ) -> Response:
        audit = _audit_for(reg, session, auth, client)
        stored = None
        if reg in DOCUMENT_REGISTERS:
            found = await service.repo.get(reg, auth.organization.id, project_id, row_id)
            stored = found.document_key if found else None
        await service.delete(reg, auth.organization.id, project_id, row_id, audit)
        if stored:
            await files.storage.delete(stored)
        return Response(status_code=status_code_no_content)

    # The body of an add and of a replace is this register's input shape.
    add_row.__annotations__["data"] = reg.data_in
    replace_row.__annotations__["data"] = reg.data_in
    status_code_no_content = status.HTTP_204_NO_CONTENT

    page_of_rows = cast(Any, Page)[out]
    router.add_api_route(
        base, list_rows, methods=["GET"], response_model=page_of_rows, dependencies=[Manager]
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
    )
    router.add_api_route(
        base + "/{row_id}",
        remove_row,
        methods=["DELETE"],
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[Manager],
        responses=conflict,
    )


for _register in REGISTERS:
    _add_register_routes(_register)


@router.post(
    "/{project_id}/floor-configuration/generate",
    response_model=s.FloorGenerateOut,
    dependencies=[Manager],
    responses={409: {"model": ErrorResponse}},
)
async def generate_floors(
    project_id: uuid.UUID, data: s.FloorGenerateIn, service: ServiceDep, auth: CurrentAuth
) -> s.FloorGenerateOut:
    """Create a record for each floor of a building from its design; floors already there stay."""
    return await service.generate_floors(auth.organization.id, project_id, data)


@router.get("/{project_id}/product-mix", response_model=s.ProductMixOut, dependencies=[Manager])
async def product_mix(
    project_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> s.ProductMixOut:
    """The flat types of the project: the flats each holds against what the design planned."""
    return await service.product_mix(auth.organization.id, project_id)


@router.get(
    "/{project_id}/specification-coverage",
    response_model=s.SpecificationCoverageOut,
    dependencies=[Manager],
)
async def specification_coverage(
    project_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> s.SpecificationCoverageOut:
    """What the specifications still lack, and the package each flat type is built to."""
    return await service.specification_coverage(auth.organization.id, project_id)


@router.get(
    "/{project_id}/schedule-check", response_model=s.ScheduleCheckOut, dependencies=[Manager]
)
async def schedule_check(
    project_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> s.ScheduleCheckOut:
    """Each flat type's rooms against its carpet area, and the openings the project needs."""
    return await service.schedule_check(auth.organization.id, project_id)


@router.get(
    "/{project_id}/sales-readiness", response_model=s.SalesReadinessOut, dependencies=[Manager]
)
async def sales_readiness(
    project_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> s.SalesReadinessOut:
    """What still stands between the plan and releasing the flats for sale."""
    return await service.sales_readiness(auth.organization.id, project_id)


@router.put(
    "/{project_id}/design-settings", response_model=s.SalesReadinessOut, dependencies=[Manager]
)
async def set_design_settings(
    project_id: uuid.UUID,
    data: s.DesignSettingsIn,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> s.SalesReadinessOut:
    """Hold the sale of flats back until the design is ready, or stop holding it back."""
    return await service.set_design_settings(auth, project_id, data, client)


@router.get(
    "/{project_id}/design-deliverables/{row_id}/revisions",
    response_model=list[s.DeliverableRevisionOut],
    dependencies=[Manager],
)
async def deliverable_revisions(
    project_id: uuid.UUID, row_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> list[s.DeliverableRevisionOut]:
    """The revisions and statuses a design deliverable has had, newest first."""
    rows = await service.deliverable_revisions(auth.organization.id, project_id, row_id)
    return [s.DeliverableRevisionOut.model_validate(row) for row in rows]


_FILE_ERRORS: dict[int | str, dict[str, Any]] = {
    413: {"model": ErrorResponse},
    415: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}


def _document_routes(reg: Register) -> None:
    """Upload, read and remove the one file a record of this register can hold."""
    out = reg.data_out
    path = f"/{{project_id}}/{reg.path}/{{row_id}}/document"
    tag = reg.path.replace("-", "_")

    async def upload_document(
        project_id: uuid.UUID,
        row_id: uuid.UUID,
        file: Annotated[UploadFile, File()],
        files: FilesDep,
        service: ServiceDep,
        auth: CurrentAuth,
    ) -> Any:
        raw = await file.read(MAX_MULTIPART_BYTES + 1)
        row = await files.upload(reg, auth.organization.id, project_id, row_id, raw, file.filename)
        item = out.model_validate(row)
        await service.decorate(reg, auth.organization.id, project_id, [item])
        return item

    async def get_document(
        project_id: uuid.UUID,
        row_id: uuid.UUID,
        files: FilesDep,
        auth: CurrentAuth,
        download: bool = False,
    ) -> StreamingResponse:
        row, chunks = await files.open(reg, auth.organization.id, project_id, row_id)
        media = row.document_type or "application/octet-stream"
        inline = media in INLINE and not download
        return StreamingResponse(
            chunks,
            media_type=media,
            headers={
                "Content-Disposition": content_disposition(
                    "inline" if inline else "attachment", row.document_name or "document"
                ),
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox; default-src 'none'; img-src 'self' data:",
                "Cache-Control": "private, no-store",
            },
        )

    async def remove_document(
        project_id: uuid.UUID,
        row_id: uuid.UUID,
        files: FilesDep,
        service: ServiceDep,
        auth: CurrentAuth,
    ) -> Any:
        row = await files.remove(reg, auth.organization.id, project_id, row_id)
        item = out.model_validate(row)
        await service.decorate(reg, auth.organization.id, project_id, [item])
        return item

    router.add_api_route(
        path,
        upload_document,
        methods=["POST"],
        response_model=out,
        dependencies=[Manager],
        responses=_FILE_ERRORS,
        name=f"upload_{tag}_document",
        summary=f"Attach a drawing or document (PDF, PNG, JPEG, .doc or .docx) to a {reg.label}",
    )
    router.add_api_route(
        path,
        get_document,
        methods=["GET"],
        response_class=StreamingResponse,
        dependencies=[Manager],
        responses={200: {"description": "The uploaded file."}},
        name=f"get_{tag}_document",
        summary="The uploaded file. PDFs and images show inline; Word files are downloaded",
    )
    router.add_api_route(
        path,
        remove_document,
        methods=["DELETE"],
        response_model=out,
        dependencies=[Manager],
        name=f"remove_{tag}_document",
        summary=f"Take the uploaded file off a {reg.label} (its link or reference stays)",
    )


for _register in DOCUMENT_REGISTERS:
    _document_routes(_register)


@router.get(
    "/{project_id}/land-allocation",
    response_model=s.LandAllocationOut | None,
    dependencies=[Manager],
)
async def get_land_allocation(
    project_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> s.LandAllocationOut | None:
    """The share of the flats that goes to the landowners, or null before it is set."""
    row = await service.allocation(auth.organization.id, project_id)
    return s.LandAllocationOut.model_validate(row) if row else None


@router.put(
    "/{project_id}/land-allocation",
    response_model=s.LandAllocationOut,
    dependencies=[Manager],
    responses={409: {"model": ErrorResponse}},
)
async def put_land_allocation(
    project_id: uuid.UUID, data: s.LandAllocationIn, service: ServiceDep, auth: CurrentAuth
) -> s.LandAllocationOut:
    return s.LandAllocationOut.model_validate(
        await service.set_allocation(auth.organization.id, project_id, data)
    )


@router.get(
    "/{project_id}/foundation-summary",
    response_model=s.FoundationSummary,
    dependencies=[Manager],
)
async def get_foundation_summary(
    project_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> s.FoundationSummary:
    """The figures at the top of each foundation page and the status dot beside each page."""
    return await service.summary(auth.organization.id, project_id)
