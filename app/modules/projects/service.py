"""Business rules and transaction boundaries (commit happens here, once per use case)."""

import uuid
from collections.abc import Sequence

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError
from app.modules.projects.models import Project
from app.modules.projects.repository import ProjectRepository
from app.modules.projects.schemas import ProjectCreate, ProjectUpdate


class ProjectService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = ProjectRepository(session)

    async def create(self, data: ProjectCreate) -> Project:
        if await self.repo.get_by_code(data.code):
            raise _code_taken(data.code)
        try:
            project = await self.repo.add(Project(**data.model_dump()))
            await self.session.commit()
        except IntegrityError as exc:  # lost a race with a concurrent create
            await self.session.rollback()
            raise _code_taken(data.code) from exc
        return project

    async def get(self, project_id: uuid.UUID) -> Project:
        project = await self.repo.get(project_id)
        if project is None:
            raise NotFoundError("Project not found.")
        return project

    async def list(self, *, limit: int, offset: int) -> tuple[Sequence[Project], int]:
        return await self.repo.list(limit=limit, offset=offset)

    async def update(self, project_id: uuid.UUID, data: ProjectUpdate) -> Project:
        project = await self.get(project_id)
        for field, value in data.model_dump(exclude_unset=True).items():
            setattr(project, field, value)
        await self.session.commit()
        return project

    async def delete(self, project_id: uuid.UUID) -> None:
        project = await self.get(project_id)
        await self.repo.delete(project)
        await self.session.commit()


def _code_taken(code: str) -> ConflictError:
    return ConflictError(f"A project with code '{code}' already exists.")
