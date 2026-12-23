# ruff: noqa: E501, S608 - long prose lines and fixed SQL fragments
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
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.finance.billing import BillingService
from app.modules.finance.models import BankAccount, PaymentPlan
from app.modules.finance.repository import INVOICE_STATUS, InvoiceFilters, invoice_where
from app.modules.finance.schemas import PaymentCreate
from app.modules.search.helpers import escape_like, join_detail, words
from app.modules.search.types import SearchHit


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


# An invoice is late by its own project's calendar, so "today" comes from the project's timezone.
_PROJECT_TODAY = "(now() AT TIME ZONE pr.timezone)::date"


async def search_invoices(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID | None,
    query: str,
    limit: int,
) -> list[SearchHit]:
    """The invoices whose number or billed-to name contains ``query``, as the invoice list's filter
    does (void invoices are left out, as the list's default view does). Matches that start with the
    text come first, then the newest. The caller checks ``finance:view``. Read-only."""
    # The status filter ("all") never reads today; the real one is worked out in SQL below.
    where, params = invoice_where(InvoiceFilters(q=escape_like(query)), date.min)
    params.pop("today")
    project_clause = ""
    if project_id is not None:
        project_clause = "AND i.project_id = :project"
        params["project"] = project_id
    status = INVOICE_STATUS.replace(":today", _PROJECT_TODAY)
    sql = f"""
        SELECT i.id, i.project_id, i.invoice_number, i.billed_to_name, i.total_amount,
               {status} AS status
          FROM invoices i
          JOIN projects pr ON pr.id = i.project_id AND pr.organization_id = i.organization_id
         WHERE i.organization_id = :org {project_clause} {where}
         ORDER BY CASE WHEN i.invoice_number ILIKE :prefix OR i.billed_to_name ILIKE :prefix
                       THEN 0 ELSE 1 END,
                  i.issued_on DESC, i.id DESC
         LIMIT :limit
    """
    params |= {"org": organization_id, "prefix": f"{escape_like(query)}%", "limit": limit}
    rows = (await session.execute(text(sql), params)).all()
    return [
        SearchHit(
            id=row.id,
            title=row.invoice_number,
            detail=join_detail(row.billed_to_name, f"₹{row.total_amount:,.2f}", words(row.status)),
            project_id=row.project_id,
        )
        for row in rows
    ]


__all__ = [
    "OverdueInvoice",
    "Receipt",
    "count_bank_accounts",
    "count_payment_plans",
    "overdue_invoices",
    "record_booking_receipt",
    "search_invoices",
]


# --- payment plan terms, for the sales plan's receipts and the billing rules ---------------

# The five triggers of the shared contract, for every trigger a plan may carry.
_CONTRACT_TRIGGER = {
    "on_booking": "on_booking",
    "booking": "on_booking",
    "on_agreement": "on_agreement",
    "on_registration": "on_registration",
    "registration_handover": "on_registration",
    "on_date": "on_date",
    "date": "on_date",
    "on_stage": "on_stage",
    "tower_construction": "on_stage",
    "unit_construction": "on_stage",
}


@dataclass(frozen=True)
class PlanStage:
    plan_id: uuid.UUID
    seq: int
    name: str
    percent: Decimal
    trigger: str  # on_booking, on_agreement, on_registration, on_date or on_stage
    due_in_days: int
    expected_on: date | None


async def payment_plan_stages(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    plan_ids: list[uuid.UUID],
) -> dict[uuid.UUID, list[PlanStage]]:
    """The stages of the project's active payment plans, by plan. A plan that is not in this
    project, or is turned off, is absent from the answer."""
    if not plan_ids:
        return {}
    rows = await session.execute(
        text(
            "SELECT m.plan_id, m.seq, m.name, m.percent, m.trigger, m.due_in_days, m.expected_on "
            "FROM payment_plan_milestones m JOIN payment_plans p "
            "  ON p.id = m.plan_id AND p.organization_id = m.organization_id "
            "WHERE m.organization_id = :o AND p.project_id = :p AND p.is_active "
            "  AND m.plan_id = ANY(:ids) ORDER BY m.plan_id, m.seq"
        ),
        {"o": organization_id, "p": project_id, "ids": plan_ids},
    )
    out: dict[uuid.UUID, list[PlanStage]] = {}
    for r in rows:
        out.setdefault(r.plan_id, []).append(
            PlanStage(
                plan_id=r.plan_id,
                seq=r.seq,
                name=r.name,
                percent=r.percent,
                trigger=_CONTRACT_TRIGGER.get(r.trigger, "on_stage"),
                due_in_days=r.due_in_days,
                expected_on=r.expected_on,
            )
        )
    return out


