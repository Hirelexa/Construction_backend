"""Wage registers, contractor invoices, payments and daily labour cost.

Migration 0062 is the source of truth. Design: docs/HRMS_SCHEMA_AND_STORIES.md section 4.8. A muster
roll is billed once (unique on ``contractor_invoice_muster_rolls.muster_roll_id``); registers and
labour cost are built from locked muster rolls only. Amounts are NUMERIC(14, 2), never float.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

REGISTER_STATUSES = ("draft", "approved", "paid")
INVOICE_STATUSES = (
    "submitted",
    "manpower_verified",
    "records_verified",
    "approved",
    "rejected",
    "paid",
)
PAYMENT_MODES = ("bank_transfer", "cheque", "cash", "upi")
PAYMENT_STATUSES = ("initiated", "processed", "failed")


def _sql_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)


def _child_fk(
    table: str, column: str, parent: str, *, ondelete: str = "RESTRICT", name: str | None = None
) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        [column, "organization_id"],
        [f"{parent}.id", f"{parent}.organization_id"],
        ondelete=ondelete,
        name=name or f"fk_{table}_{column}_{parent}",
    )


def _money(nullable: bool = False) -> Mapped[Decimal]:
    return mapped_column(
        Numeric(14, 2),
        nullable=nullable,
        default=None if nullable else Decimal("0"),
        server_default=None if nullable else text("0"),
    )


class WageRegister(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "wage_registers"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(REGISTER_STATUSES)})", name="status"),
        CheckConstraint("period_end >= period_start", name="period"),
        UniqueConstraint("id", "organization_id", name="uq_wage_registers_id_organization_id"),
        UniqueConstraint(
            "organization_id",
            "contractor_id",
            "project_id",
            "period_start",
            "period_end",
            name="uq_wage_registers_period",
        ),
        _child_fk("wage_registers", "contractor_id", "labour_contractors"),
        _child_fk("wage_registers", "project_id", "projects"),
        Index("ix_wage_registers_organization_id", "organization_id"),
        Index("ix_wage_registers_contractor_period", "contractor_id", "period_start"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    contractor_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    period_start: Mapped[date] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(12), default="draft", server_default="draft")
    approved_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WageRegisterLine(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "wage_register_lines"
    __table_args__ = (
        CheckConstraint("approved_days >= 0 AND approved_hours >= 0", name="quantities"),
        UniqueConstraint("register_id", "worker_id", name="uq_wage_register_lines_worker"),
        _child_fk("wage_register_lines", "register_id", "wage_registers", ondelete="CASCADE"),
        _child_fk("wage_register_lines", "worker_id", "contractor_workers"),
        Index("ix_wage_register_lines_organization_id", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    register_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    worker_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    approved_days: Mapped[Decimal] = mapped_column(Numeric(7, 1), server_default=text("0"))
    approved_hours: Mapped[Decimal] = mapped_column(Numeric(9, 2), server_default=text("0"))
    overtime_hours: Mapped[Decimal] = mapped_column(Numeric(9, 2), server_default=text("0"))
    daily_rate: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    gross_wages: Mapped[Decimal] = _money()
    overtime_amount: Mapped[Decimal] = _money()
    lawful_deductions: Mapped[Decimal] = _money()
    net_wages: Mapped[Decimal] = _money()


class ContractorInvoice(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "contractor_invoices"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(INVOICE_STATUSES)})", name="status"),
        CheckConstraint("period_end >= period_start", name="period"),
        CheckConstraint(
            "amount >= 0 AND tax >= 0 AND retention >= 0 AND deductions >= 0", name="amounts"
        ),
        UniqueConstraint("id", "organization_id", name="uq_contractor_invoices_id_organization_id"),
        UniqueConstraint(
            "organization_id", "contractor_id", "invoice_no", name="uq_contractor_invoices_no"
        ),
        _child_fk("contractor_invoices", "contractor_id", "labour_contractors"),
        _child_fk("contractor_invoices", "work_order_id", "contractor_work_orders"),
        Index("ix_contractor_invoices_organization_id", "organization_id"),
        Index("ix_contractor_invoices_status", "organization_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    invoice_no: Mapped[str] = mapped_column(String(60))
    contractor_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    work_order_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    period_start: Mapped[date] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date)
    amount: Mapped[Decimal] = _money()
    tax: Mapped[Decimal] = _money()
    retention: Mapped[Decimal] = _money()
    deductions: Mapped[Decimal] = _money()
    net_amount: Mapped[Decimal] = _money()
    status: Mapped[str] = mapped_column(String(20), default="submitted", server_default="submitted")
    submitted_by_account: Mapped[uuid.UUID] = mapped_column(Uuid)
    verified_manpower_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    verified_manpower_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_records_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    verified_records_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_note: Mapped[str | None] = mapped_column(String(300))
    documents: Mapped[list[Any]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )


class ContractorInvoiceMusterRoll(UUIDPrimaryKeyMixin, Base):
    """Which muster rolls an invoice bills. A roll can be billed once, ever."""

    __tablename__ = "contractor_invoice_muster_rolls"
    __table_args__ = (
        UniqueConstraint("muster_roll_id", name="uq_contractor_invoice_muster_rolls_roll"),
        _child_fk(
            "contractor_invoice_muster_rolls",
            "invoice_id",
            "contractor_invoices",
            ondelete="CASCADE",
            name="fk_invoice_muster_rolls_invoice_id",
        ),
        _child_fk(
            "contractor_invoice_muster_rolls",
            "muster_roll_id",
            "muster_rolls",
            name="fk_invoice_muster_rolls_muster_roll_id",
        ),
        Index("ix_invoice_muster_rolls_organization_id", "organization_id"),
        Index("ix_invoice_muster_rolls_invoice_id", "invoice_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    invoice_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    muster_roll_id: Mapped[uuid.UUID] = mapped_column(Uuid)


class ContractorPayment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "contractor_payments"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount"),
        CheckConstraint(f"mode IN ({_sql_in(PAYMENT_MODES)})", name="mode"),
        CheckConstraint(f"status IN ({_sql_in(PAYMENT_STATUSES)})", name="status"),
        _child_fk("contractor_payments", "invoice_id", "contractor_invoices"),
        Index("ix_contractor_payments_organization_id", "organization_id"),
        Index("ix_contractor_payments_invoice_id", "invoice_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    invoice_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    paid_on: Mapped[date | None] = mapped_column(Date)
    mode: Mapped[str] = mapped_column(String(20))
    reference: Mapped[str | None] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(12), default="initiated", server_default="initiated")
    recorded_by: Mapped[uuid.UUID] = mapped_column(Uuid)


class LabourCostEntry(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Daily labour cost of one locked muster roll. ``finance_ref`` and ``posted_at`` stay null
    until the Finance posting decision (D6) is made."""

    __tablename__ = "labour_cost_entries"
    __table_args__ = (
        UniqueConstraint("organization_id", "muster_roll_id", name="uq_labour_cost_entries_roll"),
        _child_fk("labour_cost_entries", "project_id", "projects"),
        _child_fk("labour_cost_entries", "work_order_id", "contractor_work_orders"),
        _child_fk("labour_cost_entries", "muster_roll_id", "muster_rolls"),
        Index("ix_labour_cost_entries_organization_id", "organization_id"),
        Index("ix_labour_cost_entries_project_period", "project_id", "period"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    work_order_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    muster_roll_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    period: Mapped[date] = mapped_column(Date)
    regular_wages: Mapped[Decimal] = _money()
    overtime_wages: Mapped[Decimal] = _money()
    total: Mapped[Decimal] = _money()
    finance_ref: Mapped[str | None] = mapped_column(String(60))
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
