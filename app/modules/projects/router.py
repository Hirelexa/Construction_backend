import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Header, Response, UploadFile, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.files import FileStorage
from app.core.pagination import Page, PageQuery
from app.core.storage import document_storage
from app.modules.auth.dependencies import CurrentAuth, SettingsDep, require_permission
from app.modules.projects.media import Kind, MediaInfo, ProjectMediaService
from app.modules.projects.models import Project
from app.modules.projects.schemas import (
    GeneralInfoRead,
    GeneralInfoUpdate,
    GeneralOptions,
    ProjectCreate,
    ProjectRead,
    ProjectUpdate,
    SetupStatus,
)
from app.modules.projects.service import ProjectService, missing_general
from app.modules.projects.setup import ProjectSetupService

# Reading needs only a signed-in member: everyone sees all projects of their organization
# (docs/AUTH_REQUIREMENTS.md section 13). The catalogue has no projects permission yet, so changing
# projects needs site configuration rights until one is defined.
router = APIRouter(
    prefix="/projects",
    tags=["projects"],
    responses={401: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
)
Writer = require_permission("roles:manage")

NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}


def get_service(session: SessionDep) -> ProjectService:
    return ProjectService(session)


ServiceDep = Annotated[ProjectService, Depends(get_service)]


@router.post(
    "",
    response_model=ProjectRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Writer],
    responses={403: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def create_project(
    data: ProjectCreate, service: ServiceDep, auth: CurrentAuth
) -> ProjectRead:
    return ProjectRead.model_validate(
        await service.create(
            data,
            auth.organization.id,
            account_id=auth.account.id if auth.account is not None else None,
            permissions=auth.permissions,
        )
    )


@router.get("", response_model=Page[ProjectRead])
async def list_projects(
    page: PageQuery, service: ServiceDep, auth: CurrentAuth
) -> Page[ProjectRead]:
    projects, total = await service.list(
        auth.organization.id,
        limit=page.limit,
        offset=page.offset,
        account_id=auth.account.id if auth.account is not None else None,
    )
    return Page[ProjectRead](
        items=[ProjectRead.model_validate(p) for p in projects],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/general-options",
    response_model=GeneralOptions,
    dependencies=[Writer],
    responses={403: {"model": ErrorResponse}},
)
async def get_general_options(service: ServiceDep, auth: CurrentAuth) -> GeneralOptions:
    """The companies and business units the organization's projects already use."""
    return await service.general_options(auth.organization.id)


@router.get("/{project_id}", response_model=ProjectRead, responses=NOT_FOUND)
async def get_project(project_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth) -> ProjectRead:
    return ProjectRead.model_validate(
        await service.get(
            auth.organization.id,
            project_id,
            account_id=auth.account.id if auth.account is not None else None,
        )
    )


@router.get("/{project_id}/setup", response_model=SetupStatus, responses=NOT_FOUND)
async def get_setup_status(
    project_id: uuid.UUID,
    session: SessionDep,
    service: ServiceDep,
    auth: CurrentAuth,
) -> SetupStatus:
    """What is already set up (details, towers, flats, parking, bank account, payment plan)."""
    await service.get(
        auth.organization.id,
        project_id,
        account_id=auth.account.id if auth.account is not None else None,
    )
    return await ProjectSetupService(session).status(auth.organization.id, project_id)


@router.patch(
    "/{project_id}", response_model=ProjectRead, dependencies=[Writer], responses=NOT_FOUND
)
async def update_project(
    project_id: uuid.UUID, data: ProjectUpdate, service: ServiceDep, auth: CurrentAuth
) -> ProjectRead:
    await service.get(
        auth.organization.id,
        project_id,
        account_id=auth.account.id if auth.account is not None else None,
    )
    return ProjectRead.model_validate(await service.update(auth.organization.id, project_id, data))


@router.delete(
    "/{project_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Writer],
    responses={**NOT_FOUND, 409: {"model": ErrorResponse}},
)
async def delete_project(project_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth) -> Response:
    await service.get(
        auth.organization.id,
        project_id,
        account_id=auth.account.id if auth.account is not None else None,
    )
    await service.delete(auth.organization.id, project_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Project foundation: general information ----------------------------------------------------
# Unlike the project itself, which every member reads, the foundation pages are for the people who
# manage projects: both reading and saving need roles:manage.

UPLOAD_ERRORS: dict[int | str, dict[str, Any]] = {
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    413: {"model": ErrorResponse},
    415: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}


def _general(project: Project) -> GeneralInfoRead:
    return GeneralInfoRead.model_validate(project).model_copy(
        update={
            "missing": missing_general(project),
            "logo_version": project.logo_version if project.logo_key else None,
            "cover_version": project.cover_version if project.cover_key else None,
        }
    )


def get_media_storage(settings: SettingsDep) -> FileStorage:
    return document_storage(settings)


def get_media_service(
    session: SessionDep, storage: Annotated[FileStorage, Depends(get_media_storage)]
) -> ProjectMediaService:
    return ProjectMediaService(session, storage)


MediaDep = Annotated[ProjectMediaService, Depends(get_media_service)]


@router.get(
    "/{project_id}/general",
    response_model=GeneralInfoRead,
    dependencies=[Writer],
    responses={403: {"model": ErrorResponse}, **NOT_FOUND},
)
async def get_general_information(
    project_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> GeneralInfoRead:
    """The General Information page: identity, location, schedule and what is still missing."""
    return _general(await service.get(auth.organization.id, project_id))


@router.patch(
    "/{project_id}/general",
    response_model=GeneralInfoRead,
    dependencies=[Writer],
    responses={403: {"model": ErrorResponse}, 409: {"model": ErrorResponse}, **NOT_FOUND},
)
async def update_general_information(
    project_id: uuid.UUID, data: GeneralInfoUpdate, service: ServiceDep, auth: CurrentAuth
) -> GeneralInfoRead:
    return _general(await service.update_general(auth.organization.id, project_id, data))


def _etag(info: MediaInfo) -> str:
    return f'"{info.version}"'


@router.get(
    "/{project_id}/media/{kind}",
    dependencies=[Writer],
    response_class=Response,
    responses={
        200: {"content": {"image/png": {}, "image/jpeg": {}}},
        304: {"description": "The image has not changed."},
        **UPLOAD_ERRORS,
    },
)
async def get_project_image(
    project_id: uuid.UUID,
    kind: Kind,
    auth: CurrentAuth,
    media: MediaDep,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    """The logo or cover image's bytes. Cache by version: the ETag changes whenever it does."""
    info = await media.info(auth.organization.id, project_id, kind)
    headers = {
        "ETag": _etag(info),
        "Cache-Control": "private, no-cache",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": "inline",
    }
    if if_none_match is not None and _etag(info) in {
        tag.strip().removeprefix("W/") for tag in if_none_match.split(",")
    }:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    return Response(
        content=await media.load(info, kind), media_type=info.content_type, headers=headers
    )


@router.put(
    "/{project_id}/media/{kind}",
    response_model=GeneralInfoRead,
    dependencies=[Writer],
    responses=UPLOAD_ERRORS,
)
async def put_project_image(
    project_id: uuid.UUID,
    kind: Kind,
    auth: CurrentAuth,
    media: MediaDep,
    service: ServiceDep,
    file: Annotated[UploadFile, File()],
) -> GeneralInfoRead:
    """Set or replace the logo (PNG or JPEG, up to 2 MB) or the cover image (up to 5 MB)."""
    await media.replace(auth.organization.id, project_id, kind, file)
    return _general(await service.get(auth.organization.id, project_id))


@router.delete(
    "/{project_id}/media/{kind}",
    response_model=GeneralInfoRead,
    dependencies=[Writer],
    responses=UPLOAD_ERRORS,
)
async def delete_project_image(
    project_id: uuid.UUID, kind: Kind, auth: CurrentAuth, media: MediaDep, service: ServiceDep
) -> GeneralInfoRead:
    """Remove the logo or the cover image. Safe to call when there is none."""
    await media.remove(auth.organization.id, project_id, kind)
    return _general(await service.get(auth.organization.id, project_id))
