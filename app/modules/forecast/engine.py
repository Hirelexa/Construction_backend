"""The cash flow arithmetic. Pure: no database, no clock.

One economic obligation is one line, however many documents describe it (an invoice, the demand
letter that proposes it and the schedule stage it comes from are a single obligation). What has
already been paid is actual; what is left is expected, with its own date or no date at all. A line
without a date is *unscheduled* and one after the last day shown is *outside the range*: neither is
pushed into the last period, and neither is hidden.

A period is a half-open range of days, ``start`` up to but not including ``end``. Closing is opening
plus net and carries forward; closing balances are never added across periods. Where the opening
balance or the outflows are not known, the figures that depend on them are ``None``: unknown is not
zero.
"""

import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

CENT = Decimal("0.01")
HUNDRED = Decimal(100)
IN_STAGES = ("booking", "aos", "clp", "other_receipts", "financing_in")
CUSTOMER_STAGES = ("booking", "aos", "clp")
Direction = Literal["in", "out"]
Basis = Literal["actual", "expected", "unscheduled", "outside_range"]
NAMESPACE = uuid.UUID("5d9c1f0e-6f7a-4c52-9b0a-0b0b5a5a0003")


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Obligation:
    """Something owed to or by the project, whole, with how much of it is already settled."""

    id: uuid.UUID
    direction: Direction
    stage: str
    source_type: str
    source_id: uuid.UUID
    amount: Decimal
    settled: Decimal = Decimal(0)
    contract_due_on: date | None = None
    expected_on: date | None = None  # when the rest is expected; None: no date yet
    actual_on: date | None = None  # when the settled part moved
    source_version: int = 1
    booking_id: uuid.UUID | None = None
    tower_id: uuid.UUID | None = None
    replaces_id: uuid.UUID | None = None
    explanation: str = ""
    cohort: date | None = None
    # A line that is cash already (a receipt) is actual by itself: it has no "remaining".
    is_cash: bool = False
    # Outflows: how far the money has got (planned ... scheduled, overdue).
    category: str | None = None
    # The date the plan or schedule gave, before any rolling forecast moved the expected date.
    planned_on: date | None = None
    # Procurement (RC5) lines name their budget line themselves: the line's (department, cost
    # centre, category, campaign) and the budget month, used instead of a source mapping.
    dims: tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID | None] | None = None
    budget_month: date | None = None


@dataclass(frozen=True)
class Entry:
    id: uuid.UUID
    obligation_id: uuid.UUID
    source_type: str
    source_id: uuid.UUID
    source_version: int
    stage: str
    direction: Direction
    amount: Decimal
    contract_due_on: date | None
    expected_on: date | None
    actual_on: date | None
    remaining: Decimal
    booking_id: uuid.UUID | None
    tower_id: uuid.UUID | None
    replaces_id: uuid.UUID | None
    explanation: str
    basis: Basis
    cohort: date | None
    category: str | None = None


def _entry_id(forecast_id: uuid.UUID, obligation: uuid.UUID, basis: str) -> uuid.UUID:
    return uuid.uuid5(NAMESPACE, f"{forecast_id}:{obligation}:{basis}")


