"""The exception queue: one unresolved action per problem, resolved through the source.

A source reports a problem with a stable ``dedupe_key``; reporting it again finds the open item
instead of adding another, and a problem that comes back after it was resolved reopens the same
item. When the source finds the problem gone it resolves the item itself.
"""

import uuid
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.planhub.models import PlanningException


async def raise_issue(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    dedupe_key: str,
    code: str,
    message: str,
    severity: str,
    source_type: str,
    source_id: uuid.UUID,
    field: str | None = None,
    threshold: dict[str, Any] | None = None,
    owner_id: uuid.UUID | None = None,
    due_on: date | None = None,
) -> PlanningException:
    row = await session.scalar(
        select(PlanningException)
        .where(
            PlanningException.organization_id == organization_id,
            PlanningException.project_id == project_id,
            PlanningException.dedupe_key == dedupe_key,
        )
        .with_for_update()
    )
    if row is None:
        row = PlanningException(
            organization_id=organization_id,
            project_id=project_id,
            dedupe_key=dedupe_key[:200],
            code=code[:160],
            message=message[:2000],
            severity=severity,
            source_type=source_type,
            source_id=source_id,
            field=field,
            threshold=threshold or {},
            owner_id=owner_id,
            due_on=due_on,
            status="assigned" if owner_id else "open",
        )
        session.add(row)
        await session.flush()
        return row
    row.message = message[:2000]
    row.severity = severity
    row.threshold = threshold or row.threshold
    if row.status == "resolved":
        row.status = "assigned" if row.owner_id else "open"
        row.resolved_at = None
        row.resolved_by = None
        row.version += 1
    await session.flush()
    return row


async def resolve_issue(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    dedupe_key: str,
    actor_id: uuid.UUID | None = None,
) -> bool:
    """The source found the problem gone. True if an open item was closed."""
    row = await session.scalar(
        select(PlanningException)
        .where(
            PlanningException.organization_id == organization_id,
            PlanningException.project_id == project_id,
            PlanningException.dedupe_key == dedupe_key,
            PlanningException.status != "resolved",
        )
        .with_for_update()
    )
    if row is None:
        return False
    row.status = "resolved"
    row.resolved_at = datetime.now(UTC)
    row.resolved_by = actor_id
    row.version += 1
    await session.flush()
    return True
