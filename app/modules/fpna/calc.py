"""The money rules of financial planning as pure functions (no database, no clock).

Everything is ``Decimal``; rounding is half-up to paise at the point a figure is posted, and the residue of a
split goes to the last eligible leg so the parts always add back to the whole.
"""

import calendar
import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

PAISE = Decimal("0.01")
ZERO = Decimal("0.00")


def q(value: Decimal) -> Decimal:
    return value.quantize(PAISE, rounding=ROUND_HALF_UP)


def text(value: Decimal) -> str:
    return format(q(value), "f")


def dec(value: str | Decimal) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(value)


def digest(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


# --- months ---------------------------------------------------------------------------------------


def month_key(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def first_of(key: str) -> date:
    return date(int(key[:4]), int(key[5:7]), 1)


def add_months(day: date, n: int) -> date:
    k = day.year * 12 + day.month - 1 + n
    return date(k // 12, k % 12 + 1, 1)


def fiscal_months(fiscal_start: date) -> list[date]:
    """Twelve consecutive months from the first of the fiscal year."""
    return [add_months(date(fiscal_start.year, fiscal_start.month, 1), i) for i in range(12)]


def month_end(day: date) -> date:
    return date(day.year, day.month, calendar.monthrange(day.year, day.month)[1])


def due_date(anchor: date, index: int) -> date:
    """The anchor's day of month, k months on, clamped to the month's last day."""
    first = add_months(date(anchor.year, anchor.month, 1), index)
    return date(
        first.year, first.month, min(anchor.day, calendar.monthrange(first.year, first.month)[1])
    )


# --- allocation -----------------------------------------------------------------------------------


class AllocationError(ValueError):
    """The input cannot be allocated; the message is shown to the person."""


@dataclass(frozen=True)
class Slot:
    month: date
    amount: Decimal
    weight: Decimal | None = None


def _share(total: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Split ``total`` by weights, half-up to paise, residue to the last non-zero weight."""
    whole = sum(weights, Decimal(0))
    if whole <= 0:
        raise AllocationError("the weights add up to nothing; enter the amounts yourself")
    amounts = [q(total * w / whole) for w in weights]
    last = max(i for i, w in enumerate(weights) if w > 0)
    amounts[last] += total - sum(amounts, Decimal(0))
    return amounts


def allocate(
    annual: Decimal,
    method: str,
    months: list[date],
    given: Sequence[tuple[Decimal | None, Decimal | None]],
    *,
    has_basis: bool,
    open_months: list[bool] | None = None,
) -> list[Slot]:
    """Twelve ordered monthly amounts for one line.

    ``given`` holds, for each month, the amount and the weight the person sent (either may be None).
    Equal splits over the open months only; every other method needs the data it names."""
    if annual < 0:
        raise AllocationError("an annual amount cannot be negative")
    n = len(months)
    if method == "manual":
        if any(a is None for a, _ in given) or len(given) != n:
            raise AllocationError("manual allocation needs an amount for each of the twelve months")
        amounts = [dec(a) for a, _ in given if a is not None]
        if any(a < 0 for a in amounts):
            raise AllocationError("a monthly amount cannot be negative")
        if sum(amounts, Decimal(0)) != annual:
            raise AllocationError("the months must add up to exactly the annual amount")
        return [Slot(m, a, None) for m, a in zip(months, amounts, strict=True)]
    open_ = open_months or [True] * n
    if method == "equal":
        eligible = [i for i in range(n) if open_[i]]
        if not eligible:
            raise AllocationError("there is no open month to allocate into")
        shares = [q(annual / len(eligible))] * len(eligible)
        shares[-1] += annual - sum(shares, Decimal(0))
        amounts = [ZERO] * n
        for i, s in zip(eligible, shares, strict=True):
            amounts[i] = s
        return [Slot(m, a, None) for m, a in zip(months, amounts, strict=True)]
    weights: list[Decimal] = []
    if method == "percentage":
        if any(w is None for _, w in given) or len(given) != n:
            raise AllocationError(
                "percentage allocation needs a weight for each of the twelve months"
            )
        weights = [dec(w) for _, w in given if w is not None]
        if any(w < 0 for w in weights):
            raise AllocationError("a weight cannot be negative")
        if sum(weights, Decimal(0)) != Decimal(1):
            raise AllocationError("the weights must add up to exactly 1 (100%)")
    elif method in ("seasonal", "sales", "milestone", "history", "recommendation"):
        if not has_basis:
            raise AllocationError(f"the {method} basis needs a dated source snapshot")
        known = [w for _, w in given]
        if len(given) != n or all(w is None for w in known):
            raise AllocationError(
                f"the {method} basis has no weights for the months; enter amounts"
            )
        weights = [dec(w) if w is not None else Decimal(0) for w in known]
        if any(w < 0 for w in weights):
            raise AllocationError("a weight cannot be negative")
    else:
        raise AllocationError(f"unsupported method {method}")
    amounts = _share(annual, weights) if sum(weights, Decimal(0)) > 0 else []
    if not amounts:
        raise AllocationError("the weights add up to nothing; enter the amounts yourself")
    whole = sum(weights, Decimal(0))
    return [
        Slot(m, a, (w / whole).quantize(Decimal("0.00000001")) if method != "percentage" else w)
        for m, a, w in zip(months, amounts, weights, strict=True)
    ]


def spread(total: Decimal, count: int) -> list[Decimal]:
    """Equal shares over ``count`` months, half-up, residue in the last one (F05)."""
    shares = [q(total / count)] * count
    shares[-1] += total - sum(shares, Decimal(0))
    return shares


# --- utilization ----------------------------------------------------------------------------------


@dataclass
class Use:
    baseline: Decimal = ZERO
    adjustment: Decimal = ZERO
    consumed: Decimal = ZERO
    open_commitments: Decimal = ZERO
    unpaid_in_consumed: Decimal = ZERO
    cleared_cash: Decimal = ZERO
    holds: Decimal = ZERO
    sources: list[Any] = field(default_factory=list)

    @property
    def revised(self) -> Decimal:
        return self.baseline + self.adjustment

    @property
    def available(self) -> Decimal:
        """Negative means an overrun; a liability is never hidden because the budget is spent."""
        return self.revised - self.consumed - self.open_commitments

    @property
    def transferable(self) -> Decimal:
        return max(ZERO, self.available - self.holds)


# --- company debt -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Row:
    sequence: int
    due_on: date
    opening: Decimal
    principal: Decimal
    interest: Decimal
    fees: Decimal
    capitalized: Decimal
    closing: Decimal

    @property
    def due(self) -> Decimal:
        return self.principal + self.interest + self.fees


class ScheduleError(ValueError):
    pass


def emi(principal: Decimal, monthly_rate: Decimal, n: int) -> Decimal:
    """The level instalment of a loan: P r / (1 - (1+r)^-n), or P / n at zero interest."""
    if n <= 0:
        raise ScheduleError("the number of instalments must be positive")
    if monthly_rate == 0:
        return q(principal / n)
    factor = (1 + monthly_rate) ** (-n)
    return q(principal * monthly_rate / (1 - factor))


def schedule(
    principal: Decimal,
    annual_rate: Decimal,
    term_months: int,
    first_due: date,
    method: str,
    moratorium_months: int,
    interest_treatment: str,
    fees: Decimal,
) -> list[Row]:
    """The indicative schedule: monthly rate r = annual / 12, term includes the moratorium.

    During the moratorium interest is either paid or capitalized (never both). After it, the chosen
    method repays the principal; the last row always clears the balance exactly. A broken first period
    is not modelled: the first due date is one full month after disbursement."""
    if method == "custom":
        raise ScheduleError("a custom schedule comes from the lender's rows, not from a formula")
    if term_months <= moratorium_months:
        raise ScheduleError("the term must be longer than the moratorium")
    r = annual_rate / 12
    rows: list[Row] = []
    balance = principal
    amort = term_months - moratorium_months
    level = emi(principal, r, amort) if method == "emi" else None
    amort_principal = principal
    for k in range(term_months):
        opening = balance
        interest = q(opening * r)
        capitalized = ZERO
        principal_paid = ZERO
        paid_interest = interest
        if k < moratorium_months:
            if interest_treatment == "capitalize":
                capitalized, paid_interest = interest, ZERO
                balance = opening + capitalized
                amort_principal = balance
        else:
            if k == moratorium_months:
                amort_principal = opening
                level = emi(opening, r, amort) if method == "emi" else None
            step = k - moratorium_months
            last = k == term_months - 1
            if method == "emi":
                assert level is not None
                principal_paid = opening if last else min(opening, level - interest)
            elif method == "equal_principal":
                principal_paid = opening if last else min(opening, q(amort_principal / amort))
            elif method == "bullet":
                principal_paid = opening if last else ZERO
            else:
                raise ScheduleError(f"unsupported method {method}")
            _ = step
            balance = opening - principal_paid
        rows.append(
            Row(
                sequence=k + 1,
                due_on=due_date(first_due, k),
                opening=opening,
                principal=principal_paid,
                interest=paid_interest,
                fees=fees if k == 0 else ZERO,
                capitalized=capitalized,
                closing=balance,
            )
        )
    return rows


def validate_custom(rows: list[dict[str, Any]], principal: Decimal) -> list[Row]:
    """Reviewed lender rows: ordered, dated, chained and ending at zero."""
    if not rows:
        raise ScheduleError("a custom schedule needs the lender's rows")
    out: list[Row] = []
    balance = principal
    last_due: date | None = None
    for i, raw in enumerate(rows, start=1):
        if int(raw["sequence"]) != i:
            raise ScheduleError("rows must be numbered 1, 2, 3 in order")
        due = (
            raw["due_on"] if isinstance(raw["due_on"], date) else date.fromisoformat(raw["due_on"])
        )
        if last_due is not None and due <= last_due:
            raise ScheduleError("due dates must increase")
        last_due = due
        opening, pr, interest = dec(raw["opening"]), dec(raw["principal"]), dec(raw["interest"])
        fee, cap, closing = dec(raw["fees"]), dec(raw["capitalized"]), dec(raw["closing"])
        if opening != balance:
            raise ScheduleError(
                f"row {i}: the opening balance does not follow the previous closing"
            )
        if closing != opening + cap - pr:
            raise ScheduleError(
                f"row {i}: closing must be opening + capitalized interest - principal"
            )
        if min(pr, interest, fee, cap) < 0:
            raise ScheduleError(f"row {i}: amounts cannot be negative")
        if cap > 0 and interest > 0 and cap == interest:
            raise ScheduleError(f"row {i}: capitalized interest cannot also be paid")
        out.append(Row(i, due, opening, pr, interest, fee, cap, closing))
        balance = closing
    if balance != 0:
        raise ScheduleError("the schedule must end with nothing outstanding")
    return out


def reamortize(
    rows: list[Row], settled_through: int, new_principal: Decimal, annual_rate: Decimal, method: str
) -> list[Row]:
    """After a prepayment: keep the rows already due, repay the reduced balance over the remaining ones."""
    kept = rows[:settled_through]
    rest = rows[settled_through:]
    if not rest or new_principal <= 0:
        return kept
    r = annual_rate / 12
    balance = new_principal
    out = list(kept)
    n = len(rest)
    level = emi(balance, r, n) if method == "emi" else None
    base = balance
    for i, old in enumerate(rest):
        interest = q(balance * r)
        last = i == n - 1
        if method == "emi":
            assert level is not None
            pr = balance if last else min(balance, level - interest)
        elif method == "equal_principal":
            pr = balance if last else min(balance, q(base / n))
        else:
            pr = balance if last else ZERO
        out.append(Row(old.sequence, old.due_on, balance, pr, interest, ZERO, ZERO, balance - pr))
        balance -= pr
    return out


# --- cash forecast ----------------------------------------------------------------------------------


@dataclass
class Flows:
    collected: Decimal = ZERO
    other_in: Decimal = ZERO
    financing_in: Decimal = ZERO
    operating_out: Decimal = ZERO
    investing_out: Decimal = ZERO
    principal: Decimal = ZERO
    interest: Decimal = ZERO
    fees: Decimal = ZERO

    def net(self) -> Decimal:
        return (
            self.collected
            + self.other_in
            + self.financing_in
            - self.operating_out
            - self.investing_out
            - self.principal
            - self.interest
            - self.fees
        )


def roll(
    opening: Decimal | None, flows: Flows, reserve: Decimal, restricted: Decimal | None
) -> dict[str, Decimal | None]:
    """One period: closing = opening + inflows - outflows; each period opens where the last closed.
    An unknown opening keeps every balance unknown (null), never zero."""
    if opening is None:
        return {"closing": None, "available": None, "gap": None}
    closing = opening + flows.net()
    if restricted is None:
        return {"closing": closing, "available": None, "gap": None}
    available = closing - restricted
    return {"closing": closing, "available": available, "gap": max(ZERO, reserve - available)}


def weekly_boundaries(start: date, end: date) -> list[tuple[date, date]]:
    """Inclusive weeks from ``start``; the last is cut at ``end``."""
    out = []
    day = start
    while day <= end:
        stop = min(day + timedelta(days=6), end)
        out.append((day, stop))
        day = stop + timedelta(days=1)
    return out
