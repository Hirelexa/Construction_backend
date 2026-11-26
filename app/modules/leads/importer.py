"""Reading and checking a lead import file. Pure functions: no database, nothing executed or kept.

The file is parsed with the standard library, with limits on size and rows. Problems are collected
with their row numbers (never the cell value, which may be personal data) so a dry run can show all
of them at once. Header names are matched against a list of common spellings, so a file exported
from a spreadsheet or an ad platform needs no renaming.
"""

import csv
import io
from dataclasses import dataclass
from decimal import Decimal

from app.core.errors import UnprocessableError
from app.modules.leads.normalise import (
    clean_text,
    normalise_email,
    normalise_phone,
    parse_budget,
    parse_property_types,
    parse_timeline,
    parse_yes_no,
)
from app.modules.leads.schemas import ImportIssue

MAX_BYTES = 2_000_000
MAX_ROWS = 5000

ALIASES: dict[str, tuple[str, ...]] = {
    "first_name": ("first_name", "first name", "firstname"),
    "last_name": ("last_name", "last name", "lastname", "surname"),
    "name": ("name", "full_name", "full name", "customer name"),
    "phone": ("phone", "mobile", "phone_number", "phone number", "mobile number", "contact"),
    "email": ("email", "email_address", "email address", "e-mail"),
    "source": ("source", "lead source", "lead_source"),
    "sub_source": ("sub_source", "sub source", "sub-source", "subsource"),
    "campaign": ("campaign", "campaign name", "campaign_name"),
    "description": ("description", "notes", "note", "remarks", "message"),
    "budget": ("budget", "budget (inr)", "budget inr", "budget_inr", "budget (rs)", "max budget"),
    "property_types": ("bhk", "property type", "property types", "property_type", "property_types"),
    "purchase_timeline": (
        "timeline",
        "purchase timeline",
        "purchase_timeline",
        "buying timeline",
        "when buying",
    ),
    "city": ("city", "current city", "city of residence", "residence city"),
    "nri": ("nri", "is nri", "nri status"),
}
_LOOKUP = {alias: field for field, aliases in ALIASES.items() for alias in aliases}


@dataclass(frozen=True)
class ImportRow:
    line: int
    first_name: str
    last_name: str
    phone: str | None  # as given; normalised by capture_lead
    phone_e164: str | None
    email: str | None
    source: str | None
    sub_source: str | None
    campaign: str | None
    description: str
    budget: Decimal | None = None
    property_types: tuple[str, ...] = ()
    purchase_timeline: str | None = None
    city: str | None = None
    nri: bool = False


def parse_csv(raw: bytes) -> list[tuple[int, dict[str, str]]]:
    """Rows as (line number, values by field). The first line is the header; numbers start at 2."""
    if len(raw) > MAX_BYTES:
        raise UnprocessableError(f"The file is larger than {MAX_BYTES // 1_000_000} MB.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise UnprocessableError("The file must be UTF-8 text (a CSV file).") from exc
    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader)
    except StopIteration:
        raise UnprocessableError("The file is empty.") from None
    fields = [_LOOKUP.get(name.strip().lower()) for name in header]
    if not any(f in {"phone", "email"} for f in fields):
        raise UnprocessableError("The file needs a phone or an email column.")
    rows: list[tuple[int, dict[str, str]]] = []
    try:
        for line, record in enumerate(reader, start=2):
            values: dict[str, str] = {}
            for field, cell in zip(fields, record, strict=False):
                if field and field not in values:
                    values[field] = cell.strip()
            if not any(values.values()):
                continue  # a blank line
            if len(rows) >= MAX_ROWS:
                raise UnprocessableError(f"The file has more than {MAX_ROWS} rows.")
            rows.append((line, values))
    except csv.Error as exc:
        raise UnprocessableError("The file is not valid CSV.") from exc
    if not rows:
        raise UnprocessableError("The file has no rows.")
    return rows


def check_rows(
    rows: list[tuple[int, dict[str, str]]], region: str
) -> tuple[list[ImportRow], list[ImportIssue]]:
    good: list[ImportRow] = []
    issues: list[ImportIssue] = []
    for line, values in rows:
        problems_before = len(issues)

        def text(
            field: str, limit: int, line: int = line, values: dict[str, str] = values
        ) -> str | None:
            try:
                return clean_text(values.get(field), limit)
            except ValueError as exc:
                issues.append(ImportIssue(row=line, field=field, message=f"is invalid: {exc}"))
                return None

        first, last, name = text("first_name", 100), text("last_name", 100), text("name", 200)
        if not first and not last and name:
            first, _, last = name.partition(" ")
        phone_raw = values.get("phone") or None
        phone, _ = normalise_phone(phone_raw, region)
        email = normalise_email(values.get("email"))
        if phone_raw and not phone:
            issues.append(ImportIssue(row=line, field="phone", message="is not a valid number"))
        if values.get("email") and not email:
            issues.append(ImportIssue(row=line, field="email", message="is not a valid address"))
        if not phone and not email and len(issues) == problems_before:
            issues.append(
                ImportIssue(row=line, field="phone", message="a phone number or email is required")
            )
        source, sub_source = text("source", 80), text("sub_source", 80)
        campaign = text("campaign", 200)
        description = text("description", 4000) or ""
        budget = None
        try:
            budget = parse_budget(values.get("budget"))
        except ValueError as exc:
            issues.append(ImportIssue(row=line, field="budget", message=str(exc)))
        property_types: list[str] = []
        try:
            property_types = parse_property_types(values.get("property_types"))
        except ValueError as exc:
            issues.append(ImportIssue(row=line, field="property_types", message=str(exc)))
        timeline = None
        try:
            timeline = parse_timeline(values.get("purchase_timeline"))
        except ValueError as exc:
            issues.append(ImportIssue(row=line, field="purchase_timeline", message=str(exc)))
        city = text("city", 80)
        nri = None
        try:
            nri = parse_yes_no(values.get("nri"))
        except ValueError as exc:
            issues.append(ImportIssue(row=line, field="nri", message=str(exc)))
        if len(issues) == problems_before:
            good.append(
                ImportRow(
                    line=line,
                    first_name=(first or "")[:100],
                    last_name=(last or "").strip()[:100],
                    phone=phone_raw,
                    phone_e164=phone,
                    email=email,
                    source=source,
                    sub_source=sub_source,
                    campaign=campaign,
                    description=description,
                    budget=budget,
                    property_types=tuple(property_types),
                    purchase_timeline=timeline,
                    city=city,
                    nri=bool(nri),
                )
            )
    return good, issues
