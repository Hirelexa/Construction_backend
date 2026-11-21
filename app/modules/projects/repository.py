"""Data access only: no business rules, no commits.

Every read takes the organization and filters on it. Row level security (app/db/tenancy.py) is a
second wall behind this one, not a substitute for it.
"""

import uuid
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.projects.models import Project


class ProjectRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> Project | None:
        result = await self.session.execute(
            select(Project).where(
                Project.id == project_id, Project.organization_id == organization_id
            )
        )
        return result.scalar_one_or_none()

    async def get_by_code(self, organization_id: uuid.UUID, code: str) -> Project | None:
        result = await self.session.execute(
            select(Project).where(Project.organization_id == organization_id, Project.code == code)
        )
        return result.scalar_one_or_none()

    async def list(
        self, organization_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[Sequence[Project], int]:
        mine = Project.organization_id == organization_id
        total = (
            await self.session.scalar(select(func.count()).select_from(Project).where(mine)) or 0
        )
        result = await self.session.scalars(
            select(Project)
            .where(mine)
            .order_by(Project.created_at, Project.id)
            .limit(limit)
            .offset(offset)
        )
        return result.all(), total

    async def add(self, project: Project) -> Project:
        self.session.add(project)
        await self.session.flush()
        return project

    async def delete(self, project: Project) -> None:
        await self.session.delete(project)
        await self.session.flush()
