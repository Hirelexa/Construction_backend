# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Tables every RC5 domain shares (lead-owned; created by the RC5 migration).

* ``procurement_documents``: one index row per document of every kind, written by the owning domain
  in the same transaction as the document. Generic lists, lookups, counts and the dashboard read it,
  always filtered by project, kind, the domain's view grant and the departments the row holds.
* ``procurement_previews``: the short-lived digest a preview hands out, bound to the actor, the
  normalized input and the source versions it saw.
* ``procurement_sequences``: human references per project and kind (``PO-000123``).
* ``procurement_approvals``: the approval *request* of a document version, separate from the
  document's own state: policy and version pinned at submission, the band, the decision.
* ``procurement_obligations`` / ``procurement_obligation_events``: the dated residual of each supplier
  obligation portion (one row per obligation key, replaced at source, never summed across stages)
  and its append-only history. FP&A, the forecast and P29 read these.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

KINDS = (
    "policy",
    "vendor",
    "item",
    "store",
    "requisition",
    "rfq",
    "quote",
    "award",
    "order",
    "receipt",
    "inspection",
    "return",
    "stock",
    "invoice",
    "adjustment",
    "advance",
    "payment",
    "settlement",
    "beneficiary",
)
STATUSES = (
    "draft",
    "submitted",
    "returned",
    "rejected",
    "approved",
    "active",
    "suspended",
    "issued",
    "partial",
    "fulfilled",
    "expired",
    "closed",
    "held",
    "posted",
    "disputed",
    "scheduled",
    "recorded",
    "cleared",
    "cancelled",
    "reversed",
    "superseded",
)
APPROVAL_STATES = ("pending", "approved", "returned", "rejected", "withdrawn", "expired")
TIMINGS = ("principal", "retention", "withholding", "advance")


def sql_in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def org_fk() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True, nullable=False
    )


def user_fk() -> Mapped[uuid.UUID | None]:
    return mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))


def project_fk(table: str) -> ForeignKeyConstraint:
    """Every RC5 table: the project and its organization together, so a row can never point at a
    project of another tenant."""
    return ForeignKeyConstraint(
        ["project_id", "organization_id"],
        ["projects.id", "projects.organization_id"],
        ondelete="CASCADE",
        name=f"fk_{table}_project_id_projects",
    )


def money_col(nullable: bool = False) -> Mapped[Any]:
    return mapped_column(Numeric(18, 2), nullable=nullable)


def zero_money() -> Mapped[Decimal]:
    return mapped_column(Numeric(18, 2), server_default="0", default=Decimal(0), nullable=False)


def qty_col(nullable: bool = False) -> Mapped[Any]:
    return mapped_column(Numeric(15, 3), nullable=nullable)


def rate_col(nullable: bool = False) -> Mapped[Any]:
    return mapped_column(Numeric(18, 4), nullable=nullable)


class ProcurementDocument(TimestampMixin, Base):
    """The index row of one document (its id is the document's own id)."""

    __tablename__ = "procurement_documents"
    __table_args__ = (
        project_fk("procurement_documents"),
        CheckConstraint(sql_in("kind", KINDS), name="kind"),
        CheckConstraint(sql_in("status", STATUSES), name="status"),
        CheckConstraint("version >= 1", name="version"),
        UniqueConstraint(
            "project_id", "kind", "reference", name="uq_procurement_documents_reference"
        ),
        Index("ix_procurement_documents_list", "project_id", "kind", "event_on", "id"),
        Index("ix_procurement_documents_vendor", "project_id", "vendor_id", "kind"),
        Index(
            "ix_procurement_documents_source", "project_id", "source_ids", postgresql_using="gin"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    reference: Mapped[str] = mapped_column(String(60), nullable=False)
    label: Mapped[str] = mapped_column(String(500), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    event_on: Mapped[date] = mapped_column(Date, nullable=False)
    due_on: Mapped[date | None] = mapped_column(Date)
    vendor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    item_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default="{}", default=list
    )
    store_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default="{}", default=list
    )
    # documents this one was made from (PR of an RFQ, PO of a receipt...), for ``source_id`` filters
    source_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default="{}", default=list
    )
    # every department the document holds; a limited reader sees the row only if all are theirs
    department_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default="{}", default=list
    )
    amount: Mapped[Decimal | None] = money_col(nullable=True)
    open_amount: Mapped[Decimal | None] = money_col(nullable=True)
    search_text: Mapped[str] = mapped_column(String(1000), server_default="", default="")
    created_by: Mapped[uuid.UUID | None] = user_fk()
    submitted_by: Mapped[uuid.UUID | None] = user_fk()
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    previous_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class ProcurementPreview(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "procurement_previews"
    __table_args__ = (
        project_fk("procurement_previews"),
        UniqueConstraint("project_id", "digest", name="uq_procurement_previews_digest"),
        Index("ix_procurement_previews_expiry", "expires_at"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = user_fk()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ProcurementSequence(Base):
    __tablename__ = "procurement_sequences"
    __table_args__ = (project_fk("procurement_sequences"),)

    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    kind: Mapped[str] = mapped_column(String(24), primary_key=True)
    organization_id: Mapped[uuid.UUID] = org_fk()
    last_value: Mapped[int] = mapped_column(Integer, server_default="0", default=0, nullable=False)


class ProcurementApproval(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One approval request of one document version (its id is the engine's request id)."""

    __tablename__ = "procurement_approvals"
    __table_args__ = (
        project_fk("procurement_approvals"),
        CheckConstraint(sql_in("kind", KINDS), name="kind"),
        CheckConstraint(sql_in("state", APPROVAL_STATES), name="state"),
        CheckConstraint(sql_in("purpose", ("approve", "cancel", "reversal")), name="purpose"),
        UniqueConstraint("approval_id", name="uq_procurement_approvals_approval_id"),
        # one open decision per subject and version
        Index(
            "uq_procurement_approvals_open",
            "subject_id",
            "subject_version",
            unique=True,
            postgresql_where=text("state = 'pending'"),
        ),
        Index("ix_procurement_approvals_queue", "project_id", "state", "due_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    approval_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    subject_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    subject_version: Mapped[int] = mapped_column(Integer, nullable=False)
    workflow_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    policy_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    policy_version: Mapped[int | None] = mapped_column(Integer)
    amount: Mapped[Decimal | None] = money_col(nullable=True)
    department_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    state: Mapped[str] = mapped_column(String(10), server_default="pending", default="pending")
    requested_by: Mapped[uuid.UUID | None] = user_fk()
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[uuid.UUID | None] = user_fk()
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str | None] = mapped_column(String(1000))
    # what this request is for: "approve" (the document), "cancel" or "reversal" (a later request)
    purpose: Mapped[str] = mapped_column(String(10), server_default="approve", default="approve")
    effective_on: Mapped[date | None] = mapped_column(Date)


class ProcurementObligation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The current residual of one obligation portion. Each stage *replaces* the one before at
    source (an earmark becomes a commitment, a commitment becomes consumption), so adding the
    columns of different rows, or of one row, never double counts."""

    __tablename__ = "procurement_obligations"
    __table_args__ = (
        project_fk("procurement_obligations"),
        UniqueConstraint("project_id", "obligation_key", name="uq_procurement_obligations_key"),
        CheckConstraint(sql_in("source_kind", KINDS), name="source_kind"),
        CheckConstraint(sql_in("timing", TIMINGS), name="timing"),
        CheckConstraint(
            "earmarked >= 0 AND committed >= 0 AND consumed >= 0 AND unbilled >= 0 AND payable >= 0"
            " AND recorded >= 0 AND cleared >= 0",
            name="nonnegative",
        ),
        CheckConstraint("budget_month IS NULL OR extract(day FROM budget_month) = 1", name="month"),
        Index("ix_procurement_obligations_vendor", "project_id", "vendor_id", "expected_on"),
        Index("ix_procurement_obligations_line", "project_id", "budget_line_key", "budget_month"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    obligation_key: Mapped[str] = mapped_column(String(300), nullable=False)
    source_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    source_version: Mapped[int] = mapped_column(Integer, nullable=False)
    line_key: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    vendor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    department_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    cost_center_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    cost_code_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    budget_plan_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    budget_line_key: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    budget_month: Mapped[date | None] = mapped_column(Date)
    timing: Mapped[str] = mapped_column(String(12), server_default="principal", default="principal")
    planned: Mapped[Decimal] = zero_money()
    earmarked: Mapped[Decimal] = zero_money()
    committed: Mapped[Decimal] = zero_money()
    consumed: Mapped[Decimal] = zero_money()
    unbilled: Mapped[Decimal] = zero_money()
    payable: Mapped[Decimal] = zero_money()
    recorded: Mapped[Decimal] = zero_money()
    cleared: Mapped[Decimal] = zero_money()
    future_cash: Mapped[Decimal] = zero_money()
    planned_on: Mapped[date | None] = mapped_column(Date)  # first planned date, never rewritten
    expected_on: Mapped[date | None] = mapped_column(Date)
    due_on: Mapped[date | None] = mapped_column(Date)
    cash_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    links: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default="[]", default=list)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1, nullable=False)
    closed: Mapped[bool] = mapped_column(Boolean, server_default="false", default=False)


class ProcurementObligationEvent(UUIDPrimaryKeyMixin, Base):
    """Append-only: every change of an obligation row, with the source version that caused it."""

    __tablename__ = "procurement_obligation_events"
    __table_args__ = (
        project_fk("procurement_obligation_events"),
        UniqueConstraint(
            "obligation_id", "version", name="uq_procurement_obligation_events_version"
        ),
        Index("ix_procurement_obligation_events_key", "project_id", "obligation_key", "created_at"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    obligation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_obligations.id", ondelete="CASCADE"), nullable=False
    )
    obligation_key: Mapped[str] = mapped_column(String(300), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    source_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    source_version: Mapped[int] = mapped_column(Integer, nullable=False)
    event: Mapped[str] = mapped_column(String(40), nullable=False)
    before: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    after: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    actor_id: Mapped[uuid.UUID | None] = user_fk()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
