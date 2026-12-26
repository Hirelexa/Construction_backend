"""Planning records and the approval engine: one binding table, one decision path.

A planning record (sales plan, marketing plan, billing batch, refund) is bound to the approval
request that decides it with an explicit row (record type, id and version). Whoever decides the
request, through ``/approval-requests/.../approve`` or through the record's own action, the same
workflow service runs (assigned level, no self-approval) and the same hook applies the outcome to
the record in the same transaction. A request is never matched to a record by its text reference.
"""

import uuid
from collections.abc import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, ForbiddenError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo, ModuleCaller
from app.modules.planhub.errors import ApprovalUnavailableError
from app.modules.planhub.models import PlanningApprovalBinding
from app.modules.workflows.hooks import Decision, register_decision_hook
from app.modules.workflows.interface import (
    RequestFacts,
    SubjectType,
    decide_request,
    request_status,
    submit_request_uncommitted,
    workflow_id_for,
)

# (session, auth, client, binding, outcome, comment): outcome is approved, returned or rejected.
Applier = Callable[
    [AsyncSession, AuthContext, ClientInfo, PlanningApprovalBinding, str, str | None],
    Awaitable[None],
]
_APPLIERS: dict[str, Applier] = {}


def register_applier(source_type: str, applier: Applier) -> None:
    """The module that owns a record type says how an approval outcome changes it."""
    _APPLIERS[source_type] = applier


async def has_workflow(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID, subject: SubjectType
) -> bool:
    return await workflow_id_for(session, organization_id, project_id, subject) is not None


async def request_approval(
    session: AsyncSession,
    auth: AuthContext,
    client: ClientInfo,
    project_id: uuid.UUID,
    *,
    subject: SubjectType,
    source_type: str,
    source_id: uuid.UUID,
    source_version: int,
    reference: str,
    note: str | None,
    workflow_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """Put this version of the record through its workflow and bind the two. No commit. A caller
    that resolved the workflow itself (a procurement policy pins one) passes ``workflow_id``."""
    if workflow_id is None:
        workflow_id = await workflow_id_for(session, auth.organization_id, project_id, subject)
    if workflow_id is None:
        raise ApprovalUnavailableError
    facts = await submit_request_uncommitted(
        session, auth, client, project_id, workflow_id, reference[:160], note
    )
    session.add(
        PlanningApprovalBinding(
            organization_id=auth.organization_id,
            project_id=project_id,
            approval_request_id=facts.id,
            source_type=source_type,
            source_id=source_id,
            source_version=source_version,
        )
    )
    await session.flush()
    return facts.id


async def bound_request(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    request_id: uuid.UUID,
    *,
    source_type: str,
    source_id: uuid.UUID,
    source_version: int,
) -> PlanningApprovalBinding:
    """The binding for this exact record version, or a conflict: a request bound to something else,
    or to an older version of the record, is never accepted for it."""
    binding = await session.scalar(
        select(PlanningApprovalBinding).where(
            PlanningApprovalBinding.organization_id == organization_id,
            PlanningApprovalBinding.project_id == project_id,
            PlanningApprovalBinding.approval_request_id == request_id,
        )
    )
    if (
        binding is None
        or binding.source_type != source_type
        or binding.source_id != source_id
        or binding.source_version != source_version
    ):
        raise ConflictError("This approval request is not for this version of the record.")
    return binding


async def decide_bound(
    session: AsyncSession,
    auth: AuthContext,
    client: ClientInfo,
    project_id: uuid.UUID,
    request_id: uuid.UUID,
    kind: str,
    comment: str | None,
) -> RequestFacts:
    """Decide through the approval engine; the registered applier changes the record. No commit."""
    return await decide_request(session, auth, client, project_id, request_id, kind, comment)


async def status_of(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID, request_id: uuid.UUID
) -> str | None:
    facts = await request_status(session, organization_id, project_id, request_id)
    return facts.status if facts else None


async def _on_decision(
    session: AsyncSession, auth: AuthContext, client: ClientInfo, decision: Decision
) -> None:
    binding = await session.scalar(
        select(PlanningApprovalBinding)
        .where(
            PlanningApprovalBinding.organization_id == decision.organization_id,
            PlanningApprovalBinding.approval_request_id == decision.request_id,
        )
        .with_for_update()
    )
    if binding is None or decision.status == "pending":
        return  # not a planning request, or an intermediate level: the record stays submitted
    applier = _APPLIERS.get(binding.source_type)
    if applier is None:
        raise ConflictError("Nothing is registered to apply this approval.")
    await applier(session, auth, client, binding, decision.status, decision.comment)


register_decision_hook(_on_decision)


async def route_decision(
    session: AsyncSession,
    caller: ModuleCaller,
    *,
    project_id: uuid.UUID,
    source_type: str,
    source_id: uuid.UUID,
    version: int,
    approval_request_id: uuid.UUID | None,
    submitted_by: uuid.UUID | None,
    kind: str,
    body_request_id: uuid.UUID | None,
    reason: str | None,
) -> bool:
    """One decision path for every planning record. With an approval request bound to this version
    the engine decides (and its hook changes the record): True. Without one, a different holder of
    the approve permission decides directly: False, and the caller applies the outcome itself."""
    if approval_request_id is not None:
        if body_request_id is None:
            raise UnprocessableError("Send the approval_request_id of this record's approval.")
        await bound_request(
            session,
            caller.organization_id,
            project_id,
            body_request_id,
            source_type=source_type,
            source_id=source_id,
            source_version=version,
        )
        if body_request_id != approval_request_id:
            raise ConflictError("That approval request is not this record's.")
        outcome = {"approve": "approved", "return": "returned", "reject": "rejected"}[kind]
        await decide_bound(
            session, caller.context, caller.client, project_id, body_request_id, outcome, reason
        )
        return True
    if submitted_by == caller.context.actor_id:
        raise ForbiddenError("You cannot decide something you submitted.")
    return False
