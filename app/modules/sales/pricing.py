"""The one place a price is worked out. A cost sheet and a booking both call ``build_price``, so the
formula cannot drift between them. Pure functions: no database. Money is ``Decimal`` in whole
paise, never a float, and the database repeats the arithmetic as a generated column, so the total a
person sees is the total the database stores.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from app.core.errors import UnprocessableError

CENT = Decimal("0.01")


def money(value: Decimal | int | str) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Price:
    base_price: Decimal
    floor_rise_amount: Decimal
    view_charge_amount: Decimal
    parking_amount: Decimal
    other_charges_amount: Decimal
    discount_amount: Decimal

    @property
    def gross(self) -> Decimal:
        return (
            self.base_price
            + self.floor_rise_amount
            + self.view_charge_amount
            + self.parking_amount
            + self.other_charges_amount
        )

    @property
    def total(self) -> Decimal:
        return self.gross - self.discount_amount


def build_price(
    *,
    base_price: Decimal,
    floor_rise_amount: Decimal,
    view_charge_amount: Decimal,
    parking_amount: Decimal,
    charge_amounts: Sequence[Decimal],
    discount_amount: Decimal,
) -> Price:
    """Base price (saleable area x base rate), floor rise, view charge, the chosen parking and the
    named charge lines, less the discount. The discount cannot exceed what it is taken from, and
    the total must stay above zero."""
    price = Price(
        base_price=money(base_price),
        floor_rise_amount=money(floor_rise_amount),
        view_charge_amount=money(view_charge_amount),
        parking_amount=money(parking_amount),
        other_charges_amount=money(sum(charge_amounts, Decimal(0))),
        discount_amount=money(discount_amount),
    )
    if price.discount_amount > price.gross:
        raise UnprocessableError("The discount cannot be more than the price.")
    if price.total <= 0:
        raise UnprocessableError("The total must be more than zero.")
    return price
