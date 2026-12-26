"""Who is calling, on which project, with which grants and departments.

``gate(op_id)`` is every RC5 route's dependency. It authenticates, requires the operation's literal
grant (or, on a ``dispatch_by_action`` route, any one of its individual keys; the exact key of the
chosen action is checked by the service with ``require_action``), requires the project to be in the
caller's organization and the caller to hold an active membership of it, and loads the caller's
department scope once. Services repeat the project and scope checks on every record they touch.

Department scope (RC4 final.2 semantics): ``all`` is the explicit all-departments grant; ``limited``
is a set of assigned departments; ``none`` (no assignment) opens no departmental money at all.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Any, Literal

from fastapi import Depends

from app.api.deps import SessionDep
from app.modules.auth.dependencies import (
    AuthContext,
    ClientInfo,
    ModuleCaller,
    require_module_caller,
)
from app.modules.fpna.interface import department_scope
from app.modules.planhub.interface import project_today, require_project
from app.modules.procurement.common.errors import (
    ActionForbiddenError,
    DepartmentScopeError,
    HiddenError,
)
from app.modules.procurement.ops import OPS
from app.modules.projects.interface import accounts_with_access

ScopeState = Literal["none", "limited", "all"]


@dataclass(frozen=True)
class Rc5Caller:
    caller: ModuleCaller
    project_id: uuid.UUID
    op_id: str
    # None: every department (the explicit grant). An empty set: no departmental access.
    departments: frozenset[uuid.UUID] | None

    @property
    def organization_id(self) -> uuid.UUID:
        return self.caller.organization_id

    @property
    def actor_id(self) -> uuid.UUID:
        actor = self.caller.context.actor_id
        if actor is None:  # pragma: no cover - a module caller always has an account
            raise ActionForbiddenError
        return actor

    @property
    def auth(self) -> AuthContext:
        return self.caller.context

    @property
    def client(self) -> ClientInfo:
        return self.caller.client

    @property
    def scope_state(self) -> ScopeState:
        if self.departments is None:
            return "all"
        return "limited" if self.departments else "none"

    def can(self, key: str) -> bool:
        return self.caller.can(key)

    def require(self, key: str) -> None:
        if not self.caller.can(key):
            raise ActionForbiddenError

    def action_key(self, op_id: str, action: str) -> str:
        """The exact key the contract names for this action of this operation."""
        key = OPS[op_id].actions.get(action)
        if key is None:
            raise ActionForbiddenError("That action does not exist for this record.")
        return key

    def may_act(self, op_id: str, action: str) -> bool:
        key = OPS[op_id].actions.get(action)
        return key is not None and self.caller.can(key)

    def require_action(self, op_id: str, action: str) -> None:
        """An act grant alone never submits, and a submit grant never decides."""
        self.require(self.action_key(op_id, action))

    def sees(self, department_id: uuid.UUID | None) -> bool:
        if self.departments is None:
            return True
        return department_id is not None and department_id in self.departments

    def sees_all(self, department_ids: Iterable[uuid.UUID | None]) -> bool:
        """A whole object is visible only if every department it holds is: never half a document."""
        if self.departments is None:
            return True
        return all(self.sees(d) for d in department_ids)

    def guard_departments(self, department_ids: Iterable[uuid.UUID | None]) -> None:
        if not self.sees_all(department_ids):
            raise DepartmentScopeError

    def hide_unless(self, visible: bool) -> None:
        if not visible:
            raise HiddenError


async def build_caller(
    session: Any, caller: ModuleCaller, project_id: uuid.UUID, op_id: str
) -> Rc5Caller:
    await require_project(session, caller.organization_id, project_id)
    if not await accounts_with_access(
        session, caller.organization_id, project_id, {caller.account_id}
    ):
        raise HiddenError
    departments = await department_scope(session, caller, project_id)
    return Rc5Caller(caller=caller, project_id=project_id, op_id=op_id, departments=departments)


def gate(op_id: str) -> Any:
    op = OPS[op_id]
    inner = (
        require_module_caller("crm", *op.any_of, any_of=True)
        if op.dispatch
        else require_module_caller("crm", op.permission)
    )

    async def check(
        project_id: uuid.UUID, caller: Annotated[ModuleCaller, inner], session: SessionDep
    ) -> Rc5Caller:
        return await build_caller(session, caller, project_id, op_id)

    return Depends(check)


async def today(session: Any, rc: Rc5Caller) -> date:
    """Today on the project's own calendar: every business date rule uses it."""
    return await project_today(session, rc.organization_id, rc.project_id)
