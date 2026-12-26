"""Helpers every orders-domain service module shares: issues, the decision caller, snapshots, the
dimension mapping and the lazy doors to the sourcing domain and the budget authority."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.dependencies import AuthContext, ClientInfo, ModuleCaller
from app.modules.procurement.common.caller import Rc5Caller
from app.modules.procurement.common.errors import BlockingIssuesError, DependencyUnavailableError
from app.modules.procurement.common.money import ZERO, m
from app.modules.procurement.contract import Rc5Amounts, Rc5Dim, Rc5Variance
from app.modules.procurement.orders.models import ProcurementSupplySnapshot

# The caller of the action now deciding (set around ``decide`` so the approval applier can use the
# deciding person's scope); a ContextVar is per request task and is always reset.
_DECIDING: ContextVar[Rc5Caller | None] = ContextVar("rc5_orders_deciding", default=None)


@contextmanager
def deciding(rc: Rc5Caller) -> Iterator[None]:
    token = _DECIDING.set(rc)
    try:
        yield
    finally:
        _DECIDING.reset(token)


def caller_for(
    auth: AuthContext, client: ClientInfo, project_id: uuid.UUID, op_id: str
) -> Rc5Caller:
    """The deciding person's caller when the decision came through our action route; otherwise
    (a decision taken from the shared approval inbox) a caller for the engine-verified decider with
    no grants, used only for project-scoped budget checks and history."""
    rc = _DECIDING.get()
    if (
        rc is not None
        and rc.project_id == project_id
        and rc.organization_id == auth.organization.id
    ):
        return rc
    actor = auth.actor_id
    module = ModuleCaller(context=auth, account_id=actor, permissions=frozenset(), client=client)
    return Rc5Caller(caller=module, project_id=project_id, op_id=op_id, departments=None)


def issue(
    code: str,
    message: str,
    *,
    severity: str = "block",
    line_key: uuid.UUID | None = None,
    expected: Any = None,
    observed: Any = None,
) -> Rc5Variance:
    return Rc5Variance(
        code=code,
        severity=severity,
        line_key=line_key,
        expected=None if expected is None else str(expected)[:500],
        observed=None if observed is None else str(observed)[:500],
        message=message[:500],
    )


def blocking(issues: list[Rc5Variance]) -> list[Rc5Variance]:
    return [i for i in issues if i.severity == "block"]


def refuse_blocking(issues: list[Rc5Variance]) -> None:
    hard = blocking(issues)
    if hard:
        raise BlockingIssuesError(
            hard[0].message, details=[i.model_dump(mode="json", exclude_none=True) for i in hard]
        )


def amounts(
    base: Decimal = ZERO,
    tax: Decimal = ZERO,
    charges: Decimal = ZERO,
    gross: Decimal = ZERO,
    *,
    committed: Decimal = ZERO,
    consumed: Decimal = ZERO,
    cleared: Decimal = ZERO,
    open: Decimal | None = None,
) -> Rc5Amounts:
    return Rc5Amounts(
        base=m(base),
        tax=m(tax),
        charges=m(charges),
        gross=m(gross),
        retention=m(ZERO),
        withheld=m(ZERO),
        advance_used=m(ZERO),
        net=m(gross),
        committed=m(committed),
        consumed=m(consumed),
        cleared=m(cleared),
        open=m(committed if open is None else open),
    )


def month_of(value: str) -> date:
    year, month = value.split("-")
    return date(int(year), int(month), 1)


def dim_columns(d: Rc5Dim | None) -> dict[str, Any]:
    if d is None:
        return {}
    return {
        "department_id": d.department_id,
        "cost_code_id": d.cost_code_id,
        "cost_center_id": d.cost_center_id,
        "budget_plan_id": d.budget_plan_id,
        "budget_line_key": d.budget_line_key,
        "budget_month": month_of(d.budget_month),
        "wbs_id": d.wbs_id,
        "boq_line_id": d.boq_line_id,
    }


def norm_reference(value: str) -> str:
    """A supplier delivery reference compared without case and spacing differences."""
    return " ".join(value.split()).casefold()[:500]


async def snapshot(
    session: AsyncSession, rc: Rc5Caller | None, kind: str, row: Any, reason: str | None
) -> None:
    session.add(
        ProcurementSupplySnapshot(
            organization_id=row.organization_id,
            project_id=row.project_id,
            kind=kind,
            record_id=row.id,
            version=row.version,
            status=row.status,
            data=row.data,
            reason=(reason or None) and reason[:1000],
            actor_id=rc.actor_id if rc else None,
        )
    )


# --- lazy doors to other domains (they may not be importable at module load) ---------------------


def sourcing() -> Any:
    try:
        from app.modules.procurement.sourcing import interface
    except ImportError as exc:  # pragma: no cover - the sourcing domain ships with this release
        raise DependencyUnavailableError("The sourcing domain is not available.") from exc
    return interface


def budget() -> Any:
    try:
        from app.modules.procurement.common import budget as module
    except ImportError as exc:  # pragma: no cover
        raise DependencyUnavailableError("Budget authority is not available.") from exc
    return module
