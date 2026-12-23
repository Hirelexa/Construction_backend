"""The approval workflows' public interface for other modules.

A module that asks for an approval reads the outcome here and applies it itself: the engine never
changes another module's records.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.workflows.choices import SUBJECT_LABELS, SubjectType, WorkflowStatus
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


async def usable_workflow_id_for(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    subject_type: SubjectType,
) -> uuid.UUID | None:
    """The project's workflow for this kind of request when it can take one now: active, with
    at least one approval level. None when there is none, or it is a draft or has no levels."""
    repo = WorkflowRepository(session)
    row = await repo.workflow_of_subject(
        organization_id, project_id, subject_type.value, except_id=None
    )
    if row is None or row.status != WorkflowStatus.ACTIVE.value:
        return None
    levels = await repo.levels(organization_id, project_id)
    return row.id if any(lv.workflow_id == row.id for lv in levels) else None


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


async def decide_request(
    session: AsyncSession,
    auth: AuthContext,
    client: ClientInfo,
    project_id: uuid.UUID,
    request_id: uuid.UUID,
    kind: str,
    comment: str | None,
) -> RequestFacts:
    """Approve, return or reject in the caller's name, without committing: the caller saves the
    decision together with the record it decides. The same checks as the approvals screen apply
    (assigned level, no self-approval, comment rules), because it is the same service."""
    from app.modules.workflows.choices import ActionKind

    out = await WorkflowService(session).decide(
        auth, client, project_id, request_id, ActionKind(kind), comment, commit=False
    )
    return RequestFacts(
        id=out.id,
        code=out.code,
        reference=out.reference,
        status=out.status.value,
        decided_at=out.decided_at,
    )


async def submit_request_uncommitted(
    session: AsyncSession,
    auth: AuthContext,
    client: ClientInfo,
    project_id: uuid.UUID,
    workflow_id: uuid.UUID,
    reference: str,
    note: str | None,
) -> RequestFacts:
    """Like ``submit_request`` but leaves the commit to the caller."""
    out = await WorkflowService(session).submit(
        auth,
        client,
        project_id,
        RequestIn(workflow_id=workflow_id, reference=reference, note=note),
        commit=False,
    )
    return RequestFacts(
        id=out.id,
        code=out.code,
        reference=out.reference,
        status=out.status.value,
        decided_at=out.decided_at,
    )


async def request_status(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID, request_id: uuid.UUID
) -> RequestFacts | None:
    row = await WorkflowRepository(session).request(organization_id, project_id, request_id)
    if row is None:
        return None
    return RequestFacts(
        id=row.id,
        code=f"AR-{row.number:03d}",
        reference=row.reference,
        status=row.status,
        decided_at=row.decided_at,
    )


__all__ = [
    "SUBJECT_LABELS",
    "RequestFacts",
    "SubjectType",
    "decide_request",
    "escalate_overdue",
    "latest_request",
    "request_status",
    "submit_request",
    "submit_request_uncommitted",
    "usable_workflow_id_for",
    "workflow_id_for",
    "workflow_summary",
]
