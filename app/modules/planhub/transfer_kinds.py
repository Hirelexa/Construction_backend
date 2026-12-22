# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Marketing and collection workbooks: readers that turn a sheet into rows for the import preview.

Marketing: key/value assumption rows, then a channel block (the layout of the sample workbook).
Collections: one row per unpaid invoice (invoice number, next contact date, optional promise, owner,
reason and amount due).
"""

import re
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import planning_contract as c
from app.core.errors import UnprocessableError
from app.core.xlsx import read_rows

MARKETING_FIELDS = {
    "assumption": True,
    "value": True,
    "channel": True,
    "share": True,
    "cpl": True,
    "paid": False,
}
RECEIVABLES_FIELDS = {
    "invoice_number": True,
    "next_on": True,
    "promise_on": False,
    "owner_email": False,
    "reason": False,
    "amount_due": False,
}
RATIOS = ("qualification", "visit", "attendance", "negotiation", "closing")
COUNTS = ("target", "cycle_days", "qualified", "completed_visits", "negotiations")
REQUIRED = ("target", "cycle_days", *RATIOS)
MAX_ROWS = 2000


def bindings(body: c.ImportInput, allowed: dict[str, bool]) -> dict[str, str]:
    fields: dict[str, str] = {}
    for binding in body.columns:
        if binding.field not in allowed:
            raise UnprocessableError(f"'{binding.field}' is not a field of this workbook.")
        if binding.field in fields:
            raise UnprocessableError(f"'{binding.field}' is mapped to two columns.")
        fields[binding.field] = binding.column.strip()
    for need, required in allowed.items():
        if required and need not in fields:
            raise UnprocessableError(f"Map a column to '{need}'.")
    return fields


def locate(
    sheet: list[tuple[int, list[str]]], fields: dict[str, str], after: int = 0
) -> tuple[int, dict[str, int]]:
    """The first row after `after` that names every mapped column; a column given as a letter is that
    sheet column (for a column with no heading)."""
    letters = {k: v for k, v in fields.items() if re.fullmatch(r"[A-Za-z]{1,2}", v)}
    named = {k: v.lower() for k, v in fields.items() if k not in letters}
    for number, cells in sheet:
        if number <= after:
            continue
        lowered = [x.strip().lower() for x in cells]
        if all(name in lowered for name in named.values()):
            index = {k: lowered.index(v) for k, v in named.items()}
            for k, letter in letters.items():
                n = 0
                for ch in letter.upper():
                    n = n * 26 + ord(ch) - 64
                index[k] = n - 1
            return number, index
    raise UnprocessableError("The mapped column names were not found together in any row.")


def cell(cells: list[str], index: int | None) -> str:
    return "" if index is None or index >= len(cells) else cells[index].strip()


def _issue(row: int, code: str, message: str, field: str | None = None) -> c.PlanningImportRowIssue:
    return c.PlanningImportRowIssue(
        row=row, issue=c.Issue(code=code, message=message, severity="blocking", field=field)
    )


def _number(raw: str) -> Decimal:
    value = Decimal(raw.replace(",", "").replace("%", "").strip())
    if not value.is_finite() or value < 0:
        raise InvalidOperation
    return value


def _date(raw: str) -> date:
    """An ISO date, or day/month/year, or the serial number of a spreadsheet date."""
    raw = raw.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return date.fromisoformat(raw)
    m = re.fullmatch(r"(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})", raw)
    if m:
        return date(int(m[3]), int(m[2]), int(m[1]))
    serial = _number(raw)
    return date.fromordinal(date(1899, 12, 30).toordinal() + int(serial))


def read_marketing(
    raw: bytes, body: c.ImportInput
) -> tuple[dict[str, Any], list[c.PlanningImportRowIssue]]:
    fields = bindings(body, MARKETING_FIELDS)
    sheet = read_rows(raw, max_rows=MAX_ROWS + 50)
    a_fields = {k: fields[k] for k in ("assumption", "value")}
    c_fields = {k: v for k, v in fields.items() if k not in a_fields}
    a_at, a_idx = locate(sheet, a_fields)
    c_at, c_idx = locate(sheet, c_fields)
    errors: list[c.PlanningImportRowIssue] = []
    found: dict[str, str] = {}
    for number, cells in sheet:
        if number <= a_at or (number >= c_at and c_at > a_at):
            continue
        key = cell(cells, a_idx["assumption"]).lower()
        if not key:
            continue
        if key not in {*RATIOS, *COUNTS, "cancellation"}:
            errors.append(
                _issue(number, "assumption_unknown", f"'{key}' is not a known assumption.")
            )
            continue
        if key in found:
            errors.append(_issue(number, "duplicate_row", f"'{key}' appears twice."))
            continue
        found[key] = cell(cells, a_idx["value"])
    for need in REQUIRED:
        if need not in found:
            errors.append(_issue(a_at, "assumption_missing", f"'{need}' is missing.", need))
    parsed: dict[str, Any] = {"rates": {}, "pipeline": {}}
    for key, raw_value in found.items():
        row = next((n for n, cl in sheet if cell(cl, a_idx["assumption"]).lower() == key), a_at)
        try:
            if key in RATIOS:
                m = re.fullmatch(r"\s*(\d+)\s*[/:]\s*(\d+)\s*", raw_value)
                if not m or int(m[1]) < 1 or int(m[2]) < 1:
                    raise InvalidOperation
                parsed["rates"][key] = {"numerator": int(m[1]), "denominator": int(m[2])}
            elif key == "cancellation":
                parsed["rates"]["cancellation"] = str(_number(raw_value))
            else:
                value = _number(raw_value)
                if value != value.to_integral():
                    raise InvalidOperation
                if key in ("qualified", "completed_visits", "negotiations"):
                    parsed["pipeline"][key] = int(value)
                else:
                    parsed[key] = int(value)
        except (InvalidOperation, ValueError):
            errors.append(
                _issue(row, "number_invalid", f"'{raw_value}' is not valid for '{key}'.", key)
            )
    parsed["rates"].setdefault("cancellation", "0")
    for k in ("qualified", "completed_visits", "negotiations"):
        parsed["pipeline"].setdefault(k, 0)
    channels: list[dict[str, Any]] = []
    seen: set[str] = set()
    for number, cells in sheet:
        if number <= c_at:
            continue
        name = cell(cells, c_idx["channel"])
        if not name:
            continue
        if name.lower() in seen:
            errors.append(_issue(number, "duplicate_row", f"Channel '{name}' appears twice."))
            continue
        seen.add(name.lower())
        try:
            share, cpl = _number(cell(cells, c_idx["share"])), _number(cell(cells, c_idx["cpl"]))
        except (InvalidOperation, ValueError):
            errors.append(
                _issue(number, "number_invalid", "Share and cost per lead must be numbers.")
            )
            continue
        paid = cell(cells, c_idx.get("paid")).lower() in ("yes", "y", "true", "1", "paid")
        channels.append(
            {"name": name, "share": str(share), "cpl": f"{cpl:.2f}", "paid": paid, "row": number}
        )
    if not channels:
        errors.append(_issue(c_at, "channels_missing", "List at least one channel."))
    parsed["channels"] = channels
    return parsed, errors


async def marketing_draft(
    session: AsyncSession,
    org: uuid.UUID,
    parsed: dict[str, Any],
    sales_plan: tuple[uuid.UUID, str],
    month: date,
) -> tuple[dict[str, Any] | None, list[c.PlanningImportRowIssue]]:
    """The draft the rows describe, with channel names resolved to this organization's lead sources."""
    sources = {
        r.name.strip().lower(): r.id
        for r in await session.execute(
            text("SELECT id, name FROM lead_sources WHERE organization_id = :o"), {"o": org}
        )
    }
    errors: list[c.PlanningImportRowIssue] = []
    channels = []
    for ch in parsed["channels"]:
        found = sources.get(ch["name"].lower())
        if found is None:
            errors.append(
                _issue(
                    ch["row"],
                    "channel_unknown",
                    f"No lead source is called '{ch['name']}'.",
                    "channel",
                )
            )
            continue
        channels.append(
            {"channel_id": str(found), "share": ch["share"], "cpl": ch["cpl"], "paid": ch["paid"]}
        )
    if errors:
        return None, errors
    return {
        "sales_plan_id": str(sales_plan[0]),
        "month": month.isoformat(),
        "currency": sales_plan[1],
        "target": parsed["target"],
        "rates": parsed["rates"],
        "pipeline": parsed["pipeline"],
        "cycle_days": parsed["cycle_days"],
        "channels": channels,
    }, []


