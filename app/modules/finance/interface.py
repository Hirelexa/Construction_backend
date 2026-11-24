"""The finance module's public interface for other modules.

``count_bank_accounts`` and ``count_payment_plans`` are read-only; the project setup status
uses them.

For the booking form (sales):

Sales never reaches into finance's models, repository or services. It calls this function, which
records the booking amount as a real receipt with the same rules as ``POST /payments``: the booking
must be live, the date cannot be in the future, a cheque or draft needs its number and date, cash
is limited per person per day, and the same cheque or UTR cannot be recorded twice. The receipt gets
its number from the project's receipt series and an audit entry. **Nothing here commits**: the
caller's transaction decides, so the booking and its receipt are saved together or not at all.

The caller checks the permission (``finance:payments``) before calling.
"""

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.finance.billing import BillingService
from app.modules.finance.models import BankAccount, PaymentPlan
from app.modules.finance.schemas import PaymentCreate


@dataclass(frozen=True)
class Receipt:
    payment_id: uuid.UUID
    receipt_number: str


async def record_booking_receipt(
    session: AsyncSession,
    settings: Settings,
    ctx: AuthContext,
    client: ClientInfo,
    *,
    project_id: uuid.UUID,
    booking_id: uuid.UUID,
    amount: Decimal,
    mode: str,
    reference: str | None,
    instrument_date: date | None,
    received_on: date,
    drawee_bank: str | None,
    key: str,
) -> Receipt:
    """Record ``amount`` received for the booking. ``key`` is the payment's own idempotency key
    (8 to 100 letters, digits, ``-`` or ``_``)."""
    billing = BillingService(
        session,
        cash_limit=settings.finance_cash_receipt_limit,
        default_tax=settings.finance_default_tax_percent,
    )
    row, _created = await billing.record_payment(
        ctx,
        project_id,
        PaymentCreate(
            booking_id=booking_id,
            amount=amount,
            mode=mode,
            reference=reference,
            instrument_date=instrument_date,
            received_on=received_on,
            drawee_bank=drawee_bank,
            auto_allocate=True,
        ),
        key,
        client,
        commit=False,
    )
    return Receipt(payment_id=row.id, receipt_number=row.receipt_number)


async def count_bank_accounts(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> int:
    """How many bank accounts the project has (active or not). Read-only."""
    return (
        await session.scalar(
            select(func.count())
            .select_from(BankAccount)
            .where(
                BankAccount.organization_id == organization_id, BankAccount.project_id == project_id
            )
        )
        or 0
    )


async def count_payment_plans(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> int:
    """How many payment plans the project has (active or not). Read-only."""
    return (
        await session.scalar(
            select(func.count())
            .select_from(PaymentPlan)
            .where(
                PaymentPlan.organization_id == organization_id, PaymentPlan.project_id == project_id
            )
        )
        or 0
    )


@dataclass(frozen=True)
class OverdueInvoice:
    organization_id: uuid.UUID
    project_id: uuid.UUID
    invoice_id: uuid.UUID
    invoice_number: str
    billed_to: str
    balance: Decimal
    due_date: date


async def overdue_invoices(
    session: AsyncSession, *, within_days: int = 14, limit: int = 500, offset: int = 0
) -> list[OverdueInvoice]:
    """Unpaid invoices that went past their due date in the last ``within_days`` days, for the
    reminder job. "Past due" is in the project's own calendar, as the invoice list counts it. Runs
    outside any organization (the job's role sees every one). Read-only."""
    rows = await session.execute(
        text(
            """
            SELECT i.organization_id, i.project_id, i.id, i.invoice_number, i.billed_to_name,
                   i.total_amount - i.received_amount AS balance, i.due_date
              FROM invoices i
              JOIN projects p ON p.id = i.project_id AND p.organization_id = i.organization_id
             WHERE i.voided_at IS NULL AND i.received_amount < i.total_amount
               AND i.due_date < (now() AT TIME ZONE p.timezone)::date
               AND i.due_date >= (now() AT TIME ZONE p.timezone)::date - CAST(:days AS integer)
             ORDER BY i.due_date, i.id
             LIMIT :limit OFFSET :offset
            """
        ),
        {"days": within_days, "limit": limit, "offset": offset},
    )
    return [
        OverdueInvoice(
            organization_id=r.organization_id,
            project_id=r.project_id,
            invoice_id=r.id,
            invoice_number=r.invoice_number,
            billed_to=r.billed_to_name,
            balance=r.balance,
            due_date=r.due_date,
        )
        for r in rows.all()
    ]


__all__ = [
    "OverdueInvoice",
    "Receipt",
    "count_bank_accounts",
    "count_payment_plans",
    "overdue_invoices",
    "record_booking_receipt",
]
