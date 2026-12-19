"""Organization- and project-scoped queries for Planning & Commercial."""

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.inventory.planning_models import MortgageUnit
from app.modules.planning import models as m
from app.modules.planning.catalogue import Register


class PlanningRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def search(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        *,
        text: str | None,
        status: str | None,
        filters: dict[str, Any],
        limit: int,
        offset: int,
    ) -> tuple[Sequence[Any], int]:
        query = select(reg.model).where(
            reg.model.organization_id == organization_id,
            reg.model.project_id == project_id,
        )
        if text and reg.search:
            query = query.where(
                or_(*(getattr(reg.model, name).ilike(f"%{text}%") for name in reg.search))
            )
        if status and reg.status:
            query = query.where(getattr(reg.model, reg.status) == status)
        if reg.path == "cost-codes" and filters.get("mapped") is not None:
            query = query.where(
                reg.model.gl_account_code.is_not(None)
                if filters["mapped"]
                else reg.model.gl_account_code.is_(None)
            )
        for field, value in filters.items():
            if value is not None and hasattr(reg.model, field):
                query = query.where(getattr(reg.model, field) == value)
        total = await self.session.scalar(
            select(func.count()).select_from(query.order_by(None).subquery())
        )
        order = [getattr(reg.model, name) for name in reg.order] or [reg.model.created_at.desc()]
        rows = await self.session.scalars(
            query.order_by(*order, reg.model.id).limit(limit).offset(offset)
        )
        return rows.all(), int(total or 0)

    async def get(
        self,
        reg: Register,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        row_id: uuid.UUID,
    ) -> Any | None:
        return await self.session.scalar(
            select(reg.model).where(
                reg.model.id == row_id,
                reg.model.organization_id == organization_id,
                reg.model.project_id == project_id,
            )
        )

    async def next_number(
        self, model: type[Any], organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> int:
        current = await self.session.scalar(
            select(func.max(model.number)).where(
                model.organization_id == organization_id, model.project_id == project_id
            )
        )
        return (current or 0) + 1

    async def linked_mortgage_units(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, mortgage_id: uuid.UUID
    ) -> list[MortgageUnit]:
        rows = await self.session.scalars(
            select(MortgageUnit).where(
                MortgageUnit.organization_id == organization_id,
                MortgageUnit.project_id == project_id,
                MortgageUnit.mortgage_id == mortgage_id,
                MortgageUnit.released_at.is_(None),
            )
        )
        return list(rows.all())

    async def activity_predecessors(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, activity_id: uuid.UUID
    ) -> list[dict[str, Any]]:
        rows = await self.session.execute(
            select(
                m.ActivityDependency.predecessor_id,
                m.ActivityDependency.dependency_type,
                m.ActivityDependency.lag_days,
                m.ScheduleActivity.number,
                m.ScheduleActivity.name,
            )
            .join(
                m.ScheduleActivity,
                m.ScheduleActivity.id == m.ActivityDependency.predecessor_id,
            )
            .where(
                m.ActivityDependency.organization_id == organization_id,
                m.ActivityDependency.project_id == project_id,
                m.ActivityDependency.activity_id == activity_id,
            )
            .order_by(m.ScheduleActivity.number)
        )
        return [
            {
                "activity_id": row.predecessor_id,
                "dependency_type": row.dependency_type,
                "lag_days": row.lag_days,
                "code": f"ACT-{row.number:03d}",
                "name": row.name,
            }
            for row in rows
        ]
