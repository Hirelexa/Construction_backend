"""The Agreement of Sale's facts as contract placeholder values.

Pure functions: the contract service reads the booking, its buyers, the money received and the
payment schedule, and these turn them into the text the Agreement of Sale (Fern) prints. Nothing
here touches the database, so the wording can be tested on its own.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.core.amounts import group, in_words

# The Aadhaar number is never stored in full, so the AOS leaves a line to write it on.
AADHAAR_BLANK = "____________________"

_RELATION = {"son_of": "S/o.", "daughter_of": "D/o.", "wife_of": "W/o.", "husband_of": "H/o."}
_BAY = {"side_by_side": "Side by side", "back_to_back": "Back to back", "package": "Package"}
_MODES = {
    "cheque": "Cheque",
    "demand_draft": "Demand Draft",
    "bank_transfer": "NEFT/RTGS",
    "upi": "UPI",
    "card": "Card",
    "cash": "Cash",
    "home_loan": "Home loan disbursement",
}


@dataclass(frozen=True)
class Person:
    """One buyer, as the AOS describes them. ``pan`` is already full or masked."""

    salutation: str | None
    full_name: str
    relation_type: str | None
    relative_name: str | None
    date_of_birth: date | None
    occupation: str | None
    pan: str | None
    address: str
    email: str | None


def ordinal(n: int) -> str:
    """``1st``, ``2nd``, ``3rd``, ``11th``, ``22nd``."""
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def age_on(born: date | None, on: date) -> str:
    if born is None or born > on:
        return ""
    years = on.year - born.year - ((on.month, on.day) < (born.month, born.day))
    return str(years)


def amount(value: Decimal | None) -> str:
    """Grouped rupees without a prefix (the template prints ``Rs.``): ``12,49,500.00``."""
    return "" if value is None else group(value)


def area(value: Decimal | None) -> str:
    """``1340`` or ``1340.5`` (no trailing zeros); empty when unknown."""
    return "" if value is None else f"{Decimal(value).normalize():f}"


def _paragraph(index: int, p: Person, on: date) -> str:
    title = f"{p.salutation.rstrip('.')}. " if p.salutation else ""
    parts = [f"{index}. {title}{p.full_name.upper()}"]
    relation = _RELATION.get(p.relation_type or "")
    if relation and p.relative_name:
        parts.append(f"{relation} {p.relative_name}")
    age = age_on(p.date_of_birth, on)
    if age:
        parts.append(f"aged about {age} years")
    if p.occupation:
        parts.append(f"Occupation: {p.occupation}")
    text = ", ".join(parts)
    text += f" (PAN: {p.pan or '__________'}) (Aadhar No. {AADHAAR_BLANK})"
    if p.address:
        text += f", Residing at {p.address}"
    return text + "."


def allottees(people: Sequence[Person], on: date) -> str:
    """Every buyer as a numbered paragraph, the primary first."""
    return "\n\n".join(_paragraph(i, p, on) for i, p in enumerate(people, start=1))


def receipts(rows: Sequence[Any]) -> str:
    """One line per payment received: amount, words, how, bank and date."""
    lines: list[str] = []
    for r in rows:
        how = _MODES.get(r.mode, r.mode)
        if r.reference:
            how += f" No. {r.reference}"
        when = r.instrument_date or r.received_on
        line = f"Rs. {amount(r.amount)} ({in_words(r.amount)}) by way of {how}"
        if r.drawee_bank:
            line += f", Bank: {r.drawee_bank}"
        line += f", Dated: {when:%d/%m/%Y}"
        lines.append(line)
    return "\n".join(lines)


def schedule(rows: Sequence[Any], gst_rate: Decimal | None) -> str:
    """Schedule D as a table that fits the 88-column page: stage, amount, GST, total."""
    if not rows:
        return ""
    rate = gst_rate or Decimal(0)
    head = f"GST@{rate.normalize():f}%"
    width = (44, 14, 13, 15)

    def row(cells: tuple[str, str, str, str]) -> str:
        first = cells[0][: width[0]].ljust(width[0])
        return first + "".join(c.rjust(w) for c, w in zip(cells[1:], width[1:], strict=True))

    out = [row(("Particulars", "Amount", head, "Total")), "-" * sum(width)]
    totals = [Decimal(0), Decimal(0), Decimal(0)]
    for r in rows:
        base = Decimal(r.amount)
        gst = (base * rate / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        name = f"{r.name} - {Decimal(r.percent).normalize():f}%"
        out.append(row((name, amount(base), amount(gst), amount(base + gst))))
        for i, v in enumerate((base, gst, base + gst)):
            totals[i] += v
    out.append("-" * sum(width))
    out.append(row(("TOTAL", amount(totals[0]), amount(totals[1]), amount(totals[2]))))
    return "\n".join(out)


def values(
    *,
    context: Any,
    people: Sequence[Person],
    gst_amount: Decimal,
    receipt_rows: Sequence[Any],
    schedule_rows: Sequence[Any],
    today: date,
) -> dict[str, str]:
    """The AOS placeholders for one booking (the shared ones are filled by the caller)."""
    executed = context.agreement_date or today
    total = Decimal(context.agreement_value)
    cost = total - gst_amount
    saleable = Decimal(context.saleable_area)
    received = sum((Decimal(r.amount) for r in receipt_rows), Decimal(0))
    first = people[0] if people else None
    corpus = context.corpus_fund
    return {
        "agreement_no": context.agreement_no or "",
        "agreement_day": ordinal(executed.day),
        "agreement_month": f"{executed:%B}",
        "agreement_year": str(executed.year),
        "allottees": allottees(people, executed),
        "buyer_relation": _RELATION.get(first.relation_type or "", "") if first else "",
        "buyer_relative": (first.relative_name or "") if first else "",
        "buyer_age": age_on(first.date_of_birth, executed) if first else "",
        "buyer_occupation": (first.occupation or "") if first else "",
        "buyer_pan": (first.pan or "") if first else "",
        "buyer_aadhaar": AADHAAR_BLANK,
        "buyer_address": first.address if first else "",
        "buyer_email": (first.email or "") if first else "",
        "carpet_area": area(context.carpet_area),
        "balcony_area": area(context.balcony_area),
        "walls_area": area(context.walls_area),
        "common_area": area(context.common_area),
        "land_share": area(context.land_share),
        "parking_slots": str(context.parking_slots or ""),
        "parking_level": context.parking_level or "",
        "parking_type": _BAY.get(context.parking_type or "", context.parking_type or ""),
        "parking_size": context.parking_size or "",
        "rate_per_sft": amount((cost / saleable).quantize(Decimal("0.01"))) if saleable else "",
        "apartment_cost": amount(cost),
        "gst_amount": amount(gst_amount),
        "total_price": amount(total),
        "total_price_words": in_words(total),
        "corpus_fund": amount(corpus),
        "corpus_fund_words": in_words(Decimal(corpus)) if corpus is not None else "",
        "advance_maintenance": amount(context.maintenance_deposit),
        "booking_amount": amount(received),
        "booking_amount_words": in_words(received),
        "booking_payments": receipts(receipt_rows),
        "payment_schedule": schedule(schedule_rows, context.gst_rate),
    }
