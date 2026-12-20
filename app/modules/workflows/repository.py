"""Data access only: no business rules, no commits. Every read takes the organization and the
project and filters on both; row level security is a second wall behind this one."""

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.workflows import choices as c
from app.modules.workflows import models as m

OPEN = (c.RequestStatus.PENDING.value, c.RequestStatus.RETURNED.value)


def _mine(model: Any, organization_id: uuid.UUID, project_id: uuid.UUID) -> tuple[Any, Any]:
    return (model.organization_id == organization_id, model.project_id == project_id)


class WorkflowRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, row: Any) -> None:
        self.session.add(row)
        await self.session.flush()

    async def delete(self, row: Any) -> None:
        await self.session.delete(row)
        await self.session.flush()

    async def next_number(
        self, model: Any, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> int:
        highest = await self.session.scalar(
            select(func.max(model.number)).where(*_mine(model, organization_id, project_id))
        )
        return (highest or 0) + 1

    # --- workflows ---------------------------------------------------------------------------

    async def workflow(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, workflow_id: uuid.UUID
    ) -> m.ApprovalWorkflow | None:
        return await self.session.scalar(
            select(m.ApprovalWorkflow).where(
                *_mine(m.ApprovalWorkflow, organization_id, project_id),
                m.ApprovalWorkflow.id == workflow_id,
            )
        )

    async def workflows(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> Sequence[m.ApprovalWorkflow]:
        rows = await self.session.scalars(
            select(m.ApprovalWorkflow)
            .where(*_mine(m.ApprovalWorkflow, organization_id, project_id))
            .order_by(m.ApprovalWorkflow.number)
        )
        return rows.all()

    async def search_workflows(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        *,
        text: str | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[m.ApprovalWorkflow], int]:
        model = m.ApprovalWorkflow
        conditions: list[ColumnElement[bool]] = list(_mine(model, organization_id, project_id))
        if text:
            pattern = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            conditions.append(
                or_(
                    model.name.ilike(pattern, escape="\\"),
                    model.source_module.ilike(pattern, escape="\\"),
                )
            )
        if status:
            conditions.append(model.status == status)
        total = (
            await self.session.scalar(select(func.count()).select_from(model).where(*conditions))
            or 0
        )
        rows = await self.session.scalars(
            select(model).where(*conditions).order_by(model.number).limit(limit).offset(offset)
        )
        return rows.all(), total

    async def workflow_of_subject(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        subject_type: str,
        *,
        except_id: uuid.UUID | None,
    ) -> m.ApprovalWorkflow | None:
        conditions = [
            *_mine(m.ApprovalWorkflow, organization_id, project_id),
            m.ApprovalWorkflow.subject_type == subject_type,
        ]
        if except_id is not None:
            conditions.append(m.ApprovalWorkflow.id != except_id)
        return await self.session.scalar(select(m.ApprovalWorkflow).where(*conditions))

    # --- levels ------------------------------------------------------------------------------

    async def level(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, level_id: uuid.UUID
    ) -> m.ApprovalLevel | None:
        return await self.session.scalar(
            select(m.ApprovalLevel).where(
                *_mine(m.ApprovalLevel, organization_id, project_id),
                m.ApprovalLevel.id == level_id,
            )
        )

    async def levels(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> Sequence[m.ApprovalLevel]:
        rows = await self.session.scalars(
            select(m.ApprovalLevel)
            .where(*_mine(m.ApprovalLevel, organization_id, project_id))
            .order_by(m.ApprovalLevel.workflow_id, m.ApprovalLevel.level_order)
        )
        return rows.all()

    async def level_taken(
        self, workflow_id: uuid.UUID, level_order: int, *, except_id: uuid.UUID | None
    ) -> bool:
        conditions = [
            m.ApprovalLevel.workflow_id == workflow_id,
            m.ApprovalLevel.level_order == level_order,
        ]
        if except_id is not None:
            conditions.append(m.ApprovalLevel.id != except_id)
        return (
            await self.session.scalar(select(m.ApprovalLevel.id).where(*conditions).limit(1))
            is not None
        )

    # --- requests ----------------------------------------------------------------------------

    async def request(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, request_id: uuid.UUID
    ) -> m.ApprovalRequest | None:
        return await self.session.scalar(
            select(m.ApprovalRequest).where(
                *_mine(m.ApprovalRequest, organization_id, project_id),
                m.ApprovalRequest.id == request_id,
            )
        )

    async def requests(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, status: str | None = None
    ) -> Sequence[m.ApprovalRequest]:
        conditions = list(_mine(m.ApprovalRequest, organization_id, project_id))
        if status:
            conditions.append(m.ApprovalRequest.status == status)
        rows = await self.session.scalars(
            select(m.ApprovalRequest).where(*conditions).order_by(m.ApprovalRequest.number.desc())
        )
        return rows.all()

    async def open_request_of(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, workflow_id: uuid.UUID
    ) -> m.ApprovalRequest | None:
        return await self.session.scalar(
            select(m.ApprovalRequest)
            .where(
                *_mine(m.ApprovalRequest, organization_id, project_id),
                m.ApprovalRequest.workflow_id == workflow_id,
                m.ApprovalRequest.status.in_(OPEN),
            )
            .limit(1)
        )

    async def requests_of_workflow(self, workflow_id: uuid.UUID) -> int:
        return (
            await self.session.scalar(
                select(func.count())
                .select_from(m.ApprovalRequest)
                .where(m.ApprovalRequest.workflow_id == workflow_id)
            )
            or 0
        )

    async def actions(
        self, organization_id: uuid.UUID, request_id: uuid.UUID
    ) -> Sequence[m.ApprovalAction]:
        rows = await self.session.scalars(
            select(m.ApprovalAction)
            .where(
                m.ApprovalAction.organization_id == organization_id,
                m.ApprovalAction.request_id == request_id,
            )
            .order_by(m.ApprovalAction.created_at, m.ApprovalAction.id)
        )
        return rows.all()

    async def overdue(self, now: datetime) -> Sequence[m.ApprovalRequest]:
        """Pending requests past their time that nobody has been told about yet. For the
        scheduled job: it looks across every organization."""
        rows = await self.session.scalars(
            select(m.ApprovalRequest).where(
                m.ApprovalRequest.status == c.RequestStatus.PENDING.value,
                m.ApprovalRequest.due_at < now,
                m.ApprovalRequest.escalated_at.is_(None),
            )
        )
        return rows.all()
