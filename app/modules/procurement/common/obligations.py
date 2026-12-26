# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""The obligation projection: one dated residual per obligation portion (RC4_Bridge wire rule 6).

A domain *replaces* the figures of a portion at source whenever its stage moves (an approved PR line
earmarks, the approved PO line converts that earmark into commitment, a posted invoice converts the
covered commitment into consumption and payable, a settlement records pending cash, an approved bank
match clears it). ``put`` writes the new figures and appends the before/after to the history; the
caller never adds stages together. Keys:

* ``pr:{requisition_id}:{line_key}``: earmark of an approved requisition line
* ``po:{order_id}:{line_key}`` (and ``po:{order_id}:{line_key}:{term_key}`` for split schedules):
  commitment, unbilled receipts and the order's remaining future cash
* ``inv:{invoice_id}:{line_key}`` / ``inv:{invoice_id}:retention`` / ``inv:{invoice_id}:withholding``:
  consumption, payable, recorded and cleared cash; retention and withholding carry their own timing
* ``adv:{advance_id}``: an advance (an early portion of an order schedule, never extra spend)

The figures obey: committed is open unconverted commitment; consumed includes billed authority
whatever was paid; unbilled is a subset of committed; payable is outstanding including recorded
pending; future_cash is the remaining cash of this portion. Nothing here commits.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.procurement.common.models import ProcurementObligation, ProcurementObligationEvent

FIGURES = (
    "planned",
    "earmarked",
    "committed",
    "consumed",
    "unbilled",
    "payable",
    "recorded",
    "cleared",
    "future_cash",
)
ZERO = Decimal(0)


@dataclass
class Portion:
    """The complete new state of one portion (every figure, not a delta)."""

    obligation_key: str
    source_kind: str
    source_id: uuid.UUID
    source_version: int
    line_key: uuid.UUID | None = None
    vendor_id: uuid.UUID | None = None
    department_id: uuid.UUID | None = None
    cost_center_id: uuid.UUID | None = None
    cost_code_id: uuid.UUID | None = None
    budget_plan_id: uuid.UUID | None = None
    budget_line_key: uuid.UUID | None = None
    budget_month: date | None = None
    timing: str = "principal"
    planned: Decimal = ZERO
    earmarked: Decimal = ZERO
    committed: Decimal = ZERO
    consumed: Decimal = ZERO
    unbilled: Decimal = ZERO
    payable: Decimal = ZERO
    recorded: Decimal = ZERO
    cleared: Decimal = ZERO
    future_cash: Decimal = ZERO
    expected_on: date | None = None
    due_on: date | None = None
    cash_id: uuid.UUID | None = None
    links: list[dict[str, Any]] = field(default_factory=list)
    closed: bool = False


def _state(row: ProcurementObligation) -> dict[str, Any]:
    return {f: str(getattr(row, f)) for f in FIGURES} | {
        "expected_on": row.expected_on and row.expected_on.isoformat(),
        "due_on": row.due_on and row.due_on.isoformat(),
        "closed": row.closed,
    }


async def get(
    session: AsyncSession, project_id: uuid.UUID, key: str, *, lock: bool = True
) -> ProcurementObligation | None:
    stmt = select(ProcurementObligation).where(
        ProcurementObligation.project_id == project_id, ProcurementObligation.obligation_key == key
    )
    return await session.scalar(stmt.with_for_update() if lock else stmt)


async def put(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    portion: Portion,
    *,
    event: str,
    actor_id: uuid.UUID | None,
) -> ProcurementObligation:
    """Replace the portion's figures (locked) and append the change. An event about an older source
    version than the one already applied is ignored, so a late arrival never overwrites newer work."""
    for f in FIGURES:
        if getattr(portion, f) < 0:
            raise ValueError(f"{f} cannot be negative")
    row = await get(session, project_id, portion.obligation_key)
    before: dict[str, Any] = {}
    if row is None:
        row = ProcurementObligation(
            organization_id=organization_id,
            project_id=project_id,
            obligation_key=portion.obligation_key,
            source_kind=portion.source_kind,
            source_id=portion.source_id,
            source_version=portion.source_version,
            version=0,
            planned_on=portion.expected_on,
        )
        session.add(row)
    else:
        if (row.source_kind, row.source_id) == (portion.source_kind, portion.source_id) and (
            portion.source_version < row.source_version
        ):
            return row
        before = _state(row)
    for name in (
        "source_kind",
        "source_id",
        "source_version",
        "line_key",
        "vendor_id",
        "department_id",
        "cost_center_id",
        "cost_code_id",
        "budget_plan_id",
        "budget_line_key",
        "budget_month",
        "timing",
        *FIGURES,
        "expected_on",
        "due_on",
        "cash_id",
        "links",
        "closed",
    ):
        setattr(row, name, getattr(portion, name))
    if row.planned_on is None:
        row.planned_on = portion.expected_on
    row.version = (row.version or 0) + 1
    await session.flush()
    session.add(
        ProcurementObligationEvent(
            organization_id=organization_id,
            project_id=project_id,
            obligation_id=row.id,
            obligation_key=row.obligation_key,
            version=row.version,
            source_kind=portion.source_kind,
            source_id=portion.source_id,
            source_version=portion.source_version,
            event=event[:40],
            before=before,
            after=_state(row),
            actor_id=actor_id,
        )
    )
    return row


async def by_prefix(
    session: AsyncSession,
    project_id: uuid.UUID,
    prefix: str,
    *,
    lock: bool = True,
    limit: int = 500,
) -> list[ProcurementObligation]:
    """The portions of one source (``po:{id}:``), oldest key first; bounded."""
    stmt = (
        select(ProcurementObligation)
        .where(
            ProcurementObligation.project_id == project_id,
            ProcurementObligation.obligation_key.startswith(prefix, autoescape=True),
        )
        .order_by(ProcurementObligation.obligation_key)
        .limit(limit)
    )
    return list(await session.scalars(stmt.with_for_update() if lock else stmt))
