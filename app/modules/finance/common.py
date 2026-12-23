"""Small pure helpers: financial-year series, number formats, rounding and keyset cursors."""

import base64
import binascii
import uuid
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.core.errors import AppError, ConflictError, LockedPeriodError, UnprocessableError

CENT = Decimal("0.01")


class IdempotencyKeyReusedError(AppError):
    status_code = 409
    code = "idempotency_key_reused"
    message = "This Idempotency-Key was already used for a different request."


def need[T](value: T | None, what: str = "A required value") -> T:
    """Narrow an optional value that the request schema has already guaranteed. An error, not an
    assert, so it still holds when Python runs with assertions off."""
    if value is None:
        raise UnprocessableError(f"{what} is missing.")
    return value


def money(value: Decimal | int | str) -> Decimal:
    """Two places, half up. Rounding happens once, at the edge."""
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def financial_year(day: date) -> str:
    """The Indian financial year of a date, April to March: 2026-11-21 is '2026-27'."""
    start = day.year if day.month >= 4 else day.year - 1
    return f"{start}-{(start + 1) % 100:02d}"


def invoice_number(series: str, seq: int) -> str:
    return f"INV/{series}/{seq:04d}"


def receipt_number(series: str, seq: int) -> str:
    return f"RC/{series}/{seq:04d}"


def encode_cursor(day: date, ident: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(f"{day.isoformat()}|{ident}".encode()).decode()


def decode_cursor(cursor: str) -> tuple[date, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode()).decode()
        day, _, ident = raw.partition("|")
        return date.fromisoformat(day), uuid.UUID(ident)
    except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise UnprocessableError("The cursor is not valid.") from exc


def month_start(day: date) -> date:
    return day.replace(day=1)


def next_month(day: date) -> date:
    return date(day.year + (day.month == 12), day.month % 12 + 1, 1)


def translate_db_error(exc: Exception) -> AppError:
    """A database rule that the pre-checks did not catch, in words a person can act on. The
    database is the last wall: this only turns its refusal into the one error envelope."""
    text = str(getattr(exc, "orig", exc))
    if "locked_period:" in text:
        return LockedPeriodError(text.split("locked_period:", 1)[1].strip().split("\n")[0][:300])
    known: dict[str, AppError] = {
        "uq_payments_reference": ConflictError(
            "This cheque, UTR or reference was already recorded for the same amount."
        ),
        "uq_invoices_one_live_per_milestone": ConflictError(
            "This milestone already has an invoice."
        ),
        "uq_payment_plans_project_id_name": ConflictError("A plan with this name already exists."),
        "uq_payment_plans_one_default": ConflictError("The project already has a default plan."),
        "uq_payment_plans_one_per_tower": ConflictError(
            "This tower already has a plan in use. Turn that plan off first."
        ),
        "fk_payment_plans_tower_id_towers": UnprocessableError("The tower was not found."),
        "uq_bank_accounts_project_id_name": ConflictError(
            "A bank account with this name already exists."
        ),
        "uq_expense_heads_organization_id_name": ConflictError(
            "A head with this name already exists."
        ),
        "uq_completion_snapshots_project_id_as_of": ConflictError(
            "A completion figure is already recorded for this date."
        ),
        "uq_cancellation_settlements_booking_id": ConflictError(
            "This booking already has a settlement."
        ),
        "uq_bank_statements_bank_account_id_sha256": ConflictError(
            "This statement was already uploaded for this account."
        ),
        "uq_matches_line_confirmed": ConflictError("This bank line is already matched."),
        "uq_matches_payment_confirmed": ConflictError("This payment is already matched."),
        "uq_matches_expense_confirmed": ConflictError("This expense is already matched."),
        "uq_matches_adjustment_confirmed": ConflictError("This adjustment is already matched."),
        "ck_expense_heads_not_marketing": UnprocessableError(
            "Marketing is not a head: its cost is read from the spend log."
        ),
        "ck_invoices_received_range": ConflictError(
            "An invoice cannot receive more than its total."
        ),
        "ck_payments_allocated_range": ConflictError(
            "A payment cannot allocate more than its amount."
        ),
        "ck_invoices_void_only_unpaid": ConflictError(
            "An invoice with money received against it cannot be voided."
        ),
        "ck_settlement_forfeit": UnprocessableError(
            "The forfeited amount cannot be more than the amount received."
        ),
        "add up to": UnprocessableError(text.split("ERROR:")[-1].strip().split("\n")[0]),
        "is closed for this bank account": ConflictError(
            "That month is closed for this bank account. Reopen it first."
        ),
        "still has": ConflictError("The payment still has allocations. Void them first."),
        "is a record and cannot be edited": ConflictError(
            "This is a record and cannot be edited: void it and enter a new one."
        ),
        "more than the refund due": ConflictError(
            "The refunds on this settlement would be more than the refund due."
        ),
        "does not equal the bank line": UnprocessableError(
            "The amount does not equal the bank line."
        ),
        "different accounts": UnprocessableError(
            "The entry and the bank line are in different accounts."
        ),
        "missing, void or not recorded": UnprocessableError(
            "That entry is missing, void or not recorded, so it cannot be matched."
        ),
        "cannot be allocated": ConflictError(
            "That payment cannot be allocated: it is not recorded."
        ),
        "is void": ConflictError("That invoice is void."),
    }
    for needle, error in known.items():
        if needle in text:
            return error
    return ConflictError("The change was refused by a rule of the database.")
