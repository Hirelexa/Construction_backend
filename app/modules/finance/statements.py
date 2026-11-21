"""Reading a bank statement file. Pure functions: no database, nothing is executed or kept.

The file is parsed as CSV with the standard library, with limits on size and rows, and every row is
checked. Problems are collected with their row numbers so a dry run can show all of them at once.
Each
line gets a hash that is unique per account, so uploading an overlapping statement adds only the new
lines. (CSV only: a spreadsheet is saved as CSV first, which also keeps the parser free of
formulas.)
"""

import csv
import hashlib
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from app.modules.finance.schemas import RowIssue

MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 20_000

_ALIASES = {
    "date": {"date", "txn date", "transaction date", "value date", "posting date"},
    "description": {"description", "narration", "particulars", "details", "remarks"},
    "reference": {"reference", "ref", "ref no", "reference no", "cheque no", "utr", "chq/ref no"},
    "debit": {"debit", "withdrawal", "withdrawals", "dr", "debit amount"},
    "credit": {"credit", "deposit", "deposits", "cr", "credit amount"},
    "balance": {"balance", "closing balance", "running balance"},
}
_DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d %b %Y", "%d-%b-%Y", "%d/%m/%y")


@dataclass
class ParsedLine:
    row: int
    txn_date: date
    description: str
    reference: str | None
    debit: Decimal
    credit: Decimal
    balance: Decimal | None
    line_hash: str = ""


@dataclass
class ParsedStatement:
    lines: list[ParsedLine] = field(default_factory=list)
    errors: list[RowIssue] = field(default_factory=list)
    total_rows: int = 0
    file_hash: str = ""


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", name.strip().lower())


def _amount(raw: str | None) -> Decimal | None:
    text = (raw or "").strip().replace(",", "").replace("₹", "")
    if text in ("", "-"):
        return Decimal(0)
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    return value if value >= 0 and value.as_tuple().exponent >= -2 else None  # type: ignore[operator]


def _date(raw: str | None) -> date | None:
    text = (raw or "").strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()  # noqa: DTZ007  (a calendar date)
        except ValueError:
            continue
    return None


def parse_statement(raw: bytes) -> ParsedStatement:
    """Parse and check a CSV statement. Never raises for a bad row: the row is reported."""
    out = ParsedStatement(file_hash=hashlib.sha256(raw).hexdigest())
    if len(raw) > MAX_BYTES:
        out.errors.append(RowIssue(row=0, message="The file is larger than 5 MB."))
        return out
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        out.errors.append(RowIssue(row=0, message="The file is not UTF-8 text. Save it as CSV."))
        return out
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if header is None:
        out.errors.append(RowIssue(row=0, message="The file is empty."))
        return out
    columns: dict[str, int] = {}
    for index, name in enumerate(header):
        for key, names in _ALIASES.items():
            if _norm(name) in names and key not in columns:
                columns[key] = index
    missing = [k for k in ("date", "description") if k not in columns]
    if not ("debit" in columns or "credit" in columns):
        missing.append("debit or credit")
    if missing:
        out.errors.append(RowIssue(row=1, message=f"Missing column: {', '.join(missing)}."))
        return out

    def cell(row: list[str], key: str) -> str | None:
        index = columns.get(key)
        return row[index] if index is not None and index < len(row) else None

    seen: dict[str, int] = {}
    for number, row in enumerate(reader, start=2):
        if not any(c.strip() for c in row):
            continue
        out.total_rows += 1
        if out.total_rows > MAX_ROWS:
            out.errors.append(RowIssue(row=number, message=f"More than {MAX_ROWS} rows."))
            break
        day = _date(cell(row, "date"))
        debit, credit = _amount(cell(row, "debit")), _amount(cell(row, "credit"))
        balance_text = (cell(row, "balance") or "").strip()
        balance = _amount(balance_text) if balance_text else None
        description = (cell(row, "description") or "").strip()
        reference = (cell(row, "reference") or "").strip() or None
        problems: list[str] = []
        if day is None:
            problems.append("The date is not a date (use 2026-11-21 or 21/11/2026).")
        if debit is None or credit is None:
            problems.append("The debit and credit must be amounts with at most 2 decimals.")
        elif (debit > 0) == (credit > 0):
            problems.append("Exactly one of debit and credit must have an amount.")
        if balance_text and balance is None:
            problems.append("The balance is not an amount.")
        if not description:
            problems.append("The description is empty.")
        elif len(description) > 500:
            problems.append("The description is longer than 500 characters.")
        if reference and len(reference) > 100:
            problems.append("The reference is longer than 100 characters.")
        if problems:
            out.errors.extend(RowIssue(row=number, message=p) for p in problems)
            continue
        if day is None or debit is None or credit is None:  # reported above; keeps the types honest
            continue
        base = f"{day}|{debit}|{credit}|{balance}|{reference or ''}|{description}"
        occurrence = seen.get(base, 0)
        seen[base] = occurrence + 1  # two identical lines on one day stay two lines
        out.lines.append(
            ParsedLine(
                row=number,
                txn_date=day,
                description=description,
                reference=reference,
                debit=debit,
                credit=credit,
                balance=balance,
                line_hash=hashlib.sha256(f"{base}|{occurrence}".encode()).hexdigest(),
            )
        )
    return out