async def stage_release_dates(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    plan_ids: list[uuid.UUID],
) -> dict[tuple[uuid.UUID, int, uuid.UUID | None], date]:
    """When each construction-linked stage is expected to be earned, by plan, stage and tower.

    The date comes from the construction milestone the stage is mapped to for that tower (or for the
    whole project): the date the milestone was approved, else its revised forecast, else its baseline.
    The mapping's offset is the days allowed to pay after the demand, not a delay in earning. It is a
    planning date: whether a demand may really be raised is still decided by the certificate policy
    at billing. A stage with no mapped milestone has no entry, and
    the caller falls back to the plan's own date or leaves the stage unscheduled; nothing is invented."""
    if not plan_ids:
        return {}
    from sqlalchemy import text

    rows = await session.execute(
        text(
            "SELECT m.payment_plan_id, m.sequence, m.tower_id, d.released FROM payment_milestone_mappings m"
            " JOIN payment_plans p ON p.id = m.payment_plan_id AND p.organization_id = m.organization_id"
            " CROSS JOIN LATERAL ("
            "   SELECT coalesce(x.actual_approved_date, x.revised_forecast_date, x.baseline_date) AS released"
            "   FROM (SELECT actual_approved_date, revised_forecast_date, baseline_date"
            "           FROM construction_milestones WHERE id = m.milestone_id AND organization_id = m.organization_id"
            "         UNION ALL"
            "         SELECT actual_approved_date, revised_forecast_date, baseline_date"
            "           FROM unit_milestones WHERE id = m.milestone_id AND organization_id = m.organization_id) x"
            "   LIMIT 1) d"
            " WHERE m.organization_id = :o AND m.project_id = :p AND p.is_active"
            "   AND m.payment_plan_id = ANY(:ids) AND m.trigger = 'on_stage' AND m.unit_id IS NULL"
            "   AND m.plan_version = (SELECT max(version) FROM payment_plan_versions v"
            "                          WHERE v.plan_id = m.payment_plan_id)"
            "   AND d.released IS NOT NULL"
        ),
        {"o": organization_id, "p": project_id, "ids": plan_ids},
    )
    return {(r.payment_plan_id, r.sequence, r.tower_id): r.released for r in rows}


# --- tables for the planning exports ---------------------------------------------------------------


async def finance_table(
    session: AsyncSession,
    caller: Any,
    settings: Any,
    project_id: uuid.UUID,
    kind: str,
    source_id: uuid.UUID,
    on: date,
    tower_id: uuid.UUID | None,
) -> Any:
    """A booking's statement (``statement``) or the receivables ageing (``ageing``)."""
    from app.core.storage import document_storage
    from app.core.tables import Table
    from app.modules.finance.rcv_position import PositionService

    service = PositionService(session, document_storage(settings))
    if kind == "statement":
        pos = await service.position(caller, project_id, source_id, on)
        rows: list[list[Any]] = [
            ["Agreement value", pos.contractual],
            ["Demanded", pos.demanded],
            ["Allocated", pos.allocated],
            ["Cleared by the bank", pos.cleared],
            ["Money not allocated", pos.unapplied],
            ["Overdue", pos.overdue],
            ["Outstanding", pos.outstanding],
            ["Still to be demanded", pos.future],
        ]
        rows += [[f"{s.stage}: due {s.due_on or 'not set'}", s.amount] for s in pos.schedule]
        return Table(f"Statement as at {pos.as_of}", ["Item", f"Amount ({pos.currency})"], rows)
    cursor: str | None = None
    out: list[list[Any]] = []
    while True:
        page = await service.ageing(
            caller, project_id, cursor=cursor, limit=100, as_of=on, bucket=None, tower_id=tower_id,
            booking_id=None, collector_id=None, disputed=None,
        )  # fmt: skip
        out += [
            [str(r.invoice_id), str(r.booking_id), r.bucket, r.due_on.isoformat(), r.outstanding,
             r.promise_on.isoformat() if r.promise_on else None, r.disputed]
            for r in page.items
        ]  # fmt: skip
        cursor = page.next_cursor
        if cursor is None or len(out) >= 5000:
            break
    return Table(
        f"Receivables ageing as at {on}",
        ["Invoice", "Booking", "Bucket", "Due", "Outstanding", "Promised", "Disputed"],
        out,
    )  # fmt: skip


