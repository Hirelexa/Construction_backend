"""Department scope: who may see which departments' money.

A person with rows in ``fpna_department_scopes`` sees only those departments (on every project, or on the
one the row names). A person with no rows is not limited (today's behaviour), and the
``fpna_access:all_departments`` grant (the Finance Head, the Administrator) is never limited. The limit is
applied where a department is known (budgets, movements, use, cash lines, insights, the dashboard,
approvals, lookups) and everything that mixes departments (forecasts, bank, debt, transfers, closes,
revenue, exports of those) is closed to a limited person as a whole, never filtered half way.
"""

import uuid
from typing import Annotated, Any

from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import SessionDep
from app.core.errors import ForbiddenError
from app.modules.auth.dependencies import ModuleCaller, require_module_caller
from app.modules.fpna.models import FpnaDepartmentScope

# The operations that apply the limit themselves. Any other operation is refused to a limited person.
DEPT_AWARE = frozenset(
    {
        "rc4GetContext", "rc4ListLookups", "rc4ListBudgets", "rc4GetBudget", "rc4PreviewBudget",
        "rc4CreateBudget", "rc4ActBudget", "rc4ReviseBudget", "rc4ListVersions", "rc4ListUtilization",
        "rc4ListAdjustments", "rc4GetAdjustment", "rc4PreviewAdjustment", "rc4CreateAdjustment",
        "rc4ActAdjustment", "rc4GetOverview", "rc4ListInsights", "rc4GetInsight", "rc4ReviewInsight",
        "rc4ListApprovals", "rc4ListCash", "rc4GetCash", "rc4CreateExport",
        "rc41ResolvePeople", "rc43MyScope",
    }
)  # fmt: skip


async def scope_of(
    session: AsyncSession, caller: ModuleCaller, project_id: uuid.UUID | None
) -> frozenset[uuid.UUID] | None:
    """The departments this person may see on the project, or None when not limited."""
    if caller.can("fpna_access:all_departments"):
        return None
    rows = (
        await session.execute(
            select(FpnaDepartmentScope.department_id, FpnaDepartmentScope.project_id).where(
                FpnaDepartmentScope.organization_id == caller.organization_id,
                FpnaDepartmentScope.user_id == caller.context.actor_id,
            )
        )
    ).all()
    if not rows:
        return None
    return frozenset(d for d, p in rows if p is None or p == project_id)


def scoped_gate(op_id: str, *needed: str, any_of: bool = False) -> Any:
    """The route's grant check, then the department rule: a limited person reaches only the operations
    that filter by department."""
    inner = require_module_caller("crm", *needed, any_of=any_of)

    async def check(caller: Annotated[ModuleCaller, inner], session: SessionDep) -> ModuleCaller:
        if op_id not in DEPT_AWARE and await scope_of(session, caller, None) is not None:
            raise ForbiddenError("This view covers more than your departments.")
        return caller

    return Depends(check)
