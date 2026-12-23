"""Sales plan arithmetic: line values, the monthly receipts a plan implies, and how real bookings
replace plan lines. Pure functions (no database), so every rule can be tested on its own.

Rounding: a line's value is rounded once to the paisa (half up). Each stage's share of a line is
rounded the same way. Construction-linked stages are collected as the difference of the running sum
of their shares, so what is collected always adds up to the shares. When every stage of a plan has a
month and the percentages add to 100, the paisa left over after rounding goes to the last stage
(documented, never dropped).
"""

import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")
HUNDRED = Decimal(100)
# An agreement is signed about one calendar month after the booking: 30 days of the plan's
# ``offset_days`` count as one month when the receipts are spread over months.
DAYS_PER_MONTH = 30
# The first catch-up to what the construction has earned is billed this many months after booking;
# after that only new eligibility is billed (shared acceptance fixture).
DEFAULT_CATCHUP_MONTHS = 2


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def add_months(start: date, n: int) -> date:
    index = start.year * 12 + start.month - 1 + n
    return date(index // 12, index % 12 + 1, 1)


def month_of(value: date) -> date:
    return date(value.year, value.month, 1)


def months_between(first: date, last: date) -> list[date]:
    out: list[date] = []
    month = month_of(first)
    while month <= month_of(last):
        out.append(month)
        month = add_months(month, 1)
    return out


@dataclass(frozen=True)
class PlanLine:
    month: date
    tower_id: uuid.UUID
    quantity: int
    area_per_unit_sqft: Decimal
    rate_per_sqft: Decimal
    premium_per_unit: Decimal
    discount_per_unit: Decimal
    payment_plan_id: uuid.UUID
    unit_id: uuid.UUID | None = None
    unit_type_id: uuid.UUID | None = None
    assignee_id: uuid.UUID | None = None
    channel_id: uuid.UUID | None = None


def unit_value(line: PlanLine) -> Decimal:
    return (
        line.area_per_unit_sqft * line.rate_per_sqft
        + line.premium_per_unit
        - line.discount_per_unit
    )


def line_value(line: PlanLine) -> Decimal:
    """Quantity x (area x rate + premium - discount), rounded once."""
    return money(unit_value(line) * line.quantity)


@dataclass(frozen=True)
class PlanTotals:
    units: int
    area_sqft: Decimal
    sales_value: Decimal


def totals(lines: Iterable[PlanLine]) -> PlanTotals:
    items = list(lines)
    return PlanTotals(
        units=sum(i.quantity for i in items),
        area_sqft=sum((i.area_per_unit_sqft * i.quantity for i in items), Decimal(0)),
        sales_value=sum((line_value(i) for i in items), Decimal(0)),
    )


@dataclass(frozen=True)
class Stage:
    """One line of a payment plan. ``eligible_on`` is when a stage tied to construction, a date or
    registration is expected to be earned; without it the stage cannot be scheduled."""

    seq: int
    percent: Decimal
    trigger: str  # on_booking, on_agreement, on_registration, on_date, on_stage
    offset_days: int = 0
    eligible_on: date | None = None


def kind_of(stage: Stage) -> str:
    return {"on_booking": "booking", "on_agreement": "aos"}.get(stage.trigger, "clp")


def eligible_month(stage: Stage, booked: date) -> date | None:
    if stage.trigger == "on_booking":
        return booked
    if stage.trigger == "on_agreement":
        return add_months(booked, stage.offset_days // DAYS_PER_MONTH)
    return month_of(stage.eligible_on) if stage.eligible_on else None


def tower_terms(
    plans: Mapping[uuid.UUID, Sequence[Stage]],
    release: Mapping[tuple[uuid.UUID, int, uuid.UUID | None], date],
    towers: Iterable[uuid.UUID],
) -> dict[tuple[uuid.UUID, uuid.UUID], list[Stage]]:
    """The stages of each plan as one tower earns them. A stage mapped to a milestone of that tower
    (or of the whole project) is earned on the milestone's date; any other stage keeps what the plan
    says. Only plan and tower pairs with at least one mapped stage are returned."""
    out: dict[tuple[uuid.UUID, uuid.UUID], list[Stage]] = {}
    for plan_id, stages in plans.items():
        for tower in set(towers):
            found = {
                s.seq: release.get((plan_id, s.seq, tower)) or release.get((plan_id, s.seq, None))
                for s in stages
            }
            if not any(found.values()):
                continue
            out[(plan_id, tower)] = [
                replace(s, eligible_on=found[s.seq]) if found[s.seq] else s for s in stages
            ]
    return out


@dataclass
class MonthReceipts:
    booking: Decimal = Decimal(0)
    aos: Decimal = Decimal(0)
    clp: Decimal = Decimal(0)

    @property
    def total(self) -> Decimal:
        return self.booking + self.aos + self.clp


@dataclass
class ReceiptPlan:
    months: dict[date, MonthReceipts] = field(default_factory=dict)
    unscheduled: Decimal = Decimal(0)  # value of stages with no month yet
    outside_range: Decimal = Decimal(0)  # scheduled after the last month shown
    issues: list[str] = field(default_factory=list)


def receipts(
    lines: Sequence[PlanLine],
    plans: Mapping[uuid.UUID, Sequence[Stage]],
    first: date,
    last: date,
    *,
    catchup_months: int = DEFAULT_CATCHUP_MONTHS,
    tower_plans: Mapping[tuple[uuid.UUID, uuid.UUID], Sequence[Stage]] | None = None,
) -> ReceiptPlan:
    """The money each month a plan's bookings are to pay, by kind, from the first to the last month.

    Booking and agreement shares fall in their own month. Construction-linked shares are billed
    from ``catchup_months`` after the booking up to the cumulative share earned by then, and
    afterwards by the share newly earned. Nothing is invented for a stage with no month: its value
    is reported as unscheduled.
    """
    out = ReceiptPlan(months={m: MonthReceipts() for m in months_between(first, last)})
    horizon = month_of(last)
    for line in lines:
        own = (tower_plans or {}).get((line.payment_plan_id, line.tower_id))
        stages = sorted(own or plans.get(line.payment_plan_id, ()), key=lambda s: s.seq)
        if not stages:
            out.issues.append(f"payment plan {line.payment_plan_id} has no stages")
            continue
        value = line_value(line)
        booked = line.month
        scheduled = {s.seq: eligible_month(s, booked) for s in stages}
        all_scheduled = all(m is not None for m in scheduled.values())
        exact = sum((s.percent for s in stages), Decimal(0)) == HUNDRED
        # Whole-paisa shares, and the leftover on the last stage when every stage has a month.
        shares = {s.seq: money(value * s.percent / HUNDRED) for s in stages}
        if all_scheduled and exact:
            last_stage = max(stages, key=lambda s: (scheduled[s.seq] or booked, s.seq))
            shares[last_stage.seq] += value - sum(shares.values(), Decimal(0))

        clp = [s for s in stages if kind_of(s) == "clp"]
        for s in stages:
            if kind_of(s) == "clp":
                continue
            month = scheduled[s.seq]
            if month is None:
                out.unscheduled += shares[s.seq]
            elif month > horizon:
                out.outside_range += shares[s.seq]
            elif month in out.months:
                bucket = out.months[month]
                if kind_of(s) == "booking":
                    bucket.booking += shares[s.seq]
                else:
                    bucket.aos += shares[s.seq]
        for s in clp:
            if scheduled[s.seq] is None:
                out.unscheduled += shares[s.seq]
        dated = [s for s in clp if scheduled[s.seq] is not None]
        if not dated:
            continue
        previous = Decimal(0)
        cursor = add_months(booked, catchup_months)  # billing starts at the catch-up month
        while cursor <= horizon:
            cumulative = sum(
                (shares[s.seq] for s in dated if (scheduled[s.seq] or booked) <= cursor),
                Decimal(0),
            )
            if cursor in out.months:
                out.months[cursor].clp += cumulative - previous
            previous = cumulative
            cursor = add_months(cursor, 1)
        out.outside_range += sum(
            (shares[s.seq] for s in dated if (scheduled[s.seq] or booked) > horizon), Decimal(0)
        )
    return out


@dataclass(frozen=True)
class Booking:
    id: uuid.UUID
    tower_id: uuid.UUID
    month: date
    unit_id: uuid.UUID | None
    unit_type_id: uuid.UUID | None
    cancelled: bool
    agreement_value: Decimal
    assignee_id: uuid.UUID | None = None


@dataclass(frozen=True)
class Link:
    booking_id: uuid.UUID
    line_index: int | None
    tower_id: uuid.UUID
    month: date
    match_kind: str  # exact_unit, tower_configuration, tower, unmatched
    state: str  # matched, cancelled


def _pick_line(
    lines: Sequence[PlanLine], left: Sequence[int], b: "Booking"
) -> tuple[int, str] | None:
    """The best line with room for the booking: exact unit, then configuration, then the tower."""
    for kind in ("exact_unit", "tower_configuration", "tower"):
        for i, line in enumerate(lines):
            if left[i] <= 0 or line.tower_id != b.tower_id or line.month != b.month:
                continue
            if kind == "exact_unit":
                ok = line.unit_id is not None and line.unit_id == b.unit_id
            elif kind == "tower_configuration":
                ok = (
                    line.unit_id is None
                    and line.unit_type_id is not None
                    and line.unit_type_id == b.unit_type_id
                )
            else:
                ok = line.unit_id is None and line.unit_type_id is None
            if ok:
                return i, kind
    return None


def match_bookings(lines: Sequence[PlanLine], bookings: Iterable[Booking]) -> list[Link]:
    """Replace plan lines with the bookings that fulfil them, in booking order, deterministically.

    The most specific line wins: the exact unit, then the tower and configuration, then the tower
    alone. A line holds as many bookings as its quantity; a full line is skipped, and a booking
    with no line left is recorded as unmatched (it still counts as sold). A cancelled booking keeps
    its row, marked cancelled, and frees its place so the next booking can take it.
    """
    left = [line.quantity for line in lines]
    links: list[Link] = []
    for b in sorted(bookings, key=lambda x: (x.month, str(x.id))):
        if b.cancelled:
            links.append(Link(b.id, None, b.tower_id, b.month, "unmatched", "cancelled"))
            continue
        pick = _pick_line(lines, left, b)
        if pick is None:
            links.append(Link(b.id, None, b.tower_id, b.month, "unmatched", "matched"))
        else:
            left[pick[0]] -= 1
            links.append(Link(b.id, pick[0], b.tower_id, b.month, pick[1], "matched"))
    return links


@dataclass(frozen=True)
class TowerMonthRow:
    tower_id: uuid.UUID
    month: date
    baseline: int
    carry: int
    revised: int
    actual: int
    variance: int
    sales_target: Decimal
    sales_actual: Decimal
    booking_ids: tuple[uuid.UUID, ...]


def performance(
    *,
    baseline: Sequence[PlanLine],
    current: Sequence[PlanLine],
    bookings: Iterable[Booking],
    first: date,
    last: date,
) -> list[TowerMonthRow]:
    """Per tower and month: the approved baseline, the carried-in shortfall (counted once, as in the
    legacy target report), the current approved quantity, what was sold and the difference.

    ``variance = actual - (revised + carry)``: negative is a shortfall that carries into the next
    month, positive is a sale above the operational target.
    """
    base_qty: dict[tuple[uuid.UUID, date], int] = defaultdict(int)
    cur_qty: dict[tuple[uuid.UUID, date], int] = defaultdict(int)
    cur_val: dict[tuple[uuid.UUID, date], Decimal] = defaultdict(Decimal)
    for line in baseline:
        base_qty[(line.tower_id, line.month)] += line.quantity
    for line in current:
        cur_qty[(line.tower_id, line.month)] += line.quantity
        cur_val[(line.tower_id, line.month)] += line_value(line)
    sold: dict[tuple[uuid.UUID, date], list[Booking]] = defaultdict(list)
    for b in bookings:
        if not b.cancelled:
            sold[(b.tower_id, b.month)].append(b)
    towers = sorted({k[0] for k in (*base_qty, *cur_qty, *sold)}, key=str)
    months = months_between(first, last)
    rows: list[TowerMonthRow] = []
    for tower in towers:
        carry = 0
        average = _average_unit_value(current, tower)
        for month in months:
            key = (tower, month)
            revised = cur_qty.get(key, 0)
            got = sold.get(key, [])
            target_units = revised + carry
            per_unit = money(cur_val[key] / revised) if revised else average
            rows.append(
                TowerMonthRow(
                    tower_id=tower,
                    month=month,
                    baseline=base_qty.get(key, 0),
                    carry=carry,
                    revised=revised,
                    actual=len(got),
                    variance=len(got) - target_units,
                    sales_target=money(per_unit * target_units),
                    sales_actual=sum((b.agreement_value for b in got), Decimal(0)),
                    booking_ids=tuple(b.id for b in sorted(got, key=lambda x: str(x.id))),
                )
            )
            carry = max(0, target_units - len(got))
    return rows


def _average_unit_value(lines: Sequence[PlanLine], tower: uuid.UUID) -> Decimal:
    mine = [line for line in lines if line.tower_id == tower]
    units = sum(line.quantity for line in mine)
    if not units:
        return Decimal(0)
    return money(sum((line_value(line) for line in mine), Decimal(0)) / units)


def weighted_rate(base_value: Decimal, eligible_area: Decimal) -> Decimal | None:
    """The average price per sq ft a month's target is published with: the target base value over
    the eligible area. No area (a zero or value-only target) has no rate: None, never a division
    by zero and never a made-up number."""
    if eligible_area <= 0:
        return None
    return (base_value / eligible_area).quantize(CENT, rounding=ROUND_HALF_UP)