async def check_collection_rows(
    session: Any, org: Any, project_id: Any, actor_id: Any, rows: list[dict[str, Any]]
) -> Any:
    """Collection workbook rows split into accepted and refused (no money is posted)."""
    from app.modules.finance.rcv_import import check_followup_rows

    return await check_followup_rows(session, org, project_id, actor_id, rows)


async def create_collection_followups(
    session: Any, caller: Any, project_id: Any, rows: list[dict[str, Any]]
) -> list[Any]:
    from app.modules.finance.rcv_import import create_followups

    return await create_followups(session, caller, project_id, rows)


# --- bank reconciliation, for the financial planning matches ----------------------------------------

_MATCH_COLUMN = {"payment": "payment_id", "expense": "expense_id"}


async def confirm_bank_match(
    session: Any, org: Any, line_id: Any, kind: str, entry_id: Any, by: Any
) -> Any:
    """Confirm the legacy match of one bank line and one receipt or expense, as the reconciliation
    screen does: the same table, the same database checks (account, side, amount, nothing matched
    twice). A refusal is a conflict and the caller's transaction is left to roll back."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from app.core.errors import ConflictError

    column = _MATCH_COLUMN[kind]
    try:
        async with session.begin_nested():
            existing = (
                await session.execute(
                    text(
                        f"SELECT id, status FROM reconciliation_matches WHERE bank_line_id = :l AND {column} = :e"
                    ),
                    {"l": line_id, "e": entry_id},
                )
            ).first()
            if existing is not None and existing.status == "confirmed":
                return existing.id
            if existing is not None:
                await session.execute(
                    text(
                        "UPDATE reconciliation_matches SET status = 'confirmed', confidence = NULL, decided_by = :by, decided_at = now() WHERE id = :id"
                    ),
                    {"by": by, "id": existing.id},
                )
                match_id = existing.id
            else:
                match_id = (
                    await session.execute(
                        text(
                            f"INSERT INTO reconciliation_matches (organization_id, bank_line_id, kind, {column}, status, decided_by, decided_at)"
                            " VALUES (:o, :l, :k, :e, 'confirmed', :by, now()) RETURNING id"
                        ),
                        {"o": org, "l": line_id, "k": kind, "e": entry_id, "by": by},
                    )
                ).scalar_one()
            await session.execute(
                text(
                    f"DELETE FROM reconciliation_matches WHERE status = 'suggested' AND id <> :id AND (bank_line_id = :l OR {column} = :e)"
                ),
                {"id": match_id, "l": line_id, "e": entry_id},
            )
            return match_id
    except DBAPIError as exc:
        raise ConflictError(
            "The existing reconciliation refuses that match: " + str(exc.orig)[:160]
        ) from exc


async def unmatch_bank_match(session: Any, line_id: Any, kind: str, entry_id: Any, by: Any) -> bool:
    """Undo a confirmed legacy match (it becomes 'rejected', as an unmatch does). False if none."""
    from sqlalchemy import text

    column = _MATCH_COLUMN[kind]
    done = await session.execute(
        text(
            f"UPDATE reconciliation_matches SET status = 'rejected', decided_by = :by, decided_at = now() WHERE bank_line_id = :l AND {column} = :e AND status = 'confirmed'"
        ),
        {"by": by, "l": line_id, "e": entry_id},
    )
    return bool(done.rowcount)


async def legacy_cleared_amount(session: Any, line_id: Any) -> Any:
    """The bank line's amount when the reconciliation screen has matched it, otherwise zero."""
    from decimal import Decimal

    from sqlalchemy import text

    row = (
        await session.execute(
            text(
                "SELECT abs(l.credit - l.debit) AS amount FROM bank_statement_lines l WHERE l.id = :l AND EXISTS"
                " (SELECT 1 FROM reconciliation_matches m WHERE m.bank_line_id = l.id AND m.status = 'confirmed')"
            ),
            {"l": line_id},
        )
    ).first()
    return Decimal(row.amount) if row else Decimal(0)