def entries_of(
    obligations: Iterable[Obligation], *, forecast_id: uuid.UUID, date_from: date, date_to: date
) -> list[Entry]:
    """Split each obligation into what is settled (actual) and what remains (expected, unscheduled
    or outside the range). Cash that has moved is actual only when it falls inside the range."""
    out: list[Entry] = []
    for ob in obligations:
        remaining = max(Decimal(0), ob.amount - ob.settled)
        settled = min(ob.settled, ob.amount) if not ob.is_cash else ob.amount
        common = {
            "obligation_id": ob.id,
            "source_type": ob.source_type,
            "source_id": ob.source_id,
            "source_version": ob.source_version,
            "stage": ob.stage,
            "direction": ob.direction,
            "contract_due_on": ob.contract_due_on,
            "booking_id": ob.booking_id,
            "tower_id": ob.tower_id,
            "replaces_id": ob.replaces_id,
            "cohort": ob.cohort,
        }
        if ob.is_cash:
            out.append(
                Entry(
                    id=_entry_id(forecast_id, ob.id, "actual"),
                    amount=money(settled),
                    expected_on=None,
                    actual_on=ob.actual_on,
                    remaining=Decimal("0.00"),
                    explanation=ob.explanation,
                    basis="actual",
                    **{**common, "category": "actual"},  # type: ignore[arg-type]
                )
            )
            continue
        if settled > 0:
            out.append(
                Entry(
                    id=_entry_id(forecast_id, ob.id, "actual"),
                    amount=money(settled),
                    expected_on=None,
                    actual_on=ob.actual_on,
                    remaining=money(remaining),
                    explanation=ob.explanation or "settled",
                    basis="actual",
                    **{**common, "category": "actual"},  # type: ignore[arg-type]
                )
            )
        if remaining > 0:
            when = ob.expected_on
            if when is None:
                basis: Basis = "unscheduled"
            elif not date_from <= when < date_to:
                basis = "outside_range"
            else:
                basis = "expected"
            out.append(
                Entry(
                    id=_entry_id(forecast_id, ob.id, basis),
                    amount=money(remaining),
                    expected_on=when,
                    actual_on=None,
                    remaining=money(remaining),
                    explanation=ob.explanation,
                    basis=basis,
                    **{
                        **common,
                        "category": ob.category or ("planned" if ob.direction == "out" else None),
                    },  # type: ignore[arg-type]
                )
            )
    return out


# --- periods --------------------------------------------------------------------------------------


