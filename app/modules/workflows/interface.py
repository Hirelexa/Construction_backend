"""The approval workflows' public interface for other modules.

A module that asks for an approval reads the outcome here and applies it itself: the engine never
changes another module's records.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.workflows.choices import SUBJECT_LABELS, SubjectType
from app.modules.workflows.repository import WorkflowRepository
from app.modules.workflows.schemas import RequestIn, WorkflowSummary
from app.modules.workflows.service import WorkflowService, escalate_overdue


@dataclass(frozen=True)
class RequestFacts:
    id: uuid.UUID
    code: str
    reference: str
    status: str
    decided_at: datetime | None


async def workflow_summary(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> WorkflowSummary:
    return await WorkflowService(session).summary(organization_id, project_id)


async def latest_request(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    subject_type: SubjectType,
) -> RequestFacts | None:
    """The newest request of this kind, whatever its state, or None if there never was one."""
    for row in await WorkflowRepository(session).requests(organization_id, project_id):
        if row.subject_type == subject_type.value:
            return RequestFacts(
                id=row.id,
                code=f"AR-{row.number:03d}",
                reference=row.reference,
                status=row.status,
                decided_at=row.decided_at,
            )
    return None


async def workflow_id_for(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    subject_type: SubjectType,
) -> uuid.UUID | None:
    """The project's workflow for this kind of request, if it has one."""
    row = await WorkflowRepository(session).workflow_of_subject(
        organization_id, project_id, subject_type.value, except_id=None
    )
    return row.id if row else None


async def submit_request(
    session: AsyncSession,
    auth: AuthContext,
    client: ClientInfo,
    project_id: uuid.UUID,
    workflow_id: uuid.UUID,
    reference: str,
    note: str | None,
) -> RequestFacts:
    """Put something through a workflow, in the caller's name; commits like any other use case."""
    out = await WorkflowService(session).submit(
        auth, client, project_id, RequestIn(workflow_id=workflow_id, reference=reference, note=note)
    )
    return RequestFacts(
        id=out.id,
        code=out.code,
        reference=out.reference,
        status=out.status.value,
        decided_at=out.decided_at,
    )


__all__ = [
    "SUBJECT_LABELS",
    "RequestFacts",
    "SubjectType",
    "escalate_overdue",
    "latest_request",
    "submit_request",
    "workflow_id_for",
    "workflow_summary",
]
