"""Exact amounts on the RC5 wire: decimal strings, never floats.

Money has two places, unit prices four, quantities three; each line rounds half-up and a document
total is the sum of its rounded lines. The release's price convention is tax-exclusive:
``base = round(quantity x rate) - discount``, ``tax = round(base x rate)``,
``gross = base + tax + freight + other``.
"""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.core.errors import UnprocessableError

ZERO = Decimal(0)
CENT = Decimal("0.01")
MILLI = Decimal("0.001")
RATE = Decimal("0.0001")


def dec(value: str | Decimal | int | None, what: str = "amount") -> Decimal:
    if value is None:
        return ZERO
    try:
        out = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation as exc:
        raise UnprocessableError(f"The {what} is not a number.") from exc
    if not out.is_finite():
        raise UnprocessableError(f"The {what} is not a number.")
    return out


def q2(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def q3(value: Decimal) -> Decimal:
    return value.quantize(MILLI, rounding=ROUND_HALF_UP)


def q4(value: Decimal) -> Decimal:
    return value.quantize(RATE, rounding=ROUND_HALF_UP)


def m(value: Decimal | None) -> str:
    """Money on the wire: two places (``-0.00`` is written ``0.00``)."""
    v = q2(value or ZERO)
    return f"{(ZERO if v == 0 else v):.2f}"


def m_or_none(value: Decimal | None) -> str | None:
    return None if value is None else m(value)


def qty(value: Decimal | None) -> str:
    v = q3(value or ZERO)
    return f"{(ZERO if v == 0 else v):.3f}"


def price(value: Decimal | None) -> str:
    v = q4(value or ZERO)
    return f"{(ZERO if v == 0 else v):.4f}"


def nonnegative(value: Decimal, what: str) -> Decimal:
    if value < 0:
        raise UnprocessableError(f"The {what} cannot be negative.")
    return value


@dataclass(frozen=True)
class LineMoney:
    base: Decimal
    tax: Decimal
    charges: Decimal
    gross: Decimal


def line_money(
    quantity: Decimal,
    rate: Decimal,
    *,
    discount: Decimal = ZERO,
    tax_rate: Decimal = ZERO,
    freight: Decimal = ZERO,
    other: Decimal = ZERO,
) -> LineMoney:
    """One line under the tax-exclusive convention, each part rounded half-up."""
    for v, what in ((quantity, "quantity"), (rate, "rate"), (discount, "discount")):
        nonnegative(v, what)
    nonnegative(tax_rate, "tax rate")
    extended = q2(quantity * rate)
    if discount > extended:
        raise UnprocessableError("The discount is larger than the line's extended price.")
    base = q2(extended - discount)
    tax = q2(base * tax_rate)
    charges = q2(nonnegative(freight, "freight") + nonnegative(other, "other charge"))
    return LineMoney(base=base, tax=tax, charges=charges, gross=base + tax + charges)


def total(lines: list[LineMoney]) -> LineMoney:
    return LineMoney(
        base=sum((x.base for x in lines), ZERO),
        tax=sum((x.tax for x in lines), ZERO),
        charges=sum((x.charges for x in lines), ZERO),
        gross=sum((x.gross for x in lines), ZERO),
    )
