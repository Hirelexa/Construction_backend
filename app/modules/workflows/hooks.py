"""What other modules do when an approval request reaches a decision.

A module that asks for approvals registers one hook here. The decision (approve, return, reject)
calls every hook in the same transaction, after the request row is updated and before it commits,
so the approved record and the approval can never disagree. The engine itself still never changes
another module's records: the hook does, in the module that owns them.
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.dependencies import AuthContext, ClientInfo


@dataclass(frozen=True)
class Decision:
    organization_id: uuid.UUID
    project_id: uuid.UUID
    request_id: uuid.UUID
    subject_type: str
    status: str  # pending (an intermediate level approved), approved, returned or rejected
    comment: str | None


DecisionHook = Callable[[AsyncSession, AuthContext, ClientInfo, Decision], Awaitable[None]]
_HOOKS: list[DecisionHook] = []


def register_decision_hook(hook: DecisionHook) -> None:
    if hook not in _HOOKS:
        _HOOKS.append(hook)


async def fire_decision(
    session: AsyncSession, auth: AuthContext, client: ClientInfo, decision: Decision
) -> None:
    for hook in _HOOKS:
        await hook(session, auth, client, decision)