async def confirm_financing_match(
    session: Any,
    org: Any,
    line_id: Any,
    *,
    source_type: str,
    source_id: Any,
    kind: str,
    principal: Any,
    interest: Any,
    fees: Any,
    reference: str | None,
    by: Any,
) -> Any:
    """Book a bank line of company borrowing and confirm its match, once.

    A drawdown is money in; a repayment, prepayment or fee is money out. The entry is made from the
    record that owns the movement (``source_type``, ``source_id``), so asking again finds it instead of
    posting a second one, and the bank line can only ever be confirmed to one book entry. The amount
    must be the whole bank line: a part of a line has no form in this reconciliation."""
    from decimal import Decimal

    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from app.core.errors import ConflictError

    line = (
        await session.execute(
            text(
                "SELECT l.bank_account_id, l.txn_date, l.debit, l.credit, a.project_id"
                " FROM bank_statement_lines l JOIN bank_accounts a ON a.id = l.bank_account_id"
                " AND a.organization_id = l.organization_id"
                " WHERE l.id = :l AND l.organization_id = :o"
            ),
            {"l": line_id, "o": org},
        )
    ).first()
    if line is None:
        raise ConflictError("The bank line is not in this organization.")
    amount = Decimal(line.credit) if kind == "drawdown" else Decimal(line.debit)
    if amount <= 0 or Decimal(principal) + Decimal(interest) + Decimal(fees) != amount:
        raise ConflictError("The borrowing record does not equal the whole bank line.")
    try:
        async with session.begin_nested():
            entry = (
                await session.execute(
                    text(
                        "SELECT id FROM bank_financing_entries WHERE organization_id = :o"
                        " AND source_type = :t AND source_id = :s AND voided_at IS NULL"
                    ),
                    {"o": org, "t": source_type, "s": source_id},
                )
            ).scalar_one_or_none()
            if entry is None:
                entry = (
                    await session.execute(
                        text(
                            "INSERT INTO bank_financing_entries (organization_id, project_id, bank_account_id,"
                            " kind, amount, principal, interest, fees, entry_date, source_type, source_id,"
                            " reference, created_by) VALUES (:o, :p, :a, :k, :amt, :pr, :i, :f, :d, :t, :s, :r, :by)"
                            " RETURNING id"
                        ),
                        {
                            "o": org,
                            "p": line.project_id,
                            "a": line.bank_account_id,
                            "k": kind,
                            "amt": amount,
                            "pr": principal,
                            "i": interest,
                            "f": fees,
                            "d": line.txn_date,
                            "t": source_type,
                            "s": source_id,
                            "r": (reference or "")[:100] or None,
                            "by": by,
                        },
                    )
                ).scalar_one()
            existing = (
                await session.execute(
                    text(
                        "SELECT id, status FROM reconciliation_matches"
                        " WHERE bank_line_id = :l AND kind = 'financing'"
                    ),
                    {"l": line_id},
                )
            ).first()
            if existing is not None:
                await session.execute(
                    text(
                        "UPDATE reconciliation_matches SET financing_id = :e, status = 'confirmed',"
                        " confidence = NULL, decided_by = :by, decided_at = now() WHERE id = :id"
                    ),
                    {"e": entry, "by": by, "id": existing.id},
                )
                match_id = existing.id
            else:
                match_id = (
                    await session.execute(
                        text(
                            "INSERT INTO reconciliation_matches (organization_id, bank_line_id, kind,"
                            " financing_id, status, decided_by, decided_at)"
                            " VALUES (:o, :l, 'financing', :e, 'confirmed', :by, now()) RETURNING id"
                        ),
                        {"o": org, "l": line_id, "e": entry, "by": by},
                    )
                ).scalar_one()
            await session.execute(
                text(
                    "DELETE FROM reconciliation_matches WHERE status = 'suggested' AND id <> :id"
                    " AND bank_line_id = :l"
                ),
                {"id": match_id, "l": line_id},
            )
            return match_id
    except DBAPIError as exc:
        raise ConflictError(
            "The existing reconciliation refuses that match: " + str(exc.orig)[:160]
        ) from exc


async def unmatch_financing_match(
    session: Any, line_id: Any, *, source_type: str, source_id: Any, by: Any
) -> bool:
    """Undo a confirmed borrowing match: the match is rejected and the book entry voided with it."""
    from sqlalchemy import text

    done = await session.execute(
        text(
            "UPDATE reconciliation_matches m SET status = 'rejected', decided_by = :by, decided_at = now()"
            " FROM bank_financing_entries e WHERE m.bank_line_id = :l AND m.status = 'confirmed'"
            " AND m.financing_id = e.id AND e.source_type = :t AND e.source_id = :s"
            " RETURNING m.financing_id"
        ),
        {"by": by, "l": line_id, "t": source_type, "s": source_id},
    )
    entry = done.scalar_one_or_none()
    if entry is None:
        return False
    await session.execute(
        text(
            "UPDATE bank_financing_entries SET voided_at = now(), voided_by = :by,"
            " void_reason = 'Match reversed' WHERE id = :e AND voided_at IS NULL"
        ),
        {"by": by, "e": entry},
    )
    return True
