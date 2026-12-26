"""Shared tables of sales, collections and cash flow planning (docs/sales-planning/).

Idempotent writes, the audit trail, the binding of approval requests to what they approve, the
exception queue, per-project configuration, scanned planning files, import previews and the event
ledger consumers use to ignore a repeated or out-of-order event. Every row carries the project and
the organization, and every link to a project is a composite foreign key.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

SEVERITIES = ("info", "warning", "blocking")
EXCEPTION_STATUSES = ("open", "assigned", "resolved")
FILE_PURPOSES = (
    "import_xlsx",
    "payment_proof",
    "settlement_evidence",
    "dispute_evidence",
    "debt_evidence",
    "transfer_evidence",
    "export",
    # RC5 procurement evidence and report files (read only through the procurement routes)
    "rc5_vendor",
    "rc5_quote",
    "rc5_order",
    "rc5_receipt",
    "rc5_inspection",
    "rc5_invoice",
    "rc5_payment",
    "rc5_other",
    "rc5_export",
)
SCAN_STATES = ("pending", "clean", "infected")
EVENT_STATES = ("pending", "processed", "failed", "ignored")


def _sql(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True, nullable=False
    )


def _user() -> Mapped[uuid.UUID | None]:
    return mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))


def _project_fk(table: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["project_id", "organization_id"],
        ["projects.id", "projects.organization_id"],
        ondelete="CASCADE",
        name=f"fk_{table}_project_id_projects",
    )


class PlanningIdempotency(UUIDPrimaryKeyMixin, Base):
    """The stored answer of a keyed write, so a retry returns it and a changed body is refused."""

    __tablename__ = "planning_idempotency"
    __table_args__ = (
        _project_fk("planning_idempotency"),
        UniqueConstraint(
            "organization_id", "project_id", "scope", "key", name="uq_planning_idempotency_key"
        ),
        CheckConstraint("char_length(key) BETWEEN 8 AND 100", name="key"),
        CheckConstraint("char_length(request_hash) = 64", name="request_hash"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    scope: Mapped[str] = mapped_column(String(80))
    key: Mapped[str] = mapped_column(String(100))
    request_hash: Mapped[str] = mapped_column(String(64))
    status_code: Mapped[int] = mapped_column(SmallInteger)
    response: Mapped[dict[str, Any]] = mapped_column(JSONB)
    actor_id: Mapped[uuid.UUID | None] = _user()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class PlanningAudit(UUIDPrimaryKeyMixin, Base):
    """Who did what to a planning record, with the source version and the request id. Never holds
    proof files or bank details."""

    __tablename__ = "planning_audit"
    __table_args__ = (
        _project_fk("planning_audit"),
        CheckConstraint("source_version >= 1", name="source_version"),
        Index("ix_planning_audit_source", "project_id", "source_id", "occurred_at"),
        Index("ix_planning_audit_project_time", "project_id", "occurred_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    actor_id: Mapped[uuid.UUID | None] = _user()
    source_type: Mapped[str] = mapped_column(String(60))
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_version: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(60))
    reason: Mapped[str | None] = mapped_column(String(300))
    request_id: Mapped[str | None] = mapped_column(String(80))
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    # The moment it happened, not the start of the transaction: changes made in one transaction
    # still read in the order they were made.
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp(), nullable=False
    )


class PlanningApprovalBinding(UUIDPrimaryKeyMixin, Base):
    """Which record, and which version of it, an approval request decides. Never inferred from the
    request's text reference."""

    __tablename__ = "planning_approval_bindings"
    __table_args__ = (
        _project_fk("planning_approval_bindings"),
        ForeignKeyConstraint(
            ["approval_request_id", "organization_id"],
            ["approval_requests.id", "approval_requests.organization_id"],
            ondelete="CASCADE",
            name="fk_planning_approval_bindings_request_id_approval_requests",
        ),
        UniqueConstraint("organization_id", "approval_request_id", name="uq_planning_binding"),
        CheckConstraint("source_version >= 1", name="source_version"),
        Index("ix_planning_binding_source", "project_id", "source_type", "source_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    approval_request_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_type: Mapped[str] = mapped_column(String(60))
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_version: Mapped[int] = mapped_column(Integer)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class PlanningException(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One unresolved action per problem. ``dedupe_key`` makes a second report of the same problem
    find the first; resolving goes through the source that raised it."""

    __tablename__ = "planning_exceptions"
    __table_args__ = (
        _project_fk("planning_exceptions"),
        UniqueConstraint("project_id", "dedupe_key", name="uq_planning_exceptions_dedupe"),
        CheckConstraint(f"severity IN ({_sql(SEVERITIES)})", name="severity"),
        CheckConstraint(f"status IN ({_sql(EXCEPTION_STATUSES)})", name="status"),
        CheckConstraint("version >= 1", name="version"),
        Index("ix_planning_exceptions_open", "project_id", "status", "created_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    dedupe_key: Mapped[str] = mapped_column(String(200))
    code: Mapped[str] = mapped_column(String(160))
    message: Mapped[str] = mapped_column(String(2000))
    severity: Mapped[str] = mapped_column(String(10))
    field: Mapped[str | None] = mapped_column(String(2000))
    source_type: Mapped[str] = mapped_column(String(60))
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    threshold: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    owner_id: Mapped[uuid.UUID | None] = _user()
    due_on: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(10), server_default="open", default="open")
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_by: Mapped[uuid.UUID | None] = _user()


class PlanningConfiguration(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "planning_configurations"
    __table_args__ = (
        _project_fk("planning_configurations"),
        UniqueConstraint("project_id", name="uq_planning_configurations_project"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint("reserve >= 0", name="reserve"),
        CheckConstraint("due_days >= 0 AND grace_days >= 0", name="days"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    currency: Mapped[str] = mapped_column(String(3), server_default="INR", default="INR")
    reserve: Mapped[Decimal] = mapped_column(Numeric(16, 2), server_default="0", default=0)
    default_plan_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    due_days: Mapped[int] = mapped_column(Integer, server_default="7", default=7)
    grace_days: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    reminder_rules: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    updated_by: Mapped[uuid.UUID | None] = _user()


class PlanningFile(UUIDPrimaryKeyMixin, Base):
    """An uploaded import workbook, payment proof, bank statement or export. Private storage, a
    server-made key, scanned before anyone may download it. Its id is the ``document_id``."""

    __tablename__ = "planning_files"
    __table_args__ = (
        _project_fk("planning_files"),
        UniqueConstraint("id", "organization_id", name="uq_planning_files_id_organization_id"),
        UniqueConstraint("storage_key", name="uq_planning_files_storage_key"),
        CheckConstraint(f"purpose IN ({_sql(FILE_PURPOSES)})", name="purpose"),
        CheckConstraint(f"scan_status IN ({_sql(SCAN_STATES)})", name="scan_status"),
        CheckConstraint("size_bytes >= 0", name="size_bytes"),
        Index("ix_planning_files_project", "project_id", "purpose", "created_at"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    purpose: Mapped[str] = mapped_column(String(24))
    file_name: Mapped[str] = mapped_column(String(160))
    media_type: Mapped[str] = mapped_column(String(120))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(String(120))
    scan_status: Mapped[str] = mapped_column(
        String(10), server_default="pending", default="pending"
    )
    uploaded_by: Mapped[uuid.UUID | None] = _user()
    resource_type: Mapped[str | None] = mapped_column(String(60))
    resource_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class PlanningImport(UUIDPrimaryKeyMixin, Base):
    """A previewed workbook: the rows that passed, frozen with a digest, until confirmed."""

    __tablename__ = "planning_imports"
    __table_args__ = (
        _project_fk("planning_imports"),
        CheckConstraint("kind IN ('sales', 'marketing', 'receivables')", name="kind"),
        CheckConstraint("char_length(source_digest) = 64", name="source_digest"),
        Index("ix_planning_imports_project", "project_id", "created_at"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    document_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(String(12))
    first_month: Mapped[date] = mapped_column(Date)
    source_digest: Mapped[str] = mapped_column(String(64))
    rows: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    errors: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    created_by: Mapped[uuid.UUID | None] = _user()
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class PlanningEventLedger(UUIDPrimaryKeyMixin, Base):
    """What each consumer has already handled: a repeated event id is skipped, and an event whose
    source version is older than one already applied is ignored (ordered version checks)."""

    __tablename__ = "planning_event_ledger"
    __table_args__ = (
        _project_fk("planning_event_ledger"),
        UniqueConstraint(
            "organization_id", "consumer", "event_id", name="uq_planning_ledger_event"
        ),
        CheckConstraint(f"state IN ({_sql(EVENT_STATES)})", name="state"),
        Index("ix_planning_ledger_source", "consumer", "source_type", "source_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    consumer: Mapped[str] = mapped_column(String(60))
    event_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_type: Mapped[str] = mapped_column(String(60))
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_version: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(10))
    correlation_id: Mapped[str | None] = mapped_column(String(80))
    handled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


__all__ = [
    "PlanningApprovalBinding",
    "PlanningAudit",
    "PlanningConfiguration",
    "PlanningEventLedger",
    "PlanningException",
    "PlanningFile",
    "PlanningIdempotency",
    "PlanningImport",
]
