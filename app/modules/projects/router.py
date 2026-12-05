import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import CurrentAuth, require_permission
from app.modules.projects.schemas import ProjectCreate, ProjectRead, ProjectUpdate, SetupStatus
from app.modules.projects.service import ProjectService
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
