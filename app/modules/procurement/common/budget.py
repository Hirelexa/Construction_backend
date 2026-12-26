# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Budget authority of a procurement effect, previewed and rechecked under lock (RC4_Bridge rule 5).

``available_before`` is the RC4 headroom of the locked monthly line (procurement commitments and
billed consumption are already part of it, read from the obligation projection) less the open
earmarks of approved requisitions, which only procurement holds. Each effect then moves one bucket:
``available_before - earmark_delta - commitment_delta - consumption_delta = available_after``.
A conversion (earmark to commitment, commitment to consumption) is a negative delta in one bucket
and the same positive delta in the next, so the line's availability does not move twice. Cash is
never moved by a preview (``cash_delta`` is zero). No budget adjustment is ever made here.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.procurement.common import rc4
from app.modules.procurement.common.caller import Rc5Caller
from app.modules.procurement.common.models import ProcurementObligation
from app.modules.procurement.common.money import ZERO, m
from app.modules.procurement.contract import Rc5BudgetSlice, Rc5Variance


@dataclass(frozen=True)
class Effect:
    department_id: uuid.UUID
    budget_plan_id: uuid.UUID
    budget_line_key: uuid.UUID
    month: date
    earmark_delta: Decimal = ZERO
    commitment_delta: Decimal = ZERO
    consumption_delta: Decimal = ZERO


def month_of(value: str | date) -> date:
    """``YYYY-MM`` (the contract's budget_month) or a date, as the first day of the month."""
    if isinstance(value, date):
        return date(value.year, value.month, 1)
    year, month = value.split("-")
    return date(int(year), int(month), 1)


async def lock_lines(session: AsyncSession, project_id: uuid.UUID, keys: list[rc4.LineKey]) -> None:
    """Serialize consumers of the same lines (stable order, transaction scoped) before capacity is
    checked and taken, so two approvals cannot both use the last of a line."""
    for k in sorted(
        set(keys), key=lambda x: (str(x.budget_plan_id), str(x.budget_line_key), x.month)
    ):
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"rc5-budget:{project_id}:{k.budget_plan_id}:{k.budget_line_key}:{k.month}"},
        )


async def _open_earmarks(
    session: AsyncSession, project_id: uuid.UUID, keys: list[rc4.LineKey]
) -> dict[rc4.LineKey, Decimal]:
    out: dict[rc4.LineKey, Decimal] = defaultdict(lambda: ZERO)
    if not keys:
        return out
    rows = await session.execute(
        select(
            ProcurementObligation.budget_plan_id,
            ProcurementObligation.budget_line_key,
            ProcurementObligation.budget_month,
            func.sum(ProcurementObligation.earmarked),
        )
        .where(
            ProcurementObligation.project_id == project_id,
            ProcurementObligation.budget_line_key.in_({k.budget_line_key for k in keys}),
            ProcurementObligation.closed.is_(False),
        )
        .group_by(
            ProcurementObligation.budget_plan_id,
            ProcurementObligation.budget_line_key,
            ProcurementObligation.budget_month,
        )
    )
    for plan, line, month, amount in rows:
        if plan is not None and line is not None and month is not None:
            out[rc4.LineKey(plan, line, month)] += Decimal(amount or 0)
    return out


async def authority_changes(
    session: AsyncSession, rc: Rc5Caller, effects: list[Effect], *, lock: bool = False
) -> list[Rc5BudgetSlice]:
    """One row per affected line and month (effects on the same line are added up)."""
    merged: dict[tuple[uuid.UUID, rc4.LineKey], list[Decimal]] = {}
    for e in effects:
        key = (e.department_id, rc4.LineKey(e.budget_plan_id, e.budget_line_key, month_of(e.month)))
        acc = merged.setdefault(key, [ZERO, ZERO, ZERO])
        acc[0] += e.earmark_delta
        acc[1] += e.commitment_delta
        acc[2] += e.consumption_delta
    keys = [k for _, k in merged]
    if lock:
        await lock_lines(session, rc.project_id, keys)
    room = await rc4.headroom(session, rc.organization_id, rc.project_id, keys)
    earmarked = await _open_earmarks(session, rc.project_id, keys)
    out = []
    for (dept, k), (ear, com, con) in sorted(
        merged.items(), key=lambda x: (str(x[0][1].budget_line_key), x[0][1].month)
    ):
        h = room.get(k)
        before = (h.available if h and h.available is not None else ZERO) - earmarked[k]
        out.append(
            Rc5BudgetSlice(
                department_id=dept,
                budget_line_key=k.budget_line_key,
                available_before=m(before),
                earmark_delta=m(ear),
                commitment_delta=m(com),
                consumption_delta=m(con),
                available_after=m(before - ear - com - con),
                cash_delta=m(ZERO),
            )
        )
    return out


async def check_authority(
    session: AsyncSession, rc: Rc5Caller, effects: list[Effect], *, lock: bool = False
) -> tuple[list[Rc5BudgetSlice], list[Rc5Variance]]:
    """The preview rows and the blocking issues: a line that is not usable (inactive plan, closed
    month, unknown line, a department other than the line's), and any line left below zero by an
    increase. A pure conversion or a release never blocks."""
    slices = await authority_changes(session, rc, effects, lock=lock)
    keys = [rc4.LineKey(e.budget_plan_id, e.budget_line_key, month_of(e.month)) for e in effects]
    room = await rc4.headroom(session, rc.organization_id, rc.project_id, keys)
    issues: list[Rc5Variance] = []
    for e, k in zip(effects, keys, strict=True):
        h = room.get(k)
        if h is None or h.available is None:
            issues.append(
                Rc5Variance(
                    code="budget_line_unusable",
                    severity="block",
                    message=(h.reason if h else None) or "The budget line cannot be used.",
                )
            )
        elif h.department_id is not None and h.department_id != e.department_id:
            issues.append(
                Rc5Variance(
                    code="budget_department_mismatch",
                    severity="block",
                    message="The department is not the budget line's department.",
                )
            )
    for s in slices:
        increase = (
            Decimal(s.earmark_delta) + Decimal(s.commitment_delta) + Decimal(s.consumption_delta)
        )
        if increase > 0 and Decimal(s.available_after) < 0:
            issues.append(
                Rc5Variance(
                    code="budget_exceeded",
                    severity="block",
                    expected=s.available_before,
                    observed=m(increase),
                    message="Not enough budget authority on this line and month. Request a budget change through RC4.",
                )
            )
    return slices, issues