def boundaries(date_from: date, date_to: date, grain: str) -> list[tuple[date, date]]:
    """Consecutive [start, end) ranges covering [date_from, date_to), cut at calendar boundaries
    (weeks start on Monday)."""
    out: list[tuple[date, date]] = []
    cursor = date_from
    while cursor < date_to:
        if grain == "day":
            nxt = cursor + timedelta(days=1)
        elif grain == "week":
            nxt = cursor + timedelta(days=7 - cursor.weekday())
        elif grain == "month":
            nxt = _first_after_month(cursor, 1)
        elif grain == "quarter":
            nxt = _first_after_month(date(cursor.year, ((cursor.month - 1) // 3) * 3 + 1, 1), 3)
        else:  # year
            nxt = date(cursor.year + 1, 1, 1)
        out.append((cursor, min(nxt, date_to)))
        cursor = min(nxt, date_to)
    return out


def _first_after_month(start: date, months: int) -> date:
    index = start.year * 12 + start.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


@dataclass(frozen=True)
class PeriodOut:
    start: date
    end: date
    opening: Decimal | None
    by_stage: dict[str, Decimal]
    total_in: Decimal
    total_out: Decimal | None
    net: Decimal | None
    closing: Decimal | None
    restricted: Decimal | None
    available: Decimal | None
    reserve: Decimal
    gap: Decimal | None
    issues: tuple[str, ...] = ()


@dataclass
class Totals:
    total_in: Decimal | None = None
    total_out: Decimal | None = None
    net: Decimal | None = None
    closing: Decimal | None = None
    unscheduled_in: Decimal = Decimal(0)
    unscheduled_out: Decimal = Decimal(0)
    outside_range_in: Decimal = Decimal(0)
    outside_range_out: Decimal = Decimal(0)


@dataclass
class Result:
    periods: list[PeriodOut] = field(default_factory=list)
    totals: Totals = field(default_factory=Totals)


def compute_periods(
    entries: Sequence[Entry],
    *,
    date_from: date,
    date_to: date,
    grain: str,
    opening: Decimal | None,
    reserve: Decimal,
    restricted_percent: Decimal = Decimal(0),
    outflows_known: bool = True,
    issues: Sequence[str] = (),
) -> Result:
    """Opening, inflows by stage, outflows, net, closing, restricted, available and gap for every
    period. A period's opening is the previous closing; the first one is the anchored opening."""
    windows = boundaries(date_from, date_to, grain)
    by_window: dict[int, list[Entry]] = defaultdict(list)
    result = Result()
    for e in entries:
        when = (
            e.actual_on if e.basis == "actual" else e.expected_on if e.basis == "expected" else None
        )
        if e.basis == "unscheduled":
            _tally(result.totals, e, "unscheduled")
        elif e.basis == "outside_range":
            _tally(result.totals, e, "outside_range")
        elif when is not None:
            for i, (start, end) in enumerate(windows):
                if start <= when < end:
                    by_window[i].append(e)
                    break
    running = opening
    total_in = Decimal(0)
    total_out = Decimal(0)
    for i, (start, end) in enumerate(windows):
        rows = by_window.get(i, [])
        stages = {s: Decimal(0) for s in IN_STAGES}
        for e in rows:
            if e.direction == "in":
                stages[e.stage if e.stage in stages else "other_receipts"] += e.amount
        inflow = sum(stages.values(), Decimal(0))
        outflow = (
            sum((e.amount for e in rows if e.direction == "out"), Decimal(0))
            if outflows_known
            else None
        )
        net = inflow - outflow if outflow is not None else None
        closing = running + net if running is not None and net is not None else None
        restricted = (
            money(max(Decimal(0), closing) * restricted_percent / HUNDRED)
            if closing is not None
            else None
        )
        available = closing - restricted if closing is not None and restricted is not None else None
        gap = max(Decimal(0), reserve - available) if available is not None else None
        result.periods.append(
            PeriodOut(
                start=start,
                end=end,
                opening=running,
                by_stage={k: money(v) for k, v in stages.items()},
                total_in=money(inflow),
                total_out=money(outflow) if outflow is not None else None,
                net=money(net) if net is not None else None,
                closing=money(closing) if closing is not None else None,
                restricted=restricted,
                available=money(available) if available is not None else None,
                reserve=reserve,
                gap=money(gap) if gap is not None else None,
                issues=tuple(issues),
            )
        )
        running = closing
        total_in += inflow
        total_out += outflow or Decimal(0)
    t = result.totals
    t.total_in = money(total_in)
    t.total_out = money(total_out) if outflows_known else None
    t.net = money(total_in - total_out) if outflows_known else None
    t.closing = result.periods[-1].closing if result.periods else opening
    return result


def _tally(totals: Totals, e: Entry, kind: str) -> None:
    if kind == "unscheduled":
        if e.direction == "in":
            totals.unscheduled_in += e.amount
        else:
            totals.unscheduled_out += e.amount
    elif e.direction == "in":
        totals.outside_range_in += e.amount
    else:
        totals.outside_range_out += e.amount


@dataclass(frozen=True)
class Funding:
    peak_gap: Decimal | None
    first_breach: date | None
    minimum_available: Decimal | None


def funding_of(periods: Sequence[PeriodOut]) -> Funding:
    """Where the reserve is first broken, how deep the worst shortfall goes and the lowest balance
    available. Unknown periods are skipped, and all-unknown gives no answer (not zero)."""
    known = [p for p in periods if p.available is not None and p.gap is not None]
    if not known:
        return Funding(None, None, None)
    breach = next((p.start for p in known if p.gap and p.gap > 0), None)
    return Funding(
        peak_gap=max(p.gap for p in known if p.gap is not None),
        first_breach=breach,
        minimum_available=min(p.available for p in known if p.available is not None),
    )


# --- scenarios ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Assumptions:
    price_multiplier: Decimal = Decimal(1)
    cost_multiplier: Decimal = Decimal(1)
    collection_lag_days: int = 0
    loan_lag_days: int = 0
    milestone_delay_days: int = 0
    payable_shift_days: int = 0
    cancellation: Decimal = Decimal(0)  # percent of future planned receipts that fall away
    financing: Decimal = Decimal(0)


def apply_scenario(
    obligations: Iterable[Obligation], a: Assumptions, *, as_of: date
) -> list[Obligation]:
    """What the same facts look like under a scenario. Only the *expected* part moves: what is
    settled and every contract date stay as they are, and nothing is written back."""
    out: list[Obligation] = []
    for ob in obligations:
        if ob.is_cash:
            out.append(ob)
            continue
        remaining = ob.amount - ob.settled
        planned = ob.source_type == "sales_plan"
        shift = a.milestone_delay_days if ob.stage in ("clp",) else 0
        if ob.direction == "in":
            shift += a.collection_lag_days
            if ob.source_type == "customer_loan":
                shift += a.loan_lag_days
        else:
            shift += a.payable_shift_days
        when = (
            ob.expected_on + timedelta(days=shift)
            if ob.expected_on and remaining > 0
            else ob.expected_on
        )
        amount = ob.amount
        if ob.direction == "in" and planned:
            keep = (HUNDRED - a.cancellation) / HUNDRED
            amount = money(ob.amount * a.price_multiplier * keep)
        elif ob.direction == "out" and remaining > 0:
            amount = money(ob.settled + remaining * a.cost_multiplier)
        out.append(replace(ob, amount=amount, expected_on=when))
    if a.financing > 0:
        out.append(
            Obligation(
                id=uuid.uuid5(NAMESPACE, f"scenario-financing:{as_of}"),
                direction="in",
                stage="financing_in",
                source_type="scenario",
                source_id=uuid.uuid5(NAMESPACE, "scenario"),
                amount=a.financing,
                expected_on=as_of,
                explanation="Financing assumed by the scenario",
            )
        )
    return out


def outflow_chain(
    line_id: uuid.UUID,
    *,
    stage: str,
    estimate: Decimal,
    committed: Decimal,
    invoiced: Decimal,
    paid: Decimal,
    paid_on: date | None,
    payable_on: date | None,
    commitment_on: date | None,
    estimate_on: date | None,
    source_type: str = "budget_line",
) -> list[Obligation]:
    """One economic outflow seen through its stages: estimate, then purchase order or work order,
    then accepted invoice, then payment. Each rupee is counted once, at the furthest stage it has
    reached: what was paid is actual; what is invoiced and unpaid is payable; what is committed but
    not invoiced is still to come; what is only estimated is the estimate's residual."""
    paid = min(paid, invoiced) if invoiced else paid
    payable = max(Decimal(0), invoiced - paid)
    to_invoice = max(Decimal(0), committed - invoiced)
    residual = max(Decimal(0), estimate - max(committed, invoiced))
    parts: list[tuple[str, Decimal, date | None, str]] = [
        ("payable", payable, payable_on, "accepted invoice, not yet paid"),
        ("committed", to_invoice, commitment_on, "committed (order), not yet invoiced"),
        ("residual", residual, estimate_on, "estimate not yet committed"),
    ]
    out: list[Obligation] = []
    if paid > 0:
        out.append(
            Obligation(
                id=uuid.uuid5(NAMESPACE, f"{line_id}:paid"),
                direction="out",
                stage=stage,
                source_type=source_type,
                source_id=line_id,
                amount=money(paid),
                settled=money(paid),
                actual_on=paid_on,
                explanation="paid",
            )
        )
    for name, amount, when, why in parts:
        if amount > 0:
            out.append(
                Obligation(
                    id=uuid.uuid5(NAMESPACE, f"{line_id}:{name}"),
                    direction="out",
                    stage=stage,
                    source_type=source_type,
                    source_id=line_id,
                    amount=money(amount),
                    expected_on=when,
                    explanation=why,
                )
            )
    return out
