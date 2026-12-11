"""Contract workforce tables: trades, contractor logins, workers, work orders, rates, allocations.

Migrations are the source of truth (0059, 0060). Design: docs/HRMS_SCHEMA_AND_STORIES.md
sections 4.3 and 4.4. Every table carries ``organization_id`` with row level security; children
link to their parents with composite foreign keys ``(parent_id, organization_id)``.

Sensitive values (the worker's ID number) follow the AES-GCM pattern of ``owners/crypto.py``: the
encrypted value, its key id, a keyed hash so the same ID is one worker, and the last four digits.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CHAR,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

TRADE_STATUSES = ("active", "archived")
WORKER_STATUSES = ("pending_verification", "active", "inactive", "blocked", "demobilised")
DOCUMENT_STATUSES = ("pending", "verified", "rejected")
CONTRACTOR_USER_ROLES = ("representative", "staff")
WORK_ORDER_STATUSES = ("draft", "active", "closed")
ALLOCATION_STATUSES = ("active", "ended")


def _sql_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)


def _child_fk(
    table: str, column: str, parent: str, *, ondelete: str = "CASCADE", name: str | None = None
) -> ForeignKeyConstraint:
    """A composite foreign key ``(column, organization_id)`` to ``parent (id, organization_id)``."""
    return ForeignKeyConstraint(
        [column, "organization_id"],
        [f"{parent}.id", f"{parent}.organization_id"],
        ondelete=ondelete,
        name=name or f"fk_{table}_{column}_{parent}",
    )


class HrmsCounter(Base):
    """Per-organization running number for human-readable codes (worker, attendance, muster)."""

    __tablename__ = "hrms_counters"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(String(30), primary_key=True)
    last_number: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))


class Trade(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "trades"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(TRADE_STATUSES)})", name="status"),
        UniqueConstraint("id", "organization_id", name="uq_trades_id_organization_id"),
        UniqueConstraint("organization_id", "code", name="uq_trades_organization_id_code"),
        Index("ix_trades_organization_id", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    code: Mapped[str] = mapped_column(String(30))
    name: Mapped[str] = mapped_column(String(100))
    skill_category: Mapped[str | None] = mapped_column(String(40))
    standard_unit: Mapped[str | None] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")


class ContractorUser(Base):
    """An account that may act for a contractor (optional login, decision D2)."""

    __tablename__ = "contractor_users"
    __table_args__ = (
        CheckConstraint(f"role IN ({_sql_in(CONTRACTOR_USER_ROLES)})", name="role"),
        CheckConstraint("status IN ('active', 'revoked')", name="status"),
        _child_fk("contractor_users", "contractor_id", "labour_contractors"),
        Index("ix_contractor_users_organization_id", "organization_id"),
        Index("ix_contractor_users_account_id", "account_id"),
    )

    contractor_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    organization_id: Mapped[uuid.UUID] = _org()
    role: Mapped[str] = mapped_column(String(20), default="staff", server_default="staff")
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ContractorWorker(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A contract (daily-wage) worker. Not an employee: decision D1."""

    __tablename__ = "contractor_workers"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(WORKER_STATUSES)})", name="status"),
        CheckConstraint("experience_years IS NULL OR experience_years >= 0", name="experience"),
        CheckConstraint(
            "trade_id IS NOT NULL OR custom_trade_name IS NOT NULL",
            name="trade_or_custom_trade",
        ),
        CheckConstraint(
            "num_nonnulls(id_encrypted, id_key_id, id_hash, id_last4) IN (0, 4)", name="id_sealed"
        ),
        UniqueConstraint("id", "organization_id", name="uq_contractor_workers_id_organization_id"),
        UniqueConstraint(
            "organization_id", "worker_code", name="uq_contractor_workers_organization_id_code"
        ),
        _child_fk("contractor_workers", "contractor_id", "labour_contractors"),
        _child_fk("contractor_workers", "trade_id", "trades", ondelete="RESTRICT"),
        _child_fk("contractor_workers", "employee_id", "employees", ondelete="RESTRICT"),
        Index("ix_contractor_workers_organization_id", "organization_id"),
        Index("ix_contractor_workers_contractor_status", "contractor_id", "status"),
        Index("ix_contractor_workers_trade_id", "trade_id"),
        Index(
            "uq_contractor_workers_org_mobile",
            "organization_id",
            "mobile",
            unique=True,
            postgresql_where=text("mobile IS NOT NULL"),
        ),
        Index(
            "uq_contractor_workers_org_id_hash",
            "organization_id",
            "id_hash",
            unique=True,
            postgresql_where=text("id_hash IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    worker_code: Mapped[str] = mapped_column(String(30))
    contractor_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    full_name: Mapped[str] = mapped_column(String(150))
    photo_key: Mapped[str | None] = mapped_column(String(120))
    date_of_birth: Mapped[date | None] = mapped_column(Date)
    gender: Mapped[str | None] = mapped_column(String(20))
    mobile: Mapped[str | None] = mapped_column(String(20))
    language: Mapped[str | None] = mapped_column(String(30))
    id_type: Mapped[str | None] = mapped_column(String(30))
    id_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    id_key_id: Mapped[int | None] = mapped_column(SmallInteger)
    id_hash: Mapped[str | None] = mapped_column(CHAR(64))
    id_last4: Mapped[str | None] = mapped_column(CHAR(4))
    trade_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    custom_trade_name: Mapped[str | None] = mapped_column(String(100))
    skill_level: Mapped[str | None] = mapped_column(String(30))
    experience_years: Mapped[Decimal | None] = mapped_column(Numeric(4, 1))
    statutory_uan: Mapped[str | None] = mapped_column(String(20))
    pf_no: Mapped[str | None] = mapped_column(String(30))
    esic_no: Mapped[str | None] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(
        String(20), default="pending_verification", server_default="pending_verification"
    )
    initiated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    submitted_by_account: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    verified_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    biometric_user_code: Mapped[str | None] = mapped_column(String(40))
    qr_ref: Mapped[str | None] = mapped_column(String(60))
    employee_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class ContractorWorkerDocument(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "contractor_worker_documents"
    __table_args__ = (
        CheckConstraint(f"verification_status IN ({_sql_in(DOCUMENT_STATUSES)})", name="status"),
        _child_fk("contractor_worker_documents", "worker_id", "contractor_workers"),
        Index("ix_contractor_worker_documents_organization_id", "organization_id"),
        Index("ix_contractor_worker_documents_worker_id", "worker_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    worker_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    document_type: Mapped[str] = mapped_column(String(40))
    document_number: Mapped[str | None] = mapped_column(String(60))
    issue_date: Mapped[date | None] = mapped_column(Date)
    expiry_date: Mapped[date | None] = mapped_column(Date)
    file_key: Mapped[str | None] = mapped_column(String(120))
    verification_status: Mapped[str] = mapped_column(
        String(20), default="pending", server_default="pending"
    )
    verified_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ---- work orders, rates, allocations (migration 0060) -------------------------------------------


class ContractorWorkOrder(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "contractor_work_orders"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(WORK_ORDER_STATUSES)})", name="status"),
        CheckConstraint("authorised_manpower >= 0", name="manpower"),
        CheckConstraint("max_overtime_hours_per_day >= 0", name="max_overtime"),
        CheckConstraint("end_date IS NULL OR end_date >= start_date", name="date_order"),
        UniqueConstraint("id", "organization_id", name="uq_contractor_work_orders_id_org"),
        UniqueConstraint(
            "organization_id", "work_order_no", name="uq_contractor_work_orders_org_no"
        ),
        _child_fk("contractor_work_orders", "contractor_id", "labour_contractors"),
        _child_fk("contractor_work_orders", "project_id", "projects"),
        Index("ix_contractor_work_orders_organization_id", "organization_id"),
        Index("ix_contractor_work_orders_contractor_id", "contractor_id"),
        Index("ix_contractor_work_orders_project_id", "project_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    work_order_no: Mapped[str] = mapped_column(String(40))
    contractor_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    package: Mapped[str | None] = mapped_column(String(120))
    scope: Mapped[str | None] = mapped_column(Text)
    authorised_manpower: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    max_overtime_hours_per_day: Mapped[Decimal] = mapped_column(
        Numeric(4, 1), default=Decimal("4.0"), server_default=text("4")
    )
    status: Mapped[str] = mapped_column(String(20), default="draft", server_default="draft")


class WorkOrderRate(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """An effective-dated rate. Two rates for the same trade and skill cannot overlap in time
    (an exclusion constraint created in the migration, which needs ``btree_gist``)."""

    __tablename__ = "work_order_rates"
    __table_args__ = (
        CheckConstraint("daily_rate >= 0", name="daily_rate"),
        CheckConstraint("overtime_rate >= 0", name="overtime_rate"),
        CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="dates"),
        _child_fk("work_order_rates", "work_order_id", "contractor_work_orders"),
        _child_fk("work_order_rates", "trade_id", "trades", ondelete="RESTRICT"),
        Index("ix_work_order_rates_organization_id", "organization_id"),
        Index("ix_work_order_rates_work_order_id", "work_order_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    work_order_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    trade_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    skill_level: Mapped[str] = mapped_column(String(30), default="", server_default="")
    daily_rate: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    overtime_rate: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), server_default=text("0")
    )
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)


class WorkerAllocation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A worker deployed on a work order. No two active allocations of one worker may overlap
    (exclusion constraint in the migration)."""

    __tablename__ = "worker_allocations"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(ALLOCATION_STATUSES)})", name="status"),
        CheckConstraint("end_date IS NULL OR end_date >= start_date", name="date_order"),
        UniqueConstraint("id", "organization_id", name="uq_worker_allocations_id_organization_id"),
        _child_fk("worker_allocations", "worker_id", "contractor_workers"),
        _child_fk("worker_allocations", "project_id", "projects"),
        _child_fk("worker_allocations", "work_site_id", "work_sites", ondelete="RESTRICT"),
        _child_fk("worker_allocations", "work_order_id", "contractor_work_orders"),
        _child_fk("worker_allocations", "shift_id", "hrms_shifts", ondelete="RESTRICT"),
        _child_fk(
            "worker_allocations",
            "default_activity_id",
            "construction_activities",
            ondelete="RESTRICT",
            name="fk_worker_allocations_default_activity",
        ),
        _child_fk(
            "worker_allocations",
            "default_location_id",
            "site_locations",
            ondelete="RESTRICT",
            name="fk_worker_allocations_default_location",
        ),
        Index("ix_worker_allocations_organization_id", "organization_id"),
        Index("ix_worker_allocations_worker_id", "worker_id"),
        Index("ix_worker_allocations_work_order_id", "work_order_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    worker_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    work_site_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    work_order_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    shift_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    default_activity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    default_location_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    supervisor_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")


REPLACEMENT_STATUSES = ("requested", "approved", "rejected", "cancelled")
REPLACEMENT_REASONS = ("absconded", "unfit", "performance", "resigned", "medical", "other")


class WorkerReplacement(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A contractor's request to take a deployed worker off a work order and, optionally, put a
    named replacement in their place. HR decides it; approving ends the old allocation and starts
    the new one in the same step (migration 0067)."""

    __tablename__ = "worker_replacements"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(REPLACEMENT_STATUSES)})", name="status"),
        CheckConstraint(f"reason_code IN ({_sql_in(REPLACEMENT_REASONS)})", name="reason_code"),
        CheckConstraint(
            "substitute_worker_id IS NULL OR substitute_worker_id <> worker_id",
            name="different_workers",
        ),
        UniqueConstraint("id", "organization_id", name="uq_worker_replacements_id_organization_id"),
        _child_fk("worker_replacements", "contractor_id", "labour_contractors"),
        _child_fk("worker_replacements", "worker_id", "contractor_workers"),
        _child_fk(
            "worker_replacements",
            "substitute_worker_id",
            "contractor_workers",
            ondelete="RESTRICT",
        ),
        _child_fk("worker_replacements", "allocation_id", "worker_allocations"),
        _child_fk("worker_replacements", "work_order_id", "contractor_work_orders"),
        Index("ix_worker_replacements_organization_id", "organization_id"),
        Index("ix_worker_replacements_contractor", "contractor_id", "status"),
        # One open request per deployment.
        Index(
            "uq_worker_replacements_open",
            "allocation_id",
            unique=True,
            postgresql_where=text("status = 'requested'"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    contractor_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    work_order_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    allocation_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    worker_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    substitute_worker_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reason_code: Mapped[str] = mapped_column(String(20))
    reason: Mapped[str] = mapped_column(String(500))
    needed_from: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(12), default="requested", server_default="requested")
    requested_by_account: Mapped[uuid.UUID] = mapped_column(Uuid)
    decided_by_account: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_note: Mapped[str | None] = mapped_column(String(300))
