import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.pagination import Page, PageQuery
from app.modules.projects.schemas import ProjectCreate, ProjectRead, ProjectUpdate
from app.modules.projects.service import ProjectService

router = APIRouter(
    prefix="/projects",
    tags=["projects"],
    responses={422: {"model": ErrorResponse}},
)

NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}


def get_service(session: SessionDep) -> ProjectService:
    return ProjectService(session)


ServiceDep = Annotated[ProjectService, Depends(get_service)]


@router.post(
    "",
    response_model=ProjectRead,
    status_code=status.HTTP_201_CREATED,
    responses={409: {"model": ErrorResponse}},
)
async def create_project(data: ProjectCreate, service: ServiceDep) -> ProjectRead:
    return ProjectRead.model_validate(await service.create(data))


@router.get("", response_model=Page[ProjectRead])
async def list_projects(page: PageQuery, service: ServiceDep) -> Page[ProjectRead]:
    projects, total = await service.list(limit=page.limit, offset=page.offset)
    return Page[ProjectRead](
        items=[ProjectRead.model_validate(p) for p in projects],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/{project_id}", response_model=ProjectRead, responses=NOT_FOUND)
async def get_project(project_id: uuid.UUID, service: ServiceDep) -> ProjectRead:
    return ProjectRead.model_validate(await service.get(project_id))


@router.patch("/{project_id}", response_model=ProjectRead, responses=NOT_FOUND)
async def update_project(
    project_id: uuid.UUID, data: ProjectUpdate, service: ServiceDep
) -> ProjectRead:
    return ProjectRead.model_validate(await service.update(project_id, data))


@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT, responses=NOT_FOUND)
async def delete_project(project_id: uuid.UUID, service: ServiceDep) -> Response:
    await service.delete(project_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