def read_receivables(
    raw: bytes, body: c.ImportInput
) -> tuple[list[dict[str, Any]], list[c.PlanningImportRowIssue]]:
    fields = bindings(body, RECEIVABLES_FIELDS)
    sheet = read_rows(raw, max_rows=MAX_ROWS + 50)
    at, idx = locate(sheet, fields)
    rows: list[dict[str, Any]] = []
    errors: list[c.PlanningImportRowIssue] = []
    summary = re.compile(r"^(grand\s+)?(total|sum|subtotal)\b", re.IGNORECASE)
    for number, cells in sheet:
        if number <= at:
            continue
        invoice = cell(cells, idx["invoice_number"])
        if not invoice or summary.match(invoice):
            continue
        try:
            row: dict[str, Any] = {
                "row": number,
                "invoice_number": invoice,
                "next_on": _date(cell(cells, idx["next_on"])).isoformat(),
                "reason": cell(cells, idx.get("reason")) or "Imported collection follow-up",
            }
            if cell(cells, idx.get("promise_on")):
                row["promise_on"] = _date(cell(cells, idx["promise_on"])).isoformat()
            if cell(cells, idx.get("owner_email")):
                row["owner_email"] = cell(cells, idx["owner_email"])
            if cell(cells, idx.get("amount_due")):
                row["amount_due"] = f"{_number(cell(cells, idx['amount_due'])):.2f}"
        except (InvalidOperation, ValueError):
            errors.append(
                _issue(number, "value_invalid", "A date or amount in this row cannot be read.")
            )
            continue
        if len(row["reason"]) < 3:
            row["reason"] = "Imported collection follow-up"
        rows.append(row)
    if not rows and not errors:
        raise UnprocessableError("No invoice rows were found under the mapped columns.")
    if len(rows) + len(errors) > MAX_ROWS:
        raise UnprocessableError(f"The file has more than {MAX_ROWS} rows.")
    return rows, errors
