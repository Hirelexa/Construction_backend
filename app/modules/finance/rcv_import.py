# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Customer collection workbook: each row is a follow-up on an unpaid invoice.

A row never posts money. It opens (or is refused as) a collection follow-up, the same record the
Collections screen makes by hand, so the one-live-follow-up-per-invoice rule and the audit trail apply.
"""

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import planning_contract as c
from app.modules.auth.dependencies import ModuleCaller
from app.modules.finance.rcv_position import PositionService


def _issue(code: str, message: str, field: str | None = None) -> c.Issue:
    return c.Issue(code=code, message=message, severity="blocking", field=field)


async def check_followup_rows(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    actor_id: uuid.UUID,
    rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[c.PlanningImportRowIssue]]:
    """Rows that can become follow-ups (with the invoice and owner resolved) and those that cannot."""
    accepted: list[dict[str, Any]] = []
    errors: list[c.PlanningImportRowIssue] = []
    seen: set[str] = set()
    for row in rows:

        def refuse(
            code: str, message: str, field: str | None = None, row: dict[str, Any] = row
        ) -> None:
            errors.append(
                c.PlanningImportRowIssue(row=row["row"], issue=_issue(code, message, field))
            )

        number = row["invoice_number"]
        if number in seen:
            refuse("duplicate_row", "This invoice already appears above.", "invoice_number")
            continue
        seen.add(number)
        invoice = (
            await session.execute(
                text(
                    "SELECT i.id, i.total_amount, i.received_amount,"
                    " EXISTS (SELECT 1 FROM collection_followups f WHERE f.invoice_id = i.id"
                    " AND f.status <> 'resolved') AS live"
                    " FROM invoices i WHERE i.project_id = :p AND i.organization_id = :o"
                    " AND i.invoice_number = :n AND i.voided_at IS NULL"
                ),
                {"p": project_id, "o": org, "n": number},
            )
        ).first()
        if invoice is None:
            refuse("invoice_unknown", f"No open invoice is numbered '{number}'.", "invoice_number")
            continue
        outstanding = Decimal(invoice.total_amount) - Decimal(invoice.received_amount)
        if outstanding <= 0:
            refuse("invoice_paid", "The invoice is paid; there is nothing to follow up.")
            continue
        if invoice.live:
            refuse("followup_exists", "This invoice already has a follow-up in progress.")
            continue
        if row.get("amount_due") is not None and Decimal(row["amount_due"]) != outstanding:
            refuse(
                "amount_differs",
                f"The workbook says {row['amount_due']} is due but the invoice is owed {outstanding}.",
                "amount_due",
            )
            continue
        owner_id: uuid.UUID | None = actor_id
        if row.get("owner_email"):
            owner_id = await session.scalar(
                text("SELECT id FROM users WHERE organization_id = :o AND lower(email) = :e"),
                {"o": org, "e": row["owner_email"].lower()},
            )
            if owner_id is None:
                refuse("owner_unknown", "No user has that e-mail address.", "owner_email")
                continue
        accepted.append({**row, "invoice_id": str(invoice.id), "owner_id": str(owner_id)})
    return accepted, errors


async def create_followups(
    session: AsyncSession, caller: ModuleCaller, project_id: uuid.UUID, rows: list[dict[str, Any]]
) -> list[uuid.UUID]:
    service = PositionService(session)
    made: list[uuid.UUID] = []
    for row in rows:
        created = await service.create_row(
            caller,
            project_id,
            c.FollowupCreate(
                invoice_id=uuid.UUID(row["invoice_id"]),
                owner_id=uuid.UUID(row["owner_id"]),
                promise_on=date.fromisoformat(row["promise_on"]) if row.get("promise_on") else None,
                next_on=date.fromisoformat(row["next_on"]),
                reason=row["reason"],
            ),
        )
        made.append(created.id)
    return made
