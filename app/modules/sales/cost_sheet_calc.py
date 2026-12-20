"""Deterministic unit cost-sheet pricing engine (E6 / S15)."""

from decimal import ROUND_HALF_UP, Decimal
from typing import Any

TWO_PLACES = Decimal("0.01")


def _q(val: Decimal) -> Decimal:
    return val.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def calculate_cost_sheet(
    *,
    area_sqft: Decimal,
    floor_number: int,
    facing: str | None,
    base_rate_per_sqft: Decimal,
    gst_percent: Decimal,
    components: list[dict[str, Any]],
    discount_amount: Decimal = Decimal("0"),
    parking_amount: Decimal = Decimal("0"),
) -> dict[str, Any]:
    """Compute deterministic itemized unit cost breakdown."""
    base_price = _q(area_sqft * base_rate_per_sqft)
    lines: list[dict[str, Any]] = [
        {
            "code": "BASE",
            "label": f"Base Price ({area_sqft} sq.ft x {base_rate_per_sqft})",
            "amount": str(base_price),
            "taxable": True,
        }
    ]
    taxable_total = base_price
    non_taxable_total = Decimal("0")

    for comp in components:
        ctype = str(comp.get("calc_type", "flat"))
        cond = comp.get("condition") or {}
        rate = Decimal(str(comp.get("rate_or_amount", 0)))
        taxable = bool(comp.get("taxable", True))
        amount = Decimal("0")

        if ctype == "flat":
            amount = rate
        elif ctype == "per_sqft":
            amount = area_sqft * rate
        elif ctype == "percent":
            amount = base_price * rate / Decimal("100")
        elif ctype == "floor_slab":
            min_f = int(cond.get("min_floor", 0))
            max_f = int(cond.get("max_floor", 999))
            if min_f <= floor_number <= max_f:
                amount = area_sqft * rate
        elif ctype == "facing":
            target = str(cond.get("facing", "")).lower()
            if facing and facing.lower() == target:
                amount = area_sqft * rate

        amount = _q(amount)
        if amount <= 0:
            continue
        lines.append(
            {
                "code": str(comp.get("code", "OTHER")),
                "label": str(comp.get("label", "Charge")),
                "amount": str(amount),
                "taxable": taxable,
            }
        )
        if taxable:
            taxable_total += amount
        else:
            non_taxable_total += amount

    if parking_amount > 0:
        p_amt = _q(parking_amount)
        lines.append(
            {
                "code": "PARKING",
                "label": "Car Parking Allocation",
                "amount": str(p_amt),
                "taxable": True,
            }
        )
        taxable_total += p_amt

    disc = _q(max(Decimal("0"), min(discount_amount, taxable_total)))
    net_taxable = _q(taxable_total - disc)
    gst_amount = _q(net_taxable * (gst_percent / Decimal("100")))
    grand_total = _q(net_taxable + non_taxable_total + gst_amount)

    return {
        "lines": lines,
        "base_price": str(base_price),
        "discount": str(disc),
        "taxable_subtotal": str(net_taxable),
        "non_taxable_subtotal": str(_q(non_taxable_total)),
        "gst_percent": str(gst_percent),
        "gst_amount": str(gst_amount),
        "grand_total": str(grand_total),
    }
