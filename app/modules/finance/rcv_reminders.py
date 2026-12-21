# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Is it still right to send this payment reminder? Asked when it is queued and again when it is
about to go. External sending is a separate, disabled-by-default adapter; this only decides.

A reminder is not sent when the invoice is paid, void or has nothing outstanding, the booking is
cancelled, the demand is in dispute, the buyer has not opted in on that channel (or has opted out),
or the message template for it exists and is not approved. An in-app reminder needs no consent.
"""

import uuid
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def reminder_blocker(
    session: AsyncSession,
    organization_id: uuid.UUID,
    invoice_id: uuid.UUID,
    channel: str,
    rule_name: str,
) -> str | None:
    """The reason not to send now, or None. Reads current records, never a cached answer."""
    row = (
        await session.execute(
            text(
                "SELECT i.project_id, i.total_amount, i.received_amount, i.voided_at, b.status AS booking_status,"
                " b.lead_id FROM invoices i JOIN bookings b ON b.id = i.booking_id"
                " WHERE i.id = :i AND i.organization_id = :o"
            ),
            {"i": invoice_id, "o": organization_id},
        )
    ).first()
    if row is None:
        return "invoice_missing"
    if row.voided_at is not None:
        return "void"
    if row.booking_status == "cancelled":
        return "cancelled"
    if Decimal(row.total_amount) - Decimal(row.received_amount) <= 0:
        return "paid"
    disputed = await session.scalar(
        text("SELECT 1 FROM collection_followups WHERE invoice_id = :i AND status = 'disputed'"),
        {"i": invoice_id},
    )
    if disputed is not None:
        return "disputed"
    if channel != "in_app":
        consent = await session.scalar(
            text(
                "SELECT status FROM lead_consents WHERE lead_id = :l AND channel = :c"
                " AND organization_id = :o"
            ),
            {"l": row.lead_id, "c": channel, "o": organization_id},
        )
        if consent != "opted_in":
            return "no_consent" if consent is None else "opted_out"
        template = await session.scalar(
            text(
                "SELECT approval FROM message_templates WHERE project_id = :p AND organization_id = :o"
                " AND name = :n AND channel = :c"
            ),
            {"p": row.project_id, "o": organization_id, "n": rule_name, "c": channel},
        )
        if template is not None and template != "approved":
            return "template_not_approved"
    return None
