"""Data access only: no business rules, no commits.

Every method takes the organization and filters on it. Row level security is a second wall behind
this one. Reads are projections (columns, not entities) with the buyer and the reconciliation state
joined in the same query, so a page of 100 invoices is a fixed number of queries. Bookings, buyers
and
the marketing spend belong to other modules, so they are read by table and column name.
"""

# ruff: noqa: S608, E501  (SQL text: fragments are fixed constants and every value is a bound parameter)

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utcnow
from app.modules.finance.models import (
    BankAccount,
    BookingMilestone,
    CancellationSettlement,
    CompletionSnapshot,
    Expense,
    ExpenseHead,
    Investment,
    Invoice,
    InvoiceReminder,
    Payment,
    PaymentAllocation,
    PaymentPlan,
    PaymentPlanMilestone,
)

# What a payment's reconciliation looks like, from the matches (never stored on the payment).
RECON_STATE = """
  CASE
    WHEN EXISTS (SELECT 1 FROM reconciliation_matches m
                 WHERE m.payment_id = p.id AND m.status = 'confirmed') THEN 'reconciled'
    WHEN EXISTS (SELECT 1 FROM reconciliation_matches m
                 WHERE m.payment_id = p.id AND m.status = 'suggested') THEN 'match_suggested'
    ELSE 'unmatched'
  END"""

# Paid, partly paid, overdue (past due in the project's calendar and not paid), open, void.
INVOICE_STATUS = """
  CASE
    WHEN i.voided_at IS NOT NULL THEN 'void'
    WHEN i.received_amount >= i.total_amount THEN 'paid'
    WHEN i.due_date < :today THEN 'overdue'
    WHEN i.received_amount > 0 THEN 'partly_paid'
    ELSE 'open'
  END"""


@dataclass(frozen=True)
class InvoiceFilters:
    """One filter object for the list and the tiles, so the tiles always agree with the list."""

    status: str = "all"  # all (not void), open (unpaid, not late), overdue, paid, void
    booking_id: uuid.UUID | None = None
    milestone_id: uuid.UUID | None = None
    date_from: date | None = None
    date_to: date | None = None  # exclusive
    q: str | None = None


@dataclass(frozen=True)
class PaymentFilters:
    booking_id: uuid.UUID | None = None
    mode: str | None = None
    status: str | None = None
    unallocated: bool | None = None
    date_from: date | None = None
    date_to: date | None = None  # exclusive


@dataclass(frozen=True)
class ExpenseFilters:
    head_id: uuid.UUID | None = None
    date_from: date | None = None
    date_to: date | None = None  # exclusive
    voided: bool | None = None  # None: both


def invoice_where(f: InvoiceFilters, today: date) -> tuple[str, dict[str, Any]]:
    """The WHERE fragment (after the project and organization conditions) and its parameters."""
    parts: list[str] = []
    params: dict[str, Any] = {"today": today}
    status = f.status
    if status == "all":
        parts.append("i.voided_at IS NULL")
    elif status == "open":
        parts.append(
            "i.voided_at IS NULL AND i.received_amount < i.total_amount AND i.due_date >= :today"
        )
    elif status == "overdue":
        parts.append(
            "i.voided_at IS NULL AND i.received_amount < i.total_amount AND i.due_date < :today"
        )
    elif status == "paid":
        parts.append("i.voided_at IS NULL AND i.received_amount >= i.total_amount")
    elif status == "void":
        parts.append("i.voided_at IS NOT NULL")
    if f.booking_id is not None:
        parts.append("i.booking_id = :booking_id")
        params["booking_id"] = f.booking_id
    if f.milestone_id is not None:
        parts.append("i.milestone_id = :milestone_id")
        params["milestone_id"] = f.milestone_id
    if f.date_from is not None:
        parts.append("i.issued_on >= :date_from")
        params["date_from"] = f.date_from
    if f.date_to is not None:
        parts.append("i.issued_on < :date_to")
        params["date_to"] = f.date_to
    if f.q:
        # The flat too, by a sub-query, so the tiles and the list (which join different tables)
        # both accept it.
        parts.append(
            "(i.invoice_number ILIKE :q OR i.billed_to_name ILIKE :q OR EXISTS ("
            "SELECT 1 FROM bookings qb JOIN units qu ON qu.id = qb.unit_id "
            "AND qu.organization_id = qb.organization_id WHERE qb.id = i.booking_id "
            "AND qb.organization_id = i.organization_id AND qu.number ILIKE :q))"
        )
        params["q"] = f"%{f.q}%"
    return (" AND " + " AND ".join(parts)) if parts else "", params


def payment_where(f: PaymentFilters) -> tuple[str, dict[str, Any]]:
    parts: list[str] = []
    params: dict[str, Any] = {}
    if f.booking_id is not None:
        parts.append("p.booking_id = :booking_id")
        params["booking_id"] = f.booking_id
    if f.mode is not None:
        parts.append("p.mode = :mode")
        params["mode"] = f.mode
    if f.status is not None:
        parts.append("p.status = :status")
        params["status"] = f.status
    if f.unallocated is True:
        parts.append("p.status = 'recorded' AND p.allocated_amount < p.amount")
    elif f.unallocated is False:
        parts.append("p.allocated_amount >= p.amount")
    if f.date_from is not None:
        parts.append("p.received_on >= :date_from")
        params["date_from"] = f.date_from
    if f.date_to is not None:
        parts.append("p.received_on < :date_to")
        params["date_to"] = f.date_to
    return (" AND " + " AND ".join(parts)) if parts else "", params


class FinanceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- other modules' data, read by name ------------------------------------------------------

    async def project(self, org: uuid.UUID, project_id: uuid.UUID) -> Row[Any] | None:
        """The project's timezone and today's date there, worked out by Postgres."""
        return (
            await self.session.execute(
                text(
                    "SELECT id, timezone, (CAST(:now AS timestamptz) AT TIME ZONE timezone)::date AS today "
                    "FROM projects WHERE id = :p AND organization_id = :o"
                ),
                {"p": project_id, "o": org, "now": utcnow()},
            )
        ).first()

    async def demand_context(
        self, org: uuid.UUID, project_id: uuid.UUID, invoice_id: uuid.UUID
    ) -> Row[Any] | None:
        """What the demand letter prints for one invoice: the invoice, its milestone's trigger,
        the flat, the project and its collection account, the buyers (primary first) and the
        primary buyer's email (an invoice keeps no email of its own)."""
        return (
            await self.session.execute(
                text(
                    """
                    SELECT i.issued_on, i.due_date, i.milestone_name, i.taxable_amount,
                           i.tax_amount, i.total_amount, i.voided_at, i.billed_to_name,
                           (SELECT c.email::text
                              FROM booking_parties bp
                              JOIN customers c ON c.id = bp.customer_id
                                              AND c.organization_id = bp.organization_id
                             WHERE bp.booking_id = b.id AND bp.role = 'primary') AS billed_to_email,
                           m.trigger AS milestone_trigger,
                           u.number AS unit_number, u.floor,
                           p.name AS project_name,
                           p.collection_account_name, p.collection_account_no,
                           p.collection_ifsc, p.collection_bank, p.collection_branch,
                           (SELECT string_agg(
                                       trim(concat_ws(' ', nullif(rtrim(c.salutation, '.'), '') || '.',
                                                      upper(c.full_name))),
                                       ' & ' ORDER BY (bp.role <> 'primary'), c.full_name)
                              FROM booking_parties bp
                              JOIN customers c ON c.id = bp.customer_id
                                              AND c.organization_id = bp.organization_id
                             WHERE bp.booking_id = b.id) AS buyers
                      FROM invoices i
                      JOIN bookings b ON b.id = i.booking_id AND b.organization_id = i.organization_id
                      JOIN units u ON u.id = b.unit_id AND u.organization_id = b.organization_id
                      JOIN projects p ON p.id = i.project_id AND p.organization_id = i.organization_id
                      LEFT JOIN booking_milestones m ON m.id = i.milestone_id
                     WHERE i.id = :i AND i.project_id = :p AND i.organization_id = :o
                    """
                ),
                {"i": invoice_id, "p": project_id, "o": org},
            )
        ).first()

    async def booking(
        self, org: uuid.UUID, project_id: uuid.UUID, booking_id: uuid.UUID
    ) -> Row[Any] | None:
        return (
            await self.session.execute(
                text(
                    """
                    SELECT b.id, b.booking_number, b.status, b.agreement_value, b.buyer_name,
                           b.booked_on, b.registered_on, b.cancelled_at, b.gst_rate,
                           (SELECT u.tower_id FROM units u WHERE u.id = b.unit_id) AS tower_id,
                           (SELECT coalesce(sum(cl.amount), 0) FROM charge_lines cl
                             WHERE cl.booking_id = b.id AND cl.organization_id = b.organization_id
                               AND cl.name LIKE 'GST (%%') AS gst_in_value,
                           (SELECT concat_ws(', ', c.address_line, c.city, c.state, c.postal_code)
                              FROM booking_parties bp
                              JOIN customers c ON c.id = bp.customer_id
                                              AND c.organization_id = bp.organization_id
                             WHERE bp.booking_id = b.id AND bp.role = 'primary') AS address,
                           (SELECT bd.agreement_date FROM booking_details bd
                             WHERE bd.booking_id = b.id) AS agreement_date
                      FROM bookings b
                     WHERE b.id = :b AND b.project_id = :p AND b.organization_id = :o
                    """
                ),
                {"b": booking_id, "p": project_id, "o": org},
            )
        ).first()

    async def search_bookings(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        *,
        q: str | None,
        include_cancelled: bool,
        limit: int,
    ) -> list[Row[Any]]:
        """Bookings for a picker, found by the buyer's name, phone or email, the flat or the number."""
        params: dict[str, Any] = {"org": org, "project": project_id, "limit": limit}
        where = "" if include_cancelled else " AND b.status <> 'cancelled'"
        if q:
            where += (
                " AND (b.buyer_name ILIKE :q OR b.buyer_phone_e164 ILIKE :q OR b.buyer_email::text ILIKE :q"
                " OR u.number ILIKE :q OR b.booking_number::text = :exact)"
            )
            params["q"] = f"%{q}%"
            params["exact"] = q
        sql = f"""
            SELECT b.id, b.booking_number, b.buyer_name, u.number AS unit_number, b.status,
                   b.agreement_value
              FROM bookings b
              JOIN units u ON u.id = b.unit_id AND u.organization_id = b.organization_id
             WHERE b.organization_id = :org AND b.project_id = :project {where}
             ORDER BY b.booking_number DESC
             LIMIT :limit
        """
        return list((await self.session.execute(text(sql), params)).all())

    # --- numbering --------------------------------------------------------------------------------

    async def next_number(
        self, org: uuid.UUID, project_id: uuid.UUID, kind: str, series: str
    ) -> int:
        """One atomic upsert, so two simultaneous invoices never get the same number."""
        return int(
            (
                await self.session.execute(
                    text(
                        "INSERT INTO finance_counters (project_id, organization_id, kind, series, "
                        "last_number) VALUES (:p, :o, :k, :s, 1) "
                        "ON CONFLICT (project_id, kind, series) "
                        "DO UPDATE SET last_number = finance_counters.last_number + 1 "
                        "RETURNING last_number"
                    ),
                    {"p": project_id, "o": org, "k": kind, "s": series},
                )
            ).scalar_one()
        )

    # --- plans and milestones --------------------------------------------------------------------

    async def add(self, entity: Any) -> Any:
        self.session.add(entity)
        await self.session.flush()
        return entity

    async def plans(self, org: uuid.UUID, project_id: uuid.UUID) -> list[PaymentPlan]:
        return list(
            await self.session.scalars(
                select(PaymentPlan)
                .where(PaymentPlan.organization_id == org, PaymentPlan.project_id == project_id)
                .order_by(PaymentPlan.name)
            )
        )

    async def plan(
        self, org: uuid.UUID, project_id: uuid.UUID, plan_id: uuid.UUID
    ) -> PaymentPlan | None:
        return (
            await self.session.scalars(
                select(PaymentPlan).where(
                    PaymentPlan.id == plan_id,
                    PaymentPlan.organization_id == org,
                    PaymentPlan.project_id == project_id,
                )
            )
        ).first()

    async def tower_plan(
        self, org: uuid.UUID, project_id: uuid.UUID, tower_id: uuid.UUID | None
    ) -> PaymentPlan | None:
        """The plan a tower follows (at most one is in use)."""
        if tower_id is None:
            return None
        return (
            await self.session.scalars(
                select(PaymentPlan).where(
                    PaymentPlan.organization_id == org,
                    PaymentPlan.project_id == project_id,
                    PaymentPlan.tower_id == tower_id,
                    PaymentPlan.is_active.is_(True),
                )
            )
        ).first()

    async def tower_in_project(
        self, org: uuid.UUID, project_id: uuid.UUID, tower_id: uuid.UUID
    ) -> bool:
        found = await self.session.scalar(
            text("SELECT 1 FROM towers WHERE id = :t AND project_id = :p AND organization_id = :o"),
            {"t": tower_id, "p": project_id, "o": org},
        )
        return found is not None

    async def waiting_on_stage(
        self, org: uuid.UUID, plan_id: uuid.UUID, name: str
    ) -> list[BookingMilestone]:
        """The bookings' milestones still waiting for this stage of the plan (live bookings only)."""
        return list(
            await self.session.scalars(
                select(BookingMilestone)
                .where(
                    BookingMilestone.organization_id == org,
                    BookingMilestone.plan_id == plan_id,
                    BookingMilestone.name == name,
                    BookingMilestone.trigger == "on_stage",
                    BookingMilestone.completed_at.is_(None),
                    text(
                        "EXISTS (SELECT 1 FROM bookings b WHERE b.id = booking_milestones.booking_id"
                        " AND b.status <> 'cancelled')"
                    ),
                )
                .order_by(BookingMilestone.booking_id)
            )
        )

    async def default_plan(self, org: uuid.UUID, project_id: uuid.UUID) -> PaymentPlan | None:
        return (
            await self.session.scalars(
                select(PaymentPlan).where(
                    PaymentPlan.organization_id == org,
                    PaymentPlan.project_id == project_id,
                    PaymentPlan.is_default.is_(True),
                    PaymentPlan.is_active.is_(True),
                )
            )
        ).first()

    async def clear_default(self, org: uuid.UUID, project_id: uuid.UUID) -> None:
        await self.session.execute(
            update(PaymentPlan)
            .where(PaymentPlan.organization_id == org, PaymentPlan.project_id == project_id)
            .values(is_default=False)
        )

    async def plan_milestones(
        self, org: uuid.UUID, plan_ids: list[uuid.UUID]
    ) -> list[PaymentPlanMilestone]:
        if not plan_ids:
            return []
        return list(
            await self.session.scalars(
                select(PaymentPlanMilestone)
                .where(
                    PaymentPlanMilestone.organization_id == org,
                    PaymentPlanMilestone.plan_id.in_(plan_ids),
                )
                .order_by(PaymentPlanMilestone.plan_id, PaymentPlanMilestone.seq)
                .execution_options(
                    populate_existing=True
                )  # percentages as the database stored them
            )
        )

    async def delete_plan_milestones(self, plan_id: uuid.UUID) -> None:
        await self.session.execute(
            delete(PaymentPlanMilestone).where(PaymentPlanMilestone.plan_id == plan_id)
        )

    async def booking_milestones(
        self, org: uuid.UUID, booking_id: uuid.UUID
    ) -> list[BookingMilestone]:
        return list(
            await self.session.scalars(
                select(BookingMilestone)
                .where(
                    BookingMilestone.organization_id == org,
                    BookingMilestone.booking_id == booking_id,
                )
                .order_by(BookingMilestone.seq)
            )
        )

    async def milestones_by_ids(
        self, org: uuid.UUID, project_id: uuid.UUID, ids: list[uuid.UUID]
    ) -> list[BookingMilestone]:
        return list(
            await self.session.scalars(
                select(BookingMilestone).where(
                    BookingMilestone.organization_id == org,
                    BookingMilestone.project_id == project_id,
                    BookingMilestone.id.in_(ids),
                )
            )
        )

    async def delete_booking_milestones(self, booking_id: uuid.UUID) -> None:
        await self.session.execute(
            delete(BookingMilestone).where(BookingMilestone.booking_id == booking_id)
        )

    async def complete_milestone(self, milestone_id: uuid.UUID, by: uuid.UUID | None) -> bool:
        """A conditional update: completing twice is one winner, so one invoice."""
        done = await self.session.scalars(
            update(BookingMilestone)
            .where(BookingMilestone.id == milestone_id, BookingMilestone.completed_at.is_(None))
            .values(completed_at=func.now(), completed_by=by)
            .returning(BookingMilestone.id)
        )
        return done.first() is not None

    async def due_milestones(
        self, *, project_id: uuid.UUID | None, booking_id: uuid.UUID | None, limit: int
    ) -> list[Row[Any]]:
        """Milestones that have reached their point and are not completed yet: the booking is
        booked,
        the agreement is dated, the flat is registered, or the fixed date has come (in the project's
        calendar). Not scoped to an organization when both filters are None: only the job uses that,
        with a role that sees every one."""
        where = ""
        params: dict[str, Any] = {"limit": limit}
        if project_id is not None:
            where += " AND m.project_id = :project"
            params["project"] = project_id
        if booking_id is not None:
            where += " AND m.booking_id = :booking"
            params["booking"] = booking_id
        sql = f"""
            SELECT m.id, m.organization_id, m.project_id, m.booking_id, m.trigger
              FROM booking_milestones m
              JOIN bookings b ON b.id = m.booking_id AND b.organization_id = m.organization_id
              JOIN projects pr ON pr.id = m.project_id AND pr.organization_id = m.organization_id
              LEFT JOIN booking_details bd ON bd.booking_id = b.id
             WHERE m.completed_at IS NULL AND b.status <> 'cancelled'
               AND ((m.trigger = 'on_booking')
                 OR (m.trigger = 'on_agreement' AND bd.agreement_date IS NOT NULL)
                 OR (m.trigger = 'on_registration' AND b.registered_on IS NOT NULL)
                 OR (m.trigger = 'on_date' AND m.due_date IS NOT NULL
                     AND m.due_date <= (now() AT TIME ZONE pr.timezone)::date))
               {where}
             ORDER BY m.booking_id, m.seq
             LIMIT :limit
        """
        return list((await self.session.execute(text(sql), params)).all())

    async def live_invoice_for_milestone(self, milestone_id: uuid.UUID) -> Invoice | None:
        return (
            await self.session.scalars(
                select(Invoice).where(
                    Invoice.milestone_id == milestone_id, Invoice.voided_at.is_(None)
                )
            )
        ).first()

    async def invoice_count(self, booking_id: uuid.UUID) -> int:
        """Every invoice of the booking, void ones too: they are records that point at its milestones."""
        return int(
            await self.session.scalar(
                select(func.count()).select_from(Invoice).where(Invoice.booking_id == booking_id)
            )
            or 0
        )

    async def live_invoice_count(self, booking_id: uuid.UUID) -> int:
        return int(
            await self.session.scalar(
                select(func.count())
                .select_from(Invoice)
                .where(Invoice.booking_id == booking_id, Invoice.voided_at.is_(None))
            )
            or 0
        )

    # --- invoices ---------------------------------------------------------------------------------

    async def invoice_by_key(self, org: uuid.UUID, key: str) -> Invoice | None:
        return (
            await self.session.scalars(
                select(Invoice).where(
                    Invoice.organization_id == org, Invoice.idempotency_key == key
                )
            )
        ).first()

    async def invoice(
        self, org: uuid.UUID, project_id: uuid.UUID, invoice_id: uuid.UUID, *, lock: bool = False
    ) -> Invoice | None:
        statement = select(Invoice).where(
            Invoice.id == invoice_id,
            Invoice.organization_id == org,
            Invoice.project_id == project_id,
        )
        if lock:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        return (await self.session.scalars(statement)).first()

    async def was_paid(self, org: uuid.UUID, invoice_id: uuid.UUID) -> bool:
        """Whether any payment was ever recorded against the invoice, even one taken back."""
        found = await self.session.scalar(
            select(PaymentAllocation.id)
            .where(
                PaymentAllocation.organization_id == org,
                PaymentAllocation.invoice_id == invoice_id,
            )
            .limit(1)
        )
        return found is not None

    async def delete_invoice(self, org: uuid.UUID, invoice_id: uuid.UUID) -> None:
        await self.session.execute(
            delete(Invoice).where(Invoice.id == invoice_id, Invoice.organization_id == org)
        )

    async def invoices_by_ids(
        self, org: uuid.UUID, project_id: uuid.UUID, ids: list[uuid.UUID]
    ) -> list[Invoice]:
        return list(
            await self.session.scalars(
                select(Invoice).where(
                    Invoice.organization_id == org,
                    Invoice.project_id == project_id,
                    Invoice.id.in_(ids),
                )
            )
        )

    async def void_invoice(self, invoice_id: uuid.UUID, by: uuid.UUID, reason: str) -> bool:
        """Only while nothing is received (the database refuses otherwise) and only once."""
        done = await self.session.scalars(
            update(Invoice)
            .where(
                Invoice.id == invoice_id,
                Invoice.voided_at.is_(None),
                Invoice.received_amount == 0,
            )
            .values(voided_at=func.now(), voided_by=by, void_reason=reason)
            .returning(Invoice.id)
        )
        return done.first() is not None

    async def list_invoices(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        f: InvoiceFilters,
        today: date,
        *,
        after: tuple[date, uuid.UUID] | None,
        limit: int,
    ) -> list[Row[Any]]:
        where, params = invoice_where(f, today)
        if after is not None:
            where += " AND (i.issued_on, i.id) < (:a_day, :a_id)"
            params |= {"a_day": after[0], "a_id": after[1]}
        sql = f"""
            SELECT i.id, i.invoice_number, i.booking_id, b.booking_number, i.billed_to_name,
                   u.number AS unit_number,
                   i.milestone_name, i.issued_on, i.due_date, i.total_amount, i.received_amount,
                   i.total_amount - i.received_amount AS balance,
                   round(i.received_amount * 100 / i.total_amount, 2) AS percent_paid,
                   {INVOICE_STATUS} AS status
              FROM invoices i
              JOIN bookings b ON b.id = i.booking_id AND b.organization_id = i.organization_id
              LEFT JOIN units u ON u.id = b.unit_id AND u.organization_id = b.organization_id
             WHERE i.organization_id = :org AND i.project_id = :project {where}
             ORDER BY i.issued_on DESC, i.id DESC
             LIMIT :limit
        """
        params |= {"org": org, "project": project_id, "limit": limit}
        return list((await self.session.execute(text(sql), params)).all())

    async def invoice_stats(
        self, org: uuid.UUID, project_id: uuid.UUID, f: InvoiceFilters, today: date
    ) -> Row[Any]:
        """The four tiles from one grouped query, with the same filters as the list."""
        where, params = invoice_where(f, today)
        received_sql = (
            "GREATEST(coalesce(sum(i.received_amount), 0), "
            "(SELECT coalesce(sum(p.amount), 0) FROM payments p "
            " WHERE p.organization_id = :org AND p.project_id = :project AND p.status = 'recorded'))"
            if (f.status is None and not f.q)
            else "coalesce(sum(i.received_amount), 0)"
        )
        # A cancelled booking owes nothing to chase: its invoices stay in history but leave the
        # money still to come.
        not_cancelled = (
            "NOT EXISTS (SELECT 1 FROM bookings bk WHERE bk.id = i.booking_id"
            " AND bk.organization_id = i.organization_id AND bk.status = 'cancelled')"
        )
        sql = f"""
            SELECT coalesce(sum(i.total_amount) FILTER (WHERE i.voided_at IS NULL), 0) AS invoiced,
                   {received_sql} AS received,
                   coalesce(sum(i.total_amount - i.received_amount)
                            FILTER (WHERE i.voided_at IS NULL AND {not_cancelled}), 0) AS pending,
                   coalesce(sum(i.total_amount - i.received_amount)
                            FILTER (WHERE i.voided_at IS NULL AND i.due_date < :today
                                    AND i.received_amount < i.total_amount
                                    AND {not_cancelled}), 0) AS overdue,
                   count(*) FILTER (WHERE i.voided_at IS NULL) AS invoice_count,
                   count(*) FILTER (WHERE i.voided_at IS NULL AND i.due_date < :today
                                    AND i.received_amount < i.total_amount
                                    AND {not_cancelled}) AS overdue_count,
                   (SELECT coalesce(sum(p.amount - p.allocated_amount), 0) FROM payments p
                     WHERE p.organization_id = :org AND p.project_id = :project
                       AND p.status = 'recorded') AS unapplied
              FROM invoices i
             WHERE i.organization_id = :org AND i.project_id = :project {where}
        """
        params |= {"org": org, "project": project_id}
        return (await self.session.execute(text(sql), params)).one()

    async def invoice_row(
        self, org: uuid.UUID, project_id: uuid.UUID, invoice_id: uuid.UUID, today: date
    ) -> Row[Any] | None:
        sql = f"""
            SELECT i.id, i.invoice_number, i.booking_id, b.booking_number, i.billed_to_name,
                   u.number AS unit_number, i.milestone_id,
                   i.milestone_name, i.issued_on, i.due_date, i.total_amount, i.received_amount,
                   i.total_amount - i.received_amount AS balance,
                   round(i.received_amount * 100 / i.total_amount, 2) AS percent_paid,
                   {INVOICE_STATUS} AS status,
                   i.billed_to_address, i.agreement_value, i.share_percent, i.taxable_amount,
                   i.tax_percent, i.tax_amount, i.void_reason
              FROM invoices i
              JOIN bookings b ON b.id = i.booking_id AND b.organization_id = i.organization_id
              LEFT JOIN units u ON u.id = b.unit_id AND u.organization_id = b.organization_id
             WHERE i.id = :id AND i.organization_id = :org AND i.project_id = :project
        """
        return (
            await self.session.execute(
                text(sql), {"id": invoice_id, "org": org, "project": project_id, "today": today}
            )
        ).first()

    async def invoice_timeline(self, org: uuid.UUID, invoice_id: uuid.UUID) -> list[Row[Any]]:
        sql = f"""
            SELECT a.id AS allocation_id, p.id AS payment_id, p.receipt_number, a.amount, p.mode,
                   p.reference, p.received_on, {RECON_STATE} AS recon_state
              FROM payment_allocations a
              JOIN payments p ON p.id = a.payment_id AND p.organization_id = a.organization_id
             WHERE a.invoice_id = :inv AND a.organization_id = :org AND a.voided_at IS NULL
             ORDER BY p.received_on, a.created_at
        """
        return list((await self.session.execute(text(sql), {"inv": invoice_id, "org": org})).all())

    async def reminders(self, org: uuid.UUID, invoice_id: uuid.UUID) -> list[InvoiceReminder]:
        return list(
            await self.session.scalars(
                select(InvoiceReminder)
                .where(
                    InvoiceReminder.organization_id == org,
                    InvoiceReminder.invoice_id == invoice_id,
                )
                .order_by(InvoiceReminder.sent_at.desc())
            )
        )

    async def booking_invoices(
        self, org: uuid.UUID, booking_id: uuid.UUID, today: date
    ) -> list[Row[Any]]:
        sql = f"""
            SELECT i.id, i.invoice_number, i.booking_id, b.booking_number, i.billed_to_name,
                   u.number AS unit_number,
                   i.milestone_name, i.issued_on, i.due_date, i.total_amount, i.received_amount,
                   i.total_amount - i.received_amount AS balance,
                   round(i.received_amount * 100 / i.total_amount, 2) AS percent_paid,
                   {INVOICE_STATUS} AS status, i.milestone_id
              FROM invoices i
              JOIN bookings b ON b.id = i.booking_id AND b.organization_id = i.organization_id
              LEFT JOIN units u ON u.id = b.unit_id AND u.organization_id = b.organization_id
             WHERE i.booking_id = :b AND i.organization_id = :org
             ORDER BY i.issued_on, i.id
        """
        return list(
            (
                await self.session.execute(text(sql), {"b": booking_id, "org": org, "today": today})
            ).all()
        )

    async def open_invoices(self, org: uuid.UUID, booking_id: uuid.UUID) -> list[Invoice]:
        """Live invoices with a balance, oldest due first: where an unallocated payment goes."""
        return list(
            await self.session.scalars(
                select(Invoice)
                .where(
                    Invoice.organization_id == org,
                    Invoice.booking_id == booking_id,
                    Invoice.voided_at.is_(None),
                    Invoice.received_amount < Invoice.total_amount,
                )
                .order_by(Invoice.due_date, Invoice.issued_on, Invoice.seq)
            )
        )

    # --- payments ---------------------------------------------------------------------------------

    async def payment_by_key(self, org: uuid.UUID, key: str) -> Payment | None:
        return (
            await self.session.scalars(
                select(Payment).where(
                    Payment.organization_id == org, Payment.idempotency_key == key
                )
            )
        ).first()

    async def payment(
        self, org: uuid.UUID, project_id: uuid.UUID, payment_id: uuid.UUID
    ) -> Payment | None:
        return (
            await self.session.scalars(
                select(Payment).where(
                    Payment.id == payment_id,
                    Payment.organization_id == org,
                    Payment.project_id == project_id,
                )
            )
        ).first()

    async def advances(self, org: uuid.UUID, booking_id: uuid.UUID) -> list[Payment]:
        """The booking's recorded payments with money not applied to an invoice yet, oldest first.
        Locked until the transaction ends, so two invoices never take the same money."""
        return list(
            await self.session.scalars(
                select(Payment)
                .where(
                    Payment.organization_id == org,
                    Payment.booking_id == booking_id,
                    Payment.status == "recorded",
                    Payment.allocated_amount < Payment.amount,
                )
                .order_by(Payment.received_on, Payment.created_at, Payment.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )

    async def advance_left(self, org: uuid.UUID, booking_id: uuid.UUID) -> Decimal:
        """What the buyer has paid that no invoice has used yet."""
        total = await self.session.scalar(
            select(func.coalesce(func.sum(Payment.amount - Payment.allocated_amount), 0)).where(
                Payment.organization_id == org,
                Payment.booking_id == booking_id,
                Payment.status == "recorded",
            )
        )
        return Decimal(total or 0)

    async def cash_received_on(self, org: uuid.UUID, booking_id: uuid.UUID, day: date) -> Decimal:
        """Cash recorded for one booking on one day: the figure the cash limit is checked
        against."""
        total = await self.session.scalar(
            select(func.coalesce(func.sum(Payment.amount), 0)).where(
                Payment.organization_id == org,
                Payment.booking_id == booking_id,
                Payment.mode == "cash",
                Payment.status == "recorded",
                Payment.received_on == day,
            )
        )
        return Decimal(total or 0)

    async def list_payments(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        f: PaymentFilters,
        *,
        after: tuple[date, uuid.UUID] | None,
        limit: int,
    ) -> list[Row[Any]]:
        where, params = payment_where(f)
        if after is not None:
            where += " AND (p.received_on, p.id) < (:a_day, :a_id)"
            params |= {"a_day": after[0], "a_id": after[1]}
        sql = f"""
            SELECT p.id, p.receipt_number, p.booking_id, b.booking_number, p.payer_name, p.amount,
                   p.allocated_amount, p.amount - p.allocated_amount AS unallocated, p.mode,
                   p.reference, p.instrument_date, p.received_on, p.drawee_bank, p.bank_account_id, p.status,
                   p.status_reason, p.note, {RECON_STATE} AS recon_state
              FROM payments p
              JOIN bookings b ON b.id = p.booking_id AND b.organization_id = p.organization_id
             WHERE p.organization_id = :org AND p.project_id = :project {where}
             ORDER BY p.received_on DESC, p.id DESC
             LIMIT :limit
        """
        params |= {"org": org, "project": project_id, "limit": limit}
        return list((await self.session.execute(text(sql), params)).all())

    async def payment_row(
        self, org: uuid.UUID, project_id: uuid.UUID, payment_id: uuid.UUID
    ) -> Row[Any] | None:
        sql = f"""
            SELECT p.id, p.receipt_number, p.booking_id, b.booking_number, p.payer_name, p.amount,
                   p.allocated_amount, p.amount - p.allocated_amount AS unallocated, p.mode,
                   p.reference, p.instrument_date, p.received_on, p.drawee_bank, p.bank_account_id, p.status,
                   p.status_reason, p.note, {RECON_STATE} AS recon_state
              FROM payments p
              JOIN bookings b ON b.id = p.booking_id AND b.organization_id = p.organization_id
             WHERE p.id = :id AND p.organization_id = :org AND p.project_id = :project
        """
        return (
            await self.session.execute(
                text(sql), {"id": payment_id, "org": org, "project": project_id}
            )
        ).first()

    async def receipt_context(
        self, org: uuid.UUID, project_id: uuid.UUID, payment_id: uuid.UUID
    ) -> Row[Any] | None:
        """What the receipt prints for one payment, with its booking, flat, project and the primary
        buyer's address."""
        return (
            await self.session.execute(
                text(
                    """
                    SELECT p.receipt_number, p.received_on, p.payer_name, p.amount, p.mode,
                           p.reference, p.instrument_date, p.drawee_bank, p.status,
                           p.amount - p.allocated_amount AS unallocated,
                           b.booking_number, b.buyer_name, u.number AS unit_number,
                           pr.name AS project_name,
                           (SELECT concat_ws(', ', c.address_line, c.city, c.state, c.postal_code)
                              FROM booking_parties bp
                              JOIN customers c ON c.id = bp.customer_id
                                              AND c.organization_id = bp.organization_id
                             WHERE bp.booking_id = b.id AND bp.role = 'primary') AS address
                      FROM payments p
                      JOIN bookings b ON b.id = p.booking_id AND b.organization_id = p.organization_id
                      JOIN units u ON u.id = b.unit_id AND u.organization_id = b.organization_id
                      JOIN projects pr ON pr.id = p.project_id
                                      AND pr.organization_id = p.organization_id
                     WHERE p.id = :id AND p.project_id = :project AND p.organization_id = :org
                    """
                ),
                {"id": payment_id, "project": project_id, "org": org},
            )
        ).first()

    async def receipt_lines(self, org: uuid.UUID, payment_id: uuid.UUID) -> list[Row[Any]]:
        """The invoices a payment pays, in the order they were raised."""
        sql = """
            SELECT i.invoice_number, i.milestone_name, sum(a.amount) AS amount
              FROM payment_allocations a
              JOIN invoices i ON i.id = a.invoice_id AND i.organization_id = a.organization_id
             WHERE a.payment_id = :id AND a.organization_id = :org AND a.voided_at IS NULL
             GROUP BY i.id, i.invoice_number, i.milestone_name, i.issued_on, i.seq
             ORDER BY i.issued_on, i.seq
        """
        return list((await self.session.execute(text(sql), {"id": payment_id, "org": org})).all())

    async def booking_paid_invoices(self, org: uuid.UUID, booking_id: uuid.UUID) -> list[Row[Any]]:
        """Which invoices each of the booking's payments paid, in the order they were raised."""
        sql = """
            SELECT a.payment_id, i.id AS invoice_id, i.invoice_number, i.milestone_name,
                   sum(a.amount) AS amount
              FROM payment_allocations a
              JOIN invoices i ON i.id = a.invoice_id AND i.organization_id = a.organization_id
             WHERE a.booking_id = :b AND a.organization_id = :org AND a.voided_at IS NULL
             GROUP BY a.payment_id, i.id, i.invoice_number, i.milestone_name, i.issued_on, i.seq
             ORDER BY i.issued_on, i.seq
        """
        return list((await self.session.execute(text(sql), {"b": booking_id, "org": org})).all())

    async def booking_payments(self, org: uuid.UUID, booking_id: uuid.UUID) -> list[Row[Any]]:
        sql = f"""
            SELECT p.id, p.receipt_number, p.booking_id, b.booking_number, p.payer_name, p.amount,
                   p.allocated_amount, p.amount - p.allocated_amount AS unallocated, p.mode,
                   p.reference, p.instrument_date, p.received_on, p.drawee_bank, p.bank_account_id, p.status,
                   p.status_reason, p.note, {RECON_STATE} AS recon_state
              FROM payments p
              JOIN bookings b ON b.id = p.booking_id AND b.organization_id = p.organization_id
             WHERE p.booking_id = :b AND p.organization_id = :org
             ORDER BY p.received_on, p.id
        """
        return list((await self.session.execute(text(sql), {"b": booking_id, "org": org})).all())

    async def live_allocations(
        self, org: uuid.UUID, payment_id: uuid.UUID, invoice_id: uuid.UUID | None = None
    ) -> list[PaymentAllocation]:
        statement = select(PaymentAllocation).where(
            PaymentAllocation.organization_id == org,
            PaymentAllocation.payment_id == payment_id,
            PaymentAllocation.voided_at.is_(None),
        )
        if invoice_id is not None:
            statement = statement.where(PaymentAllocation.invoice_id == invoice_id)
        return list(await self.session.scalars(statement))

    async def void_allocations(
        self, payment_id: uuid.UUID, reason: str, invoice_id: uuid.UUID | None = None
    ) -> int:
        statement = (
            update(PaymentAllocation)
            .where(
                PaymentAllocation.payment_id == payment_id, PaymentAllocation.voided_at.is_(None)
            )
            .values(voided_at=func.now(), void_reason=reason)
            .returning(PaymentAllocation.id)
        )
        if invoice_id is not None:
            statement = statement.where(PaymentAllocation.invoice_id == invoice_id)
        return len(list(await self.session.scalars(statement)))

    async def set_payment_status(
        self, payment_id: uuid.UUID, status: str, reason: str, by: uuid.UUID
    ) -> bool:
        done = await self.session.scalars(
            update(Payment)
            .where(Payment.id == payment_id, Payment.status == "recorded")
            .values(
                status=status,
                status_reason=reason,
                status_changed_by=by,
                status_changed_at=func.now(),
                updated_at=func.now(),
            )
            .returning(Payment.id)
        )
        return done.first() is not None

    async def recorded_total(self, org: uuid.UUID, booking_id: uuid.UUID) -> Decimal:
        total = await self.session.scalar(
            select(func.coalesce(func.sum(Payment.amount), 0)).where(
                Payment.organization_id == org,
                Payment.booking_id == booking_id,
                Payment.status == "recorded",
            )
        )
        return Decimal(total or 0)

    # --- settlements ------------------------------------------------------------------------------

    async def settlement(
        self, org: uuid.UUID, booking_id: uuid.UUID
    ) -> CancellationSettlement | None:
        return (
            await self.session.scalars(
                select(CancellationSettlement).where(
                    CancellationSettlement.organization_id == org,
                    CancellationSettlement.booking_id == booking_id,
                )
            )
        ).first()

    async def settlement_by_id(
        self, org: uuid.UUID, project_id: uuid.UUID, settlement_id: uuid.UUID
    ) -> CancellationSettlement | None:
        return (
            await self.session.scalars(
                select(CancellationSettlement).where(
                    CancellationSettlement.id == settlement_id,
                    CancellationSettlement.organization_id == org,
                    CancellationSettlement.project_id == project_id,
                )
            )
        ).first()

    async def refunded_total(self, org: uuid.UUID, settlement_id: uuid.UUID) -> Decimal:
        total = await self.session.scalar(
            select(func.coalesce(func.sum(Expense.amount), 0)).where(
                Expense.organization_id == org,
                Expense.settlement_id == settlement_id,
                Expense.voided_at.is_(None),
            )
        )
        return Decimal(total or 0)

    # --- expense heads, expenses, investments -----------------------------------------------------

    async def heads(self, org: uuid.UUID) -> list[ExpenseHead]:
        return list(
            await self.session.scalars(
                select(ExpenseHead)
                .where(ExpenseHead.organization_id == org)
                .order_by(ExpenseHead.sort_order, ExpenseHead.name)
            )
        )

    async def head(self, org: uuid.UUID, head_id: uuid.UUID) -> ExpenseHead | None:
        return (
            await self.session.scalars(
                select(ExpenseHead).where(
                    ExpenseHead.id == head_id, ExpenseHead.organization_id == org
                )
            )
        ).first()

    async def system_head(self, org: uuid.UUID, kind: str) -> ExpenseHead | None:
        return (
            await self.session.scalars(
                select(ExpenseHead).where(
                    ExpenseHead.organization_id == org,
                    ExpenseHead.is_system.is_(True),
                    ExpenseHead.kind == kind,
                )
            )
        ).first()

    async def same_expense(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        *,
        payee: str,
        reference: str,
        amount: Decimal,
    ) -> Expense | None:
        """A live expense with this payee (any letter case), reference and amount, if there is one."""
        return (
            await self.session.scalars(
                select(Expense)
                .where(
                    Expense.organization_id == org,
                    Expense.project_id == project_id,
                    Expense.voided_at.is_(None),
                    func.lower(func.trim(Expense.payee)) == payee.strip().lower(),
                    func.trim(Expense.reference) == reference.strip(),
                    Expense.amount == amount,
                )
                .limit(1)
            )
        ).first()

    async def expense_by_key(self, org: uuid.UUID, key: str) -> Expense | None:
        return (
            await self.session.scalars(
                select(Expense).where(
                    Expense.organization_id == org, Expense.idempotency_key == key
                )
            )
        ).first()

    async def expenses_by_ids(
        self, org: uuid.UUID, project_id: uuid.UUID, ids: list[uuid.UUID]
    ) -> list[Expense]:
        return list(
            await self.session.scalars(
                select(Expense).where(
                    Expense.organization_id == org,
                    Expense.project_id == project_id,
                    Expense.id.in_(ids),
                )
            )
        )

    async def void_expense(self, expense_id: uuid.UUID, by: uuid.UUID, reason: str) -> bool:
        done = await self.session.scalars(
            update(Expense)
            .where(Expense.id == expense_id, Expense.voided_at.is_(None))
            .values(voided_at=func.now(), voided_by=by, void_reason=reason)
            .returning(Expense.id)
        )
        return done.first() is not None

    async def list_expenses(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        f: ExpenseFilters,
        *,
        after: tuple[date, uuid.UUID] | None,
        limit: int,
    ) -> list[Row[Any]]:
        where, params = self._expense_where(f)
        if after is not None:
            where += " AND (e.expense_date, e.id) < (:a_day, :a_id)"
            params |= {"a_day": after[0], "a_id": after[1]}
        sql = f"""
            SELECT e.id, e.head_id, h.name AS head_name, e.amount, e.expense_date, e.payee, e.origin,
                   e.reference, e.note, e.bank_account_id, e.voided_at, e.void_reason,
                   u.name AS created_by_name
              FROM expenses e
              JOIN expense_heads h ON h.id = e.head_id AND h.organization_id = e.organization_id
              LEFT JOIN users u ON u.id = e.created_by
             WHERE e.organization_id = :org AND e.project_id = :project {where}
             ORDER BY e.expense_date DESC, e.id DESC
             LIMIT :limit
        """
        params |= {"org": org, "project": project_id, "limit": limit}
        return list((await self.session.execute(text(sql), params)).all())

    async def expense_total(
        self, org: uuid.UUID, project_id: uuid.UUID, f: ExpenseFilters
    ) -> Decimal:
        where, params = self._expense_where(f)
        sql = (
            "SELECT coalesce(sum(e.amount) FILTER (WHERE e.voided_at IS NULL), 0) FROM expenses e "
            f"WHERE e.organization_id = :org AND e.project_id = :project {where}"
        )
        params |= {"org": org, "project": project_id}
        return Decimal((await self.session.execute(text(sql), params)).scalar_one())

    @staticmethod
    def _expense_where(f: ExpenseFilters) -> tuple[str, dict[str, Any]]:
        parts: list[str] = []
        params: dict[str, Any] = {}
        if f.head_id is not None:
            parts.append("e.head_id = :head_id")
            params["head_id"] = f.head_id
        if f.date_from is not None:
            parts.append("e.expense_date >= :date_from")
            params["date_from"] = f.date_from
        if f.date_to is not None:
            parts.append("e.expense_date < :date_to")
            params["date_to"] = f.date_to
        if f.voided is True:
            parts.append("e.voided_at IS NOT NULL")
        elif f.voided is False:
            parts.append("e.voided_at IS NULL")
        return (" AND " + " AND ".join(parts)) if parts else "", params

    async def investment_by_key(self, org: uuid.UUID, key: str) -> Investment | None:
        return (
            await self.session.scalars(
                select(Investment).where(
                    Investment.organization_id == org, Investment.idempotency_key == key
                )
            )
        ).first()

    async def investments_by_ids(
        self, org: uuid.UUID, project_id: uuid.UUID, ids: list[uuid.UUID]
    ) -> list[Investment]:
        return list(
            await self.session.scalars(
                select(Investment).where(
                    Investment.organization_id == org,
                    Investment.project_id == project_id,
                    Investment.id.in_(ids),
                )
            )
        )

    async def void_investment(self, investment_id: uuid.UUID, by: uuid.UUID, reason: str) -> bool:
        done = await self.session.scalars(
            update(Investment)
            .where(Investment.id == investment_id, Investment.voided_at.is_(None))
            .values(voided_at=func.now(), voided_by=by, void_reason=reason)
            .returning(Investment.id)
        )
        return done.first() is not None

    async def list_investments(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        *,
        kind: str | None,
        date_from: date | None,
        date_to: date | None,
        voided: bool | None,
        after: tuple[date, uuid.UUID] | None,
        limit: int,
    ) -> tuple[list[Row[Any]], Decimal]:
        parts = ["v.organization_id = :org", "v.project_id = :project"]
        params: dict[str, Any] = {"org": org, "project": project_id}
        if kind is not None:
            parts.append("v.kind = :kind")
            params["kind"] = kind
        if date_from is not None:
            parts.append("v.invested_on >= :date_from")
            params["date_from"] = date_from
        if date_to is not None:
            parts.append("v.invested_on < :date_to")
            params["date_to"] = date_to
        if voided is True:
            parts.append("v.voided_at IS NOT NULL")
        elif voided is False:
            parts.append("v.voided_at IS NULL")
        where = " AND ".join(parts)
        total = Decimal(
            (
                await self.session.execute(
                    text(
                        "SELECT coalesce(sum(v.amount) FILTER (WHERE v.voided_at IS NULL), 0) "
                        f"FROM investments v WHERE {where}"
                    ),
                    params,
                )
            ).scalar_one()
        )
        page_where = where
        if after is not None:
            page_where += " AND (v.invested_on, v.id) < (:a_day, :a_id)"
            params |= {"a_day": after[0], "a_id": after[1]}
        rows = list(
            (
                await self.session.execute(
                    text(
                        "SELECT v.id, v.kind, v.source_name, v.amount, v.invested_on, "
                        "v.interest_rate, v.note, v.bank_account_id, v.voided_at, v.void_reason "
                        "FROM investments v "
                        f"WHERE {page_where} ORDER BY v.invested_on DESC, v.id DESC LIMIT :limit"
                    ),
                    params | {"limit": limit},
                )
            ).all()
        )
        return rows, total

    # --- bank accounts and completion -------------------------------------------------------------

    async def bank_accounts(self, org: uuid.UUID, project_id: uuid.UUID) -> list[BankAccount]:
        return list(
            await self.session.scalars(
                select(BankAccount)
                .where(BankAccount.organization_id == org, BankAccount.project_id == project_id)
                .order_by(BankAccount.name)
            )
        )

    async def bank_account(
        self, org: uuid.UUID, project_id: uuid.UUID, account_id: uuid.UUID
    ) -> BankAccount | None:
        return (
            await self.session.scalars(
                select(BankAccount).where(
                    BankAccount.id == account_id,
                    BankAccount.organization_id == org,
                    BankAccount.project_id == project_id,
                )
            )
        ).first()

    async def completions(self, org: uuid.UUID, project_id: uuid.UUID) -> list[CompletionSnapshot]:
        return list(
            await self.session.scalars(
                select(CompletionSnapshot)
                .where(
                    CompletionSnapshot.organization_id == org,
                    CompletionSnapshot.project_id == project_id,
                )
                .order_by(CompletionSnapshot.as_of.desc())
            )
        )
