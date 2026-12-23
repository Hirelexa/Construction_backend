"""One bank statement line is the bank's word for one thing only.

A line can back a receipt's clearance, a refund's reconciliation or a match on the reconciliation
screen, never two of them. The checks here are shared by the receipt and the refund so they cannot
disagree. The line is locked (``FOR UPDATE``) while the caller decides, so two requests cannot take
the same line at once; the unique indexes on the tables are the last word.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, UnprocessableError


@dataclass(frozen=True)
class BankLine:
    id: uuid.UUID
    bank_account_id: uuid.UUID
    debit: Decimal
    credit: Decimal


async def lock_free_line(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    line_id: uuid.UUID,
    *,
    side: str,
    amount: Decimal,
    except_submission: uuid.UUID | None = None,
    except_refund: uuid.UUID | None = None,
    except_payment: uuid.UUID | None = None,
) -> BankLine:
    """The line of this project, locked, if it is on the right side, for exactly this amount and not
    already used. ``side`` is ``credit`` (money in) or ``debit`` (money out)."""
    row = (
        await session.execute(
            text(
                "SELECT l.id, l.bank_account_id, l.debit, l.credit FROM bank_statement_lines l"
                " JOIN bank_accounts a ON a.id = l.bank_account_id"
                " AND a.organization_id = l.organization_id"
                " WHERE l.id = :i AND l.organization_id = :o AND a.project_id = :p FOR UPDATE OF l"
            ),
            {"i": line_id, "o": org, "p": project_id},
        )
    ).first()
    if row is None:
        raise UnprocessableError("That bank statement line is not in this project.")
    paid, received = Decimal(row.debit), Decimal(row.credit)
    if side == "credit" and received <= 0:
        raise UnprocessableError("That bank statement line is a debit, not money received.")
    if side == "debit" and paid <= 0:
        raise UnprocessableError("That bank statement line is a credit, not money paid out.")
    on_line = received if side == "credit" else paid
    if on_line != amount:
        raise UnprocessableError(
            f"That bank statement line is for {on_line}, but this is for {amount}."
        )
    used = await session.scalar(
        text(
            "SELECT (EXISTS (SELECT 1 FROM reconciliation_matches m WHERE m.bank_line_id = :l"
            "          AND m.status = 'confirmed'"
            "          AND m.payment_id IS DISTINCT FROM CAST(:xp AS uuid))"
            "     OR EXISTS (SELECT 1 FROM payment_submissions s WHERE s.bank_transaction_id = :l"
            "          AND s.organization_id = :o AND s.id IS DISTINCT FROM CAST(:xs AS uuid))"
            "     OR EXISTS (SELECT 1 FROM refund_requests r WHERE r.bank_transaction_id = :l"
            "          AND r.organization_id = :o AND r.id IS DISTINCT FROM CAST(:xr AS uuid)))"
        ),
        {
            "l": line_id,
            "o": org,
            "xs": except_submission,
            "xr": except_refund,
            "xp": except_payment,
        },
    )
    if used:
        raise ConflictError("That bank statement line is already used for another entry.")
    return BankLine(row.id, row.bank_account_id, paid, received)
