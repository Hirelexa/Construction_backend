# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""RC4 Final 2 adapters: the only door from procurement to budgets, period locks, cash and forecasts.

RC4 stays the owner of budget authority (the locked monthly plan line), closed periods, actual cash,
bank rows and matches, and forecast jobs. Procurement reads and writes them only through these
functions, which call the FP&A module's public interface:

* ``headroom``: authority still available on each (plan, line, month), before RC5's own effects;
  procurement subtracts its open earmarks, commitments and consumption from the obligation projection.
* ``locked_through`` / ``assert_open``: closed months refuse every RC5 effect dated in them.
* ``record_cash`` / ``reverse_cash``: a posted settlement becomes an RC4 *recorded* (pending) cash
  row; RC4 bank matching alone clears it. ``cash_state`` reads what approved matches cleared, with the
  durable match history; AP never clears itself.
* ``mark_forecasts_stale``: a source changed; the existing forecast sweep queues fresh runs.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.fpna import interface as fpna


@dataclass(frozen=True)
class LineKey:
    budget_plan_id: uuid.UUID
    budget_line_key: uuid.UUID
    month: date  # first day of the budget month


@dataclass(frozen=True)
class Headroom:
    available: Decimal | None  # None: the line, month or plan is not usable (see reason)
    department_id: uuid.UUID | None
    frozen: bool
    reason: str | None


@dataclass(frozen=True)
class BankMatch:
    match_id: uuid.UUID
    version: int
    status: str
    bank_row_id: uuid.UUID | None
    bank_txn_date: date | None
    amount: Decimal
    reversal_of: uuid.UUID | None
    approval_id: uuid.UUID | None


@dataclass(frozen=True)
class CashState:
    cash_id: uuid.UUID
    stage: str  # recorded | cleared | reversed
    amount: Decimal
    cleared: Decimal  # only active approved allocations
    matches: list[BankMatch] = field(default_factory=list)
    history_available: bool = True


async def headroom(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID, keys: list[LineKey]
) -> dict[LineKey, Headroom]:
    return await fpna.line_headroom(session, organization_id, project_id, keys)


async def locked_through(session: AsyncSession, project_id: uuid.UUID) -> date | None:
    return await fpna.locked_through(session, project_id)


async def assert_open(session: AsyncSession, project_id: uuid.UUID, days: list[date]) -> None:
    """Refuse (409 locked_period) when any date falls in a closed month."""
    await fpna.assert_dates_open(session, project_id, days)


async def record_cash(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    *,
    obligation_key: str,
    source: dict[str, object],
    amount: Decimal,
    paid_on: date,
    bank_ref: str,
    dimensions: dict[str, object] | None,
) -> uuid.UUID:
    """The pending (recorded) outflow of one settlement line, in RC4's cash register. Returns the
    RC4 cash id. Idempotent per obligation key."""
    return await fpna.record_supplier_cash(
        session,
        organization_id,
        project_id,
        obligation_key=obligation_key,
        source=source,
        amount=amount,
        paid_on=paid_on,
        bank_ref=bank_ref,
        dimensions=dimensions,
    )


async def reverse_cash(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID, cash_id: uuid.UUID
) -> None:
    """Reverse a recorded settlement's cash. Refused while an approved bank match is active: the
    match is reversed first, in RC4."""
    await fpna.reverse_supplier_cash(session, organization_id, project_id, cash_id)


async def cash_state(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    cash_ids: list[uuid.UUID],
) -> dict[uuid.UUID, CashState]:
    return await fpna.supplier_cash_state(session, organization_id, project_id, cash_ids)


async def mark_forecasts_stale(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> int:
    return await fpna.refresh_fpna_forecasts(session, organization_id, project_id)
