"""Contract text: fixed placeholders, a safe fill-in, and a plain PDF.

The template is **never run as a template language**. Only ``{{name}}`` tokens whose name is in
``PLACEHOLDERS`` are replaced, in a single pass, so a value can never be expanded again and nobody
can run code or read other data through a template. Anything else (``{{ 7*7 }}``, ``{% x %}``)
stays as plain text.
"""

import re
from collections.abc import Mapping
from datetime import date

from app.core.amounts import inr as inr
from app.core.textpdf import make_pdf as make_pdf

# The fixed list. Keep in step with the frontend's PLACEHOLDERS in modules/crm/owners/contract.ts.
PLACEHOLDERS: tuple[str, ...] = (
    # The booking and the flat.
    "customer_name",
    "co_owner",
    "phone",
    "unit",
    "tower",
    "floor",
    "type",
    "area",
    "agreement_value",
    "booking_id",
    "date",
    "booking_date",
    "agreement_date",
    "project_name",
    # The Agreement of Sale: its number and the day it is executed.
    "agreement_no",
    "agreement_day",
    "agreement_month",
    "agreement_year",
    # The buyers: every buyer as a numbered paragraph, and the first buyer's own facts.
    "allottees",
    "buyer_relation",
    "buyer_relative",
    "buyer_age",
    "buyer_occupation",
    "buyer_pan",
    "buyer_aadhaar",
    "buyer_address",
    "buyer_email",
    # The area statement (sq ft) and the undivided land share (sq yds).
    "carpet_area",
    "balcony_area",
    "walls_area",
    "common_area",
    "land_share",
    # The parking sold with the flat.
    "parking_slots",
    "parking_level",
    "parking_type",
    "parking_size",
    # The price.
    "rate_per_sft",
    "apartment_cost",
    "gst_amount",
    "total_price",
    "total_price_words",
    "corpus_fund",
    "corpus_fund_words",
    "advance_maintenance",
    # The money received at booking, and the payment schedule (Schedule D).
    "booking_amount",
    "booking_amount_words",
    "booking_payments",
    "payment_schedule",
)
# Placeholders whose value spans several lines (paragraphs or a table); the rest are one line.
BLOCKS: frozenset[str] = frozenset({"allottees", "booking_payments", "payment_schedule"})
_TOKEN = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_MAX_VALUE = 500
_MAX_BLOCK = 6000
MAX_COPIES = 5


def unknown_placeholders(body: str) -> list[str]:
    """Names used in ``{{name}}`` form that are not on the fixed list (sorted, no repeats)."""
    return sorted({name for name in _TOKEN.findall(body) if name not in PLACEHOLDERS})


def render(body: str, values: Mapping[str, str]) -> str:
    """Single-pass replacement of known placeholders. Unknown tokens are left as they are."""

    def swap(match: re.Match[str]) -> str:
        name = match.group(1)
        return values.get(name, match.group(0)) if name in PLACEHOLDERS else match.group(0)

    return _TOKEN.sub(swap, body)


def clean_value(value: str, *, block: bool = False) -> str:
    """A value goes into a legal document and a stored JSON: bounded and printable. A block keeps
    its lines (each tidied, and trailing spaces dropped so columns stay put); anything else is one
    line."""
    if not block:
        return " ".join(value.split())[:_MAX_VALUE]
    lines = [line.rstrip() for line in value.replace("\r", "").split("\n")]
    return "\n".join(lines)[:_MAX_BLOCK]


def day(value: date | None) -> str:
    return f"{value.day} {value:%B %Y}" if value else ""
