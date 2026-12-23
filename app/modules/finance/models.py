"""Finance tables. Design reference: schema/finance.sql (migrations are the truth).

Every table carries ``organization_id`` and every parent link is a composite foreign key, so a row
can never point at another organization's parent even if code passes the wrong id. The rules that
must hold whatever the application does live in the database (see migration 0015): generated
invoice totals, the running figures kept exact from the allocations, records that are never edited,
matches that agree with their bank line, and a closed month that cannot be changed. Totals that are
shown (invoiced, received, cash in hand, profit) are never stored.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

TRIGGERS = (
    "on_booking",
    "on_agreement",
    "on_registration",
    "on_date",
    "on_stage",
    "booking",
    "date",
    "tower_construction",
    "unit_construction",
    "registration_handover",
)
PAYMENT_MODES = ("cash", "cheque", "bank_transfer", "upi", "card", "demand_draft", "home_loan")
HEAD_KINDS = ("operating", "commission", "refund", "financing")
_TRIGGER_SQL = ", ".join(f"'{t}'" for t in TRIGGERS)
_MODE_SQL = ", ".join(f"'{m}'" for m in PAYMENT_MODES)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True, nullable=False
    )


def _user() -> Mapped[uuid.UUID | None]:
    return mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))


def _money() -> Mapped[Decimal]:
    return mapped_column(Numeric(14, 2))


def _project_fk(table: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["project_id", "organization_id"],
        ["projects.id", "projects.organization_id"],
        ondelete="CASCADE",
        name=f"fk_{table}_project_id_projects",
    )


class FinanceCounter(Base):
    """Invoice and receipt numbers: a series per project and financial year, one atomic upsert."""

    __tablename__ = "finance_counters"
    __table_args__ = (
        CheckConstraint("kind IN ('invoice', 'receipt', 'demand')", name="kind"),
        CheckConstraint("last_number >= 0", name="last_number"),
        _project_fk("finance_counters"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    organization_id: Mapped[uuid.UUID] = _org()
    kind: Mapped[str] = mapped_column(String(10), primary_key=True)
    series: Mapped[str] = mapped_column(String(10), primary_key=True)
    last_number: Mapped[int] = mapped_column(BigInteger, server_default="0", default=0)


class PaymentPlan(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A template of milestones, as percentages of the agreement value."""

    __tablename__ = "payment_plans"
    __table_args__ = (
        UniqueConstraint("project_id", "name", name="uq_payment_plans_project_id_name"),
        UniqueConstraint("id", "organization_id", name="uq_payment_plans_id_organization_id"),
        _project_fk("payment_plans"),
        Index(
            "uq_payment_plans_one_default",
            "project_id",
            unique=True,
            postgresql_where=text("is_default"),
        ),
        # A tower follows at most one plan in use; a booking picks its tower's plan by itself.
        Index(
            "uq_payment_plans_one_per_tower",
            "tower_id",
            unique=True,
            postgresql_where=text("tower_id IS NOT NULL AND is_active"),
        ),
        ForeignKeyConstraint(
            ["tower_id", "organization_id"],
            ["towers.id", "towers.organization_id"],
            ondelete="CASCADE",
            name="fk_payment_plans_tower_id_towers",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(100))
    is_default: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    tower_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class PaymentPlanMilestone(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "payment_plan_milestones"
    __table_args__ = (
        CheckConstraint("seq > 0", name="seq"),
        CheckConstraint("percent > 0 AND percent <= 100", name="percent"),
        CheckConstraint(f"trigger IN ({_TRIGGER_SQL})", name="trigger"),
        CheckConstraint("due_in_days >= 0", name="due_in_days"),
        UniqueConstraint("plan_id", "seq", name="uq_payment_plan_milestones_plan_id_seq"),
        UniqueConstraint("plan_id", "name", name="uq_payment_plan_milestones_plan_id_name"),
        ForeignKeyConstraint(
            ["plan_id", "organization_id"],
            ["payment_plans.id", "payment_plans.organization_id"],
            ondelete="CASCADE",
            name="fk_payment_plan_milestones_plan_id_payment_plans",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    seq: Mapped[int] = mapped_column(SmallInteger)
    name: Mapped[str] = mapped_column(String(80))
    percent: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    trigger: Mapped[str] = mapped_column(String(30))
    due_in_days: Mapped[int] = mapped_column(SmallInteger, server_default="7", default=7)
    # A construction stage: when it is expected to end, and the day it was completed.
    expected_on: Mapped[date | None] = mapped_column(Date)
    completed_on: Mapped[date | None] = mapped_column(Date)


class BookingMilestone(UUIDPrimaryKeyMixin, Base):
    """A booking's own schedule: a copy of a plan with the amounts worked out. Completing a
    milestone raises its invoice."""

    __tablename__ = "booking_milestones"
    __table_args__ = (
        CheckConstraint("seq > 0", name="seq"),
        CheckConstraint("percent > 0 AND percent <= 100", name="percent"),
        CheckConstraint("amount > 0", name="amount"),
        CheckConstraint(f"trigger IN ({_TRIGGER_SQL})", name="trigger"),
        CheckConstraint("due_in_days >= 0", name="due_in_days"),
        UniqueConstraint("booking_id", "seq", name="uq_booking_milestones_booking_id_seq"),
        UniqueConstraint(
            "id", "booking_id", "organization_id", name="uq_booking_milestones_id_booking_id"
        ),
        ForeignKeyConstraint(
            ["booking_id", "project_id", "organization_id"],
            ["bookings.id", "bookings.project_id", "bookings.organization_id"],
            ondelete="RESTRICT",
            name="fk_booking_milestones_booking_id_bookings",
        ),
        Index(
            "ix_booking_milestones_due",
            "project_id",
            "due_date",
            postgresql_where=text("completed_at IS NULL"),
        ),
        ForeignKeyConstraint(
            ["plan_id", "organization_id"],
            ["payment_plans.id", "payment_plans.organization_id"],
            name="fk_booking_milestones_plan_id_payment_plans",
        ),
        Index(
            "ix_booking_milestones_plan",
            "plan_id",
            "name",
            postgresql_where=text("plan_id IS NOT NULL AND completed_at IS NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    booking_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    seq: Mapped[int] = mapped_column(SmallInteger)
    name: Mapped[str] = mapped_column(String(80))
    percent: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    amount: Mapped[Decimal] = _money()
    trigger: Mapped[str] = mapped_column(String(30))
    due_in_days: Mapped[int] = mapped_column(SmallInteger, server_default="7", default=7)
    due_date: Mapped[date | None] = mapped_column(Date)
    # The plan it was copied from (completing a plan's stage reaches it) and the expected date.
    plan_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    expected_on: Mapped[date | None] = mapped_column(Date)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_by: Mapped[uuid.UUID | None] = _user()


class Invoice(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A demand invoice. A wrong one is voided (only while nothing is received against it) and a new
    one is raised, or an Administrator corrects it. Its number, issue date, booking and milestone
    never change. Paid, pending and overdue are worked out when read."""

    __tablename__ = "invoices"
    __table_args__ = (
        CheckConstraint("seq > 0", name="seq"),
        CheckConstraint("agreement_value > 0", name="agreement_value"),
        CheckConstraint("share_percent > 0 AND share_percent <= 100", name="share_percent"),
        CheckConstraint("taxable_amount > 0", name="taxable_amount"),
        CheckConstraint("tax_percent >= 0 AND tax_percent <= 100", name="tax_percent"),
        CheckConstraint("due_date >= issued_on", name="due_after_issue"),
        CheckConstraint(
            "received_amount >= 0 AND received_amount <= total_amount", name="received_range"
        ),
        CheckConstraint("(voided_at IS NULL) = (void_reason IS NULL)", name="void_complete"),
        CheckConstraint("voided_at IS NULL OR received_amount = 0", name="void_only_unpaid"),
        UniqueConstraint(
            "project_id", "invoice_number", name="uq_invoices_project_id_invoice_number"
        ),
        UniqueConstraint("project_id", "series", "seq", name="uq_invoices_project_id_series"),
        UniqueConstraint("id", "organization_id", name="uq_invoices_id_organization_id"),
        UniqueConstraint("id", "booking_id", "organization_id", name="uq_invoices_id_booking_id"),
        ForeignKeyConstraint(
            ["booking_id", "project_id", "organization_id"],
            ["bookings.id", "bookings.project_id", "bookings.organization_id"],
            ondelete="RESTRICT",
            name="fk_invoices_booking_id_bookings",
        ),
        ForeignKeyConstraint(
            ["milestone_id", "booking_id", "organization_id"],
            [
                "booking_milestones.id",
                "booking_milestones.booking_id",
                "booking_milestones.organization_id",
            ],
            name="fk_invoices_milestone_id_booking_milestones",
        ),
        Index(
            "uq_invoices_one_live_per_milestone",
            "milestone_id",
            unique=True,
            postgresql_where=text("milestone_id IS NOT NULL AND voided_at IS NULL"),
        ),
        Index(
            "uq_invoices_idempotency",
            "organization_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index("ix_invoices_booking", "booking_id", "due_date"),
        Index("ix_invoices_keyset", "project_id", "issued_on", "id"),
        Index(
            "ix_invoices_open",
            "project_id",
            "due_date",
            postgresql_where=text("voided_at IS NULL AND received_amount < total_amount"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    booking_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    milestone_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    series: Mapped[str] = mapped_column(String(10))
    seq: Mapped[int] = mapped_column(BigInteger)
    invoice_number: Mapped[str] = mapped_column(String(40))
    billed_to_name: Mapped[str] = mapped_column(String(200))
    billed_to_address: Mapped[str | None] = mapped_column(String(500))
    agreement_value: Mapped[Decimal] = _money()
    milestone_name: Mapped[str | None] = mapped_column(String(80))
    share_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    taxable_amount: Mapped[Decimal] = _money()
    tax_percent: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), server_default="0", default=Decimal(0)
    )
    tax_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), Computed("round(taxable_amount * tax_percent / 100, 2)", persisted=True)
    )
    total_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2),
        Computed("taxable_amount + round(taxable_amount * tax_percent / 100, 2)", persisted=True),
    )
    received_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal(0)
    )
    issued_on: Mapped[date] = mapped_column(Date)
    due_date: Mapped[date] = mapped_column(Date)
    idempotency_key: Mapped[str | None] = mapped_column(String(100))
    request_hash: Mapped[str | None] = mapped_column(String(64))
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    voided_by: Mapped[uuid.UUID | None] = _user()
    void_reason: Mapped[str | None] = mapped_column(String(300))
    created_by: Mapped[uuid.UUID | None] = _user()


class InvoiceReminder(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "invoice_reminders"
    __table_args__ = (
        CheckConstraint("channel IN ('manual', 'sms', 'email', 'whatsapp')", name="channel"),
        ForeignKeyConstraint(
            ["invoice_id", "organization_id"],
            ["invoices.id", "invoices.organization_id"],
            ondelete="CASCADE",
            name="fk_invoice_reminders_invoice_id_invoices",
        ),
        Index("ix_invoice_reminders_invoice", "invoice_id", "sent_at"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    invoice_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    channel: Mapped[str] = mapped_column(String(10))
    sent_by: Mapped[uuid.UUID | None] = _user()
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )
    note: Mapped[str | None] = mapped_column(String(300))


class BankAccount(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """An account of the project (collections, RERA escrow). Only the last four digits are kept."""

    __tablename__ = "bank_accounts"
    __table_args__ = (
        CheckConstraint("account_last4 ~ '^[0-9]{4}$'", name="last4"),
        CheckConstraint("account_type IN ('current', 'escrow', 'savings')", name="type"),
        UniqueConstraint("project_id", "name", name="uq_bank_accounts_project_id_name"),
        UniqueConstraint("id", "organization_id", name="uq_bank_accounts_id_organization_id"),
        UniqueConstraint(
            "id", "project_id", "organization_id", name="uq_bank_accounts_id_project_id"
        ),
        _project_fk("bank_accounts"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(100))
    bank_name: Mapped[str] = mapped_column(String(100))
    account_last4: Mapped[str] = mapped_column(String(4))
    account_type: Mapped[str] = mapped_column(String(10))
    opening_balance: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal(0)
    )
    opening_date: Mapped[date] = mapped_column(Date)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)


class Payment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Money received from a buyer, as a receipt. Never edited: only its status, note, proof and the
    running ``allocated_amount`` (kept exact by the database) change."""

    __tablename__ = "payments"
    __table_args__ = (
        CheckConstraint("receipt_seq > 0", name="receipt_seq"),
        CheckConstraint("amount > 0", name="amount"),
        CheckConstraint(f"mode IN ({_MODE_SQL})", name="mode"),
        CheckConstraint("status IN ('recorded', 'bounced', 'void')", name="status"),
        CheckConstraint("mode = 'cash' OR reference IS NOT NULL", name="reference"),
        CheckConstraint(
            "mode NOT IN ('cheque', 'demand_draft') OR instrument_date IS NOT NULL",
            name="instrument_date",
        ),
        CheckConstraint(
            "allocated_amount >= 0 AND allocated_amount <= amount", name="allocated_range"
        ),
        CheckConstraint("status = 'recorded' OR status_reason IS NOT NULL", name="status_reason"),
        UniqueConstraint(
            "project_id", "receipt_number", name="uq_payments_project_id_receipt_number"
        ),
        UniqueConstraint(
            "project_id",
            "receipt_series",
            "receipt_seq",
            name="uq_payments_project_id_receipt_series",
        ),
        UniqueConstraint("id", "organization_id", name="uq_payments_id_organization_id"),
        UniqueConstraint("id", "booking_id", "organization_id", name="uq_payments_id_booking_id"),
        ForeignKeyConstraint(
            ["booking_id", "project_id", "organization_id"],
            ["bookings.id", "bookings.project_id", "bookings.organization_id"],
            ondelete="RESTRICT",
            name="fk_payments_booking_id_bookings",
        ),
        ForeignKeyConstraint(
            ["bank_account_id", "project_id", "organization_id"],
            ["bank_accounts.id", "bank_accounts.project_id", "bank_accounts.organization_id"],
            name="fk_payments_bank_account_id_bank_accounts",
        ),
        ForeignKeyConstraint(
            ["proof_document_id", "organization_id"],
            ["documents.id", "documents.organization_id"],
            name="fk_payments_proof_document_id_documents",
        ),
        Index(
            "uq_payments_reference",
            "project_id",
            "mode",
            "reference",
            "amount",
            unique=True,
            postgresql_where=text("reference IS NOT NULL AND status = 'recorded'"),
        ),
        Index(
            "uq_payments_idempotency",
            "organization_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index("ix_payments_booking", "booking_id", "received_on"),
        Index("ix_payments_keyset", "project_id", "received_on", "id"),
        Index(
            "ix_payments_unallocated",
            "booking_id",
            postgresql_where=text("status = 'recorded' AND allocated_amount < amount"),
        ),
        Index(
            "ix_payments_bank_date",
            "bank_account_id",
            "received_on",
            postgresql_where=text("bank_account_id IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    booking_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    receipt_series: Mapped[str] = mapped_column(String(10))
    receipt_seq: Mapped[int] = mapped_column(BigInteger)
    receipt_number: Mapped[str] = mapped_column(String(40))
    payer_name: Mapped[str] = mapped_column(String(200))
    amount: Mapped[Decimal] = _money()
    mode: Mapped[str] = mapped_column(String(15))
    reference: Mapped[str | None] = mapped_column(String(100))
    instrument_date: Mapped[date | None] = mapped_column(Date)
    received_on: Mapped[date] = mapped_column(Date)
    # The bank the buyer's cheque or draft is drawn on (the escrow account is ``bank_account_id``).
    drawee_bank: Mapped[str | None] = mapped_column(String(100))
    bank_account_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    proof_document_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    note: Mapped[str | None] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(10), server_default="recorded", default="recorded")
    status_reason: Mapped[str | None] = mapped_column(String(300))
    status_changed_by: Mapped[uuid.UUID | None] = _user()
    status_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    allocated_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal(0)
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(100))
    request_hash: Mapped[str | None] = mapped_column(String(64))
    created_by: Mapped[uuid.UUID | None] = _user()


class PaymentAllocation(UUIDPrimaryKeyMixin, Base):
    """How much of a payment goes to which invoice, always for the same booking."""

    __tablename__ = "payment_allocations"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount"),
        CheckConstraint("(voided_at IS NULL) = (void_reason IS NULL)", name="void"),
        ForeignKeyConstraint(
            ["payment_id", "booking_id", "organization_id"],
            ["payments.id", "payments.booking_id", "payments.organization_id"],
            ondelete="RESTRICT",
            name="fk_payment_allocations_payment_id_payments",
        ),
        ForeignKeyConstraint(
            ["invoice_id", "booking_id", "organization_id"],
            ["invoices.id", "invoices.booking_id", "invoices.organization_id"],
            ondelete="RESTRICT",
            name="fk_payment_allocations_invoice_id_invoices",
        ),
        Index(
            "ix_payment_allocations_invoice",
            "invoice_id",
            postgresql_where=text("voided_at IS NULL"),
        ),
        Index(
            "ix_payment_allocations_payment",
            "payment_id",
            postgresql_where=text("voided_at IS NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    booking_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    payment_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    invoice_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    amount: Mapped[Decimal] = _money()
    created_by: Mapped[uuid.UUID | None] = _user()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    void_reason: Mapped[str | None] = mapped_column(String(300))


class CancellationSettlement(UUIDPrimaryKeyMixin, Base):
    """What happens to the money received on a cancelled booking: kept, and refunded."""

    __tablename__ = "cancellation_settlements"
    __table_args__ = (
        CheckConstraint("received_amount >= 0", name="received"),
        CheckConstraint("forfeited_amount >= 0", name="forfeited"),
        CheckConstraint("forfeited_amount <= received_amount", name="settlement_forfeit"),
        UniqueConstraint("booking_id", name="uq_cancellation_settlements_booking_id"),
        UniqueConstraint(
            "id", "organization_id", name="uq_cancellation_settlements_id_organization_id"
        ),
        ForeignKeyConstraint(
            ["booking_id", "project_id", "organization_id"],
            ["bookings.id", "bookings.project_id", "bookings.organization_id"],
            ondelete="RESTRICT",
            name="fk_cancellation_settlements_booking_id_bookings",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    booking_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    received_amount: Mapped[Decimal] = _money()
    forfeited_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal(0)
    )
    refund_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), Computed("received_amount - forfeited_amount", persisted=True)
    )
    reason: Mapped[str] = mapped_column(String(300))
    decided_by: Mapped[uuid.UUID | None] = _user()
    decided_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )


class Investment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "investments"
    __table_args__ = (
        CheckConstraint("kind IN ('equity', 'loan')", name="kind"),
        CheckConstraint("amount > 0 AND amount <= 100000000000", name="amount"),
        CheckConstraint("interest_rate >= 0 AND interest_rate <= 100", name="interest_rate"),
        CheckConstraint("kind = 'loan' OR interest_rate IS NULL", name="rate_loan_only"),
        CheckConstraint("(voided_at IS NULL) = (void_reason IS NULL)", name="void"),
        UniqueConstraint("id", "organization_id", name="uq_investments_id_organization_id"),
        _project_fk("investments"),
        ForeignKeyConstraint(
            ["bank_account_id", "project_id", "organization_id"],
            ["bank_accounts.id", "bank_accounts.project_id", "bank_accounts.organization_id"],
            name="fk_investments_bank_account_id_bank_accounts",
        ),
        Index(
            "ix_investments_project_date",
            "project_id",
            "invested_on",
            postgresql_where=text("voided_at IS NULL"),
        ),
        Index(
            "uq_investments_idempotency",
            "organization_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(String(10))
    source_name: Mapped[str] = mapped_column(String(150))
    amount: Mapped[Decimal] = _money()
    invested_on: Mapped[date] = mapped_column(Date)
    interest_rate: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    note: Mapped[str | None] = mapped_column(String(300))
    bank_account_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    idempotency_key: Mapped[str | None] = mapped_column(String(100))
    request_hash: Mapped[str | None] = mapped_column(String(64))
    created_by: Mapped[uuid.UUID | None] = _user()
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    voided_by: Mapped[uuid.UUID | None] = _user()
    void_reason: Mapped[str | None] = mapped_column(String(300))


class ExpenseHead(UUIDPrimaryKeyMixin, Base):
    """The category of an expense: data, so the P&L can group by it. Marketing is not a head (its
    cost is read from the spend log, and a head would count it twice)."""

    __tablename__ = "expense_heads"
    __table_args__ = (
        CheckConstraint("kind IN ('operating', 'commission', 'refund', 'financing')", name="kind"),
        CheckConstraint("lower(btrim(name)) <> 'marketing'", name="not_marketing"),
        UniqueConstraint("organization_id", "name", name="uq_expense_heads_organization_id_name"),
        UniqueConstraint("id", "organization_id", name="uq_expense_heads_id_organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    name: Mapped[str] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(10), server_default="operating", default="operating")
    is_system: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    sort_order: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )


class Expense(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Money paid out by the project. Not a vendor invoice. A wrong entry is voided and re-entered.

    The amount, date and head are a record and never change."""

    __tablename__ = "expenses"
    __table_args__ = (
        CheckConstraint("amount > 0 AND amount <= 100000000000", name="amount"),
        CheckConstraint("origin IN ('manual', 'commission', 'refund')", name="origin"),
        CheckConstraint("(origin = 'refund') = (settlement_id IS NOT NULL)", name="refund_link"),
        CheckConstraint("(voided_at IS NULL) = (void_reason IS NULL)", name="void"),
        UniqueConstraint("id", "organization_id", name="uq_expenses_id_organization_id"),
        _project_fk("expenses"),
        ForeignKeyConstraint(
            ["head_id", "organization_id"],
            ["expense_heads.id", "expense_heads.organization_id"],
            name="fk_expenses_head_id_expense_heads",
        ),
        ForeignKeyConstraint(
            ["settlement_id", "organization_id"],
            ["cancellation_settlements.id", "cancellation_settlements.organization_id"],
            name="fk_expenses_settlement_id_cancellation_settlements",
        ),
        ForeignKeyConstraint(
            ["bank_account_id", "project_id", "organization_id"],
            ["bank_accounts.id", "bank_accounts.project_id", "bank_accounts.organization_id"],
            name="fk_expenses_bank_account_id_bank_accounts",
        ),
        ForeignKeyConstraint(
            ["proof_document_id", "organization_id"],
            ["documents.id", "documents.organization_id"],
            name="fk_expenses_proof_document_id_documents",
        ),
        Index(
            "ix_expenses_project_date",
            "project_id",
            "expense_date",
            postgresql_where=text("voided_at IS NULL"),
        ),
        Index(
            "ix_expenses_head",
            "project_id",
            "head_id",
            "expense_date",
            postgresql_where=text("voided_at IS NULL"),
        ),
        Index("ix_expenses_keyset", "project_id", "expense_date", "id"),
        Index(
            "ix_expenses_settlement",
            "settlement_id",
            postgresql_where=text("settlement_id IS NOT NULL AND voided_at IS NULL"),
        ),
        Index(
            "uq_expenses_idempotency",
            "organization_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    head_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    amount: Mapped[Decimal] = _money()
    expense_date: Mapped[date] = mapped_column(Date)
    payee: Mapped[str] = mapped_column(String(200))
    origin: Mapped[str] = mapped_column(String(10), server_default="manual", default="manual")
    settlement_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    bank_account_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reference: Mapped[str | None] = mapped_column(String(100))
    note: Mapped[str | None] = mapped_column(String(300))
    proof_document_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    idempotency_key: Mapped[str | None] = mapped_column(String(100))
    request_hash: Mapped[str | None] = mapped_column(String(64))
    created_by: Mapped[uuid.UUID | None] = _user()
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    voided_by: Mapped[uuid.UUID | None] = _user()
    void_reason: Mapped[str | None] = mapped_column(String(300))


class CompletionSnapshot(UUIDPrimaryKeyMixin, Base):
    """How far construction has got on a date: the recorded input to revenue recognition."""

    __tablename__ = "completion_snapshots"
    __table_args__ = (
        CheckConstraint("percent_complete >= 0 AND percent_complete <= 100", name="percent"),
        UniqueConstraint("project_id", "as_of", name="uq_completion_snapshots_project_id_as_of"),
        _project_fk("completion_snapshots"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    as_of: Mapped[date] = mapped_column(Date)
    percent_complete: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    note: Mapped[str | None] = mapped_column(String(300))
    recorded_by: Mapped[uuid.UUID | None] = _user()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )


class BankStatement(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "bank_statements"
    __table_args__ = (
        CheckConstraint("line_count >= 0", name="line_count"),
        CheckConstraint("period_end >= period_start", name="period"),
        UniqueConstraint(
            "bank_account_id", "sha256", name="uq_bank_statements_bank_account_id_sha256"
        ),
        UniqueConstraint("id", "organization_id", name="uq_bank_statements_id_organization_id"),
        ForeignKeyConstraint(
            ["bank_account_id", "organization_id"],
            ["bank_accounts.id", "bank_accounts.organization_id"],
            ondelete="RESTRICT",
            name="fk_bank_statements_bank_account_id_bank_accounts",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    bank_account_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    period_start: Mapped[date] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date)
    file_name: Mapped[str] = mapped_column(String(255))
    sha256: Mapped[str] = mapped_column(String(64))
    line_count: Mapped[int] = mapped_column(Integer)
    uploaded_by: Mapped[uuid.UUID | None] = _user()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )


class BankStatementLine(UUIDPrimaryKeyMixin, Base):
    """One transaction on a statement. Exactly one of debit and credit has a value."""

    __tablename__ = "bank_statement_lines"
    __table_args__ = (
        CheckConstraint("debit >= 0", name="debit"),
        CheckConstraint("credit >= 0", name="credit"),
        CheckConstraint("(debit > 0) <> (credit > 0)", name="bank_lines_one_side"),
        UniqueConstraint(
            "bank_account_id", "line_hash", name="uq_bank_statement_lines_bank_account_id_line_hash"
        ),
        UniqueConstraint(
            "id", "organization_id", name="uq_bank_statement_lines_id_organization_id"
        ),
        ForeignKeyConstraint(
            ["statement_id", "organization_id"],
            ["bank_statements.id", "bank_statements.organization_id"],
            ondelete="RESTRICT",
            name="fk_bank_statement_lines_statement_id_bank_statements",
        ),
        ForeignKeyConstraint(
            ["bank_account_id", "organization_id"],
            ["bank_accounts.id", "bank_accounts.organization_id"],
            name="fk_bank_statement_lines_bank_account_id_bank_accounts",
        ),
        Index("ix_bank_lines_account_date", "bank_account_id", "txn_date"),
        Index("ix_bank_lines_statement", "statement_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    bank_account_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    statement_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    txn_date: Mapped[date] = mapped_column(Date)
    description: Mapped[str] = mapped_column(String(500))
    reference: Mapped[str | None] = mapped_column(String(100))
    debit: Mapped[Decimal] = mapped_column(Numeric(14, 2), server_default="0", default=Decimal(0))
    credit: Mapped[Decimal] = mapped_column(Numeric(14, 2), server_default="0", default=Decimal(0))
    balance: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    line_hash: Mapped[str] = mapped_column(String(64))


class BankAdjustment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Interest credited or charges debited by the bank, recorded from a statement line."""

    __tablename__ = "bank_adjustments"
    __table_args__ = (
        CheckConstraint("kind IN ('interest', 'charges')", name="kind"),
        CheckConstraint("amount > 0", name="amount"),
        CheckConstraint("(voided_at IS NULL) = (void_reason IS NULL)", name="void"),
        UniqueConstraint("id", "organization_id", name="uq_bank_adjustments_id_organization_id"),
        ForeignKeyConstraint(
            ["bank_account_id", "organization_id"],
            ["bank_accounts.id", "bank_accounts.organization_id"],
            name="fk_bank_adjustments_bank_account_id_bank_accounts",
        ),
        Index(
            "ix_bank_adjustments_account_date",
            "bank_account_id",
            "adj_date",
            postgresql_where=text("voided_at IS NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    bank_account_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(String(10))
    amount: Mapped[Decimal] = _money()
    adj_date: Mapped[date] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(String(300))
    created_by: Mapped[uuid.UUID | None] = _user()
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    voided_by: Mapped[uuid.UUID | None] = _user()
    void_reason: Mapped[str | None] = mapped_column(String(300))


class BankFinancingEntry(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """What a bank line of company borrowing is in the books: a drawdown in, or a repayment,
    prepayment or fee out. Made once from the financial planning debt record that the line clears
    (never typed twice), matched to its line like a receipt or an expense, and voided with it."""

    __tablename__ = "bank_financing_entries"
    __table_args__ = (
        CheckConstraint("kind IN ('drawdown', 'repayment', 'prepayment', 'fee')", name="kind"),
        CheckConstraint("amount > 0", name="amount"),
        CheckConstraint(
            "principal >= 0 AND interest >= 0 AND fees >= 0"
            " AND principal + interest + fees = amount",
            name="parts",
        ),
        CheckConstraint("(voided_at IS NULL) = (void_reason IS NULL)", name="void"),
        UniqueConstraint(
            "id", "organization_id", name="uq_bank_financing_entries_id_organization_id"
        ),
        ForeignKeyConstraint(
            ["bank_account_id", "organization_id"],
            ["bank_accounts.id", "bank_accounts.organization_id"],
            name="fk_bank_financing_entries_bank_account_id_bank_accounts",
        ),
        _project_fk("bank_financing_entries"),
        Index(
            "uq_bank_financing_entries_source",
            "organization_id",
            "source_type",
            "source_id",
            unique=True,
            postgresql_where=text("voided_at IS NULL"),
        ),
        Index(
            "ix_bank_financing_entries_account_date",
            "bank_account_id",
            "entry_date",
            postgresql_where=text("voided_at IS NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    bank_account_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(String(10))
    amount: Mapped[Decimal] = _money()
    principal: Mapped[Decimal] = _money()
    interest: Mapped[Decimal] = _money()
    fees: Mapped[Decimal] = _money()
    entry_date: Mapped[date] = mapped_column(Date)
    source_type: Mapped[str] = mapped_column(String(30))
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    reference: Mapped[str | None] = mapped_column(String(100))
    created_by: Mapped[uuid.UUID | None] = _user()
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    voided_by: Mapped[uuid.UUID | None] = _user()
    void_reason: Mapped[str | None] = mapped_column(String(300))


class ReconciliationMatch(UUIDPrimaryKeyMixin, Base):
    """Pairs one bank line with one book entry. ``suggested`` is the system's guess, ``confirmed``
    is a decision, ``rejected`` records "not a match" so it is not suggested again."""

    __tablename__ = "reconciliation_matches"
    __table_args__ = (
        CheckConstraint("kind IN ('payment', 'expense', 'adjustment', 'financing')", name="kind"),
        CheckConstraint("status IN ('suggested', 'confirmed', 'rejected')", name="status"),
        CheckConstraint("confidence BETWEEN 0 AND 100", name="confidence"),
        CheckConstraint(
            "num_nonnulls(payment_id, expense_id, adjustment_id, financing_id) = 1"
            " AND (kind = 'payment') = (payment_id IS NOT NULL)"
            " AND (kind = 'expense') = (expense_id IS NOT NULL)"
            " AND (kind = 'adjustment') = (adjustment_id IS NOT NULL)"
            " AND (kind = 'financing') = (financing_id IS NOT NULL)",
            name="matches_one_target",
        ),
        CheckConstraint("(status = 'suggested') = (decided_at IS NULL)", name="matches_decided"),
        ForeignKeyConstraint(
            ["bank_line_id", "organization_id"],
            ["bank_statement_lines.id", "bank_statement_lines.organization_id"],
            ondelete="RESTRICT",
            name="fk_reconciliation_matches_bank_line_id_bank_statement_lines",
        ),
        ForeignKeyConstraint(
            ["payment_id", "organization_id"],
            ["payments.id", "payments.organization_id"],
            name="fk_reconciliation_matches_payment_id_payments",
        ),
        ForeignKeyConstraint(
            ["expense_id", "organization_id"],
            ["expenses.id", "expenses.organization_id"],
            name="fk_reconciliation_matches_expense_id_expenses",
        ),
        ForeignKeyConstraint(
            ["adjustment_id", "organization_id"],
            ["bank_adjustments.id", "bank_adjustments.organization_id"],
            name="fk_reconciliation_matches_adjustment_id_bank_adjustments",
        ),
        ForeignKeyConstraint(
            ["financing_id", "organization_id"],
            ["bank_financing_entries.id", "bank_financing_entries.organization_id"],
            name="fk_reconciliation_matches_financing_id_bank_financing_entries",
        ),
        Index(
            "uq_matches_financing_confirmed",
            "financing_id",
            unique=True,
            postgresql_where=text("status = 'confirmed' AND financing_id IS NOT NULL"),
        ),
        Index(
            "uq_matches_line_confirmed",
            "bank_line_id",
            unique=True,
            postgresql_where=text("status = 'confirmed'"),
        ),
        Index(
            "uq_matches_payment_confirmed",
            "payment_id",
            unique=True,
            postgresql_where=text("status = 'confirmed' AND payment_id IS NOT NULL"),
        ),
        Index(
            "uq_matches_expense_confirmed",
            "expense_id",
            unique=True,
            postgresql_where=text("status = 'confirmed' AND expense_id IS NOT NULL"),
        ),
        Index(
            "uq_matches_adjustment_confirmed",
            "adjustment_id",
            unique=True,
            postgresql_where=text("status = 'confirmed' AND adjustment_id IS NOT NULL"),
        ),
        Index(
            "uq_matches_pair",
            "bank_line_id",
            "payment_id",
            "expense_id",
            "adjustment_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        Index(
            "ix_matches_suggested",
            "bank_line_id",
            postgresql_where=text("status = 'suggested'"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    bank_line_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(String(10))
    payment_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    expense_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    adjustment_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    financing_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(10))
    confidence: Mapped[int | None] = mapped_column(SmallInteger)
    decided_by: Mapped[uuid.UUID | None] = _user()
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )


class ReconciliationPeriod(UUIDPrimaryKeyMixin, Base):
    """A month of one bank account. Closing it locks it in the database; reopening is audited."""

    __tablename__ = "reconciliation_periods"
    __table_args__ = (
        CheckConstraint("status IN ('open', 'closed')", name="status"),
        CheckConstraint("month = date_trunc('month', month)::date", name="recon_month_first_day"),
        CheckConstraint(
            "(status = 'closed') = (closed_at IS NOT NULL AND closing_book_balance IS NOT NULL"
            " AND closing_bank_balance IS NOT NULL)",
            name="recon_closed",
        ),
        CheckConstraint("(reopened_at IS NULL) = (reopen_reason IS NULL)", name="recon_reopen"),
        UniqueConstraint(
            "bank_account_id", "month", name="uq_reconciliation_periods_bank_account_id_month"
        ),
        ForeignKeyConstraint(
            ["bank_account_id", "organization_id"],
            ["bank_accounts.id", "bank_accounts.organization_id"],
            ondelete="RESTRICT",
            name="fk_reconciliation_periods_bank_account_id_bank_accounts",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    bank_account_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    month: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(6), server_default="open", default="open")
    closing_book_balance: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    closing_bank_balance: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    closed_by: Mapped[uuid.UUID | None] = _user()
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reopened_by: Mapped[uuid.UUID | None] = _user()
    reopened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reopen_reason: Mapped[str | None] = mapped_column(String(300))


class FinanceDemandLetter(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Automated milestone-to-demand letter & bank disbursal pack (E9 S21)."""

    __tablename__ = "finance_demand_letters"
    __table_args__ = (
        UniqueConstraint("project_id", "letter_number", name="uq_demand_letter_proj_num"),
        Index("ix_finance_demand_letters_project_status", "project_id", "status"),
        Index("ix_finance_demand_letters_booking_milestone_id", "booking_milestone_id"),
    )

    # Migration 0081 creates no index on organization_id, so not ``_org()``.
    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    booking_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False
    )
    milestone_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("unit_milestones.id", ondelete="SET NULL")
    )
    invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("invoices.id", ondelete="SET NULL")
    )
    # The stage of the booking's own payment schedule that the letter asks for. The constraint is
    # named by hand: the conventional name is longer than PostgreSQL allows.
    booking_milestone_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        ForeignKey(
            "booking_milestones.id",
            ondelete="SET NULL",
            name="fk_finance_demand_letters_booking_milestone_id",
        ),
    )
    letter_number: Mapped[str] = mapped_column(String(40), nullable=False)
    milestone_name: Mapped[str] = mapped_column(String(160), nullable=False)
    amount_due: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    due_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(20), server_default="draft", default="draft")
    reviewed_by: Mapped[uuid.UUID | None] = _user()
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    bank_disbursal_pack_url: Mapped[str | None] = mapped_column(String(500))
    notes: Mapped[str | None] = mapped_column(Text)
    # Who raised it by hand; none for an automatic letter. The creator cannot review it.
    created_by: Mapped[uuid.UUID | None] = _user()


class FinancePaymentReminderRule(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Configurable multi-stage payment reminder rule (E9 S22)."""

    __tablename__ = "finance_payment_reminder_rules"
    __table_args__ = (Index("ix_finance_reminder_rules_project", "project_id"),)

    # Migration 0081 creates no index on organization_id, so not ``_org()``.
    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    stage: Mapped[str] = mapped_column(String(24), nullable=False)
    offset_days: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    channel: Mapped[str] = mapped_column(String(20), server_default="whatsapp", default="whatsapp")
    template_body: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)


class FinancePaymentReminderLog(UUIDPrimaryKeyMixin, Base):
    """Audit log of sent payment reminders per invoice & stage (E9 S22)."""

    __tablename__ = "finance_payment_reminder_logs"
    __table_args__ = (Index("ix_finance_reminder_logs_project", "project_id"),)

    # Migration 0081 creates no index on organization_id, so not ``_org()``.
    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False
    )
    booking_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False
    )
    rule_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("finance_payment_reminder_rules.id", ondelete="SET NULL")
    )
    stage: Mapped[str] = mapped_column(String(24), nullable=False)
    channel: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), server_default="sent", default="sent")
    # Why a reminder was not sent (consent, template, paid, disputed, cancelled ...).
    skip_reason: Mapped[str | None] = mapped_column(String(80))
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )
