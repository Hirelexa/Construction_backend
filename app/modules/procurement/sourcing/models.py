# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Sourcing tables: purchasing policy, suppliers and their bank beneficiaries, reference data, the
item catalogue, stores, requisitions, RFQs, quotes and awards (screens P02 to P09).

Tenancy: every table carries ``organization_id``; every project table also carries ``project_id``
with the composite project foreign key, so a row can never point at another tenant's project. The
supplier *identity* (``procurement_vendor_parties``, ``procurement_vendor_aliases``) is
organization-wide so one supplier serving two projects is one party; each project reaches it only
through its own link row (``procurement_vendors``), which carries the lifecycle.

Money is ``Numeric(18, 2)``, unit prices ``Numeric(18, 4)``, quantities ``Numeric(15, 3)`` and
fractional rates ``Numeric(10, 8)``. Bank details exist only as AES-GCM ciphertext from the
existing field cipher plus a keyed fingerprint and the last four characters; nothing readable.
Every saved version of a document is also kept, unchanged, in ``procurement_sourcing_revisions``.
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
    Index,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.modules.procurement.common.models import (
    org_fk,
    project_fk,
    qty_col,
    rate_col,
    sql_in,
    user_fk,
    zero_money,
)

MASTER_STATUSES = (
    "draft",
    "submitted",
    "returned",
    "rejected",
    "approved",
    "active",
    "suspended",
    "cancelled",
    "superseded",
)
REQUISITION_STATUSES = (
    "draft",
    "submitted",
    "returned",
    "rejected",
    "approved",
    "partial",
    "fulfilled",
    "closed",
    "cancelled",
)
RFQ_STATUSES = (
    "draft",
    "submitted",
    "returned",
    "rejected",
    "approved",
    "issued",
    "closed",
    "cancelled",
)
QUOTE_STATUSES = ("draft", "submitted", "returned", "rejected", "approved", "expired", "cancelled")
AWARD_STATUSES = ("draft", "submitted", "returned", "rejected", "approved", "cancelled")
BENEFICIARY_STATUSES = (
    "draft",
    "submitted",
    "returned",
    "rejected",
    "approved",
    "suspended",
    "superseded",
)
REFERENCE_KINDS = ("category", "unit", "tax_code")
CLASSIFICATIONS = ("manufacturer", "dealer", "service", "other")
NATURES = ("material", "service")
SOURCE_KINDS = ("requisition", "award")
CONSUMER_KINDS = ("rfq", "order")
REVISION_KINDS = (
    "policy",
    "vendor",
    "beneficiary",
    "item",
    "store",
    "requisition",
    "rfq",
    "quote",
    "award",
)


def fraction_col(nullable: bool = False) -> Mapped[Any]:
    return mapped_column(Numeric(10, 8), nullable=nullable)


def money(nullable: bool = False) -> Mapped[Any]:
    return mapped_column(Numeric(18, 2), nullable=nullable)


class _Doc(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The lifecycle columns the shared approval layer reads and writes."""

    __abstract__ = True

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    reference: Mapped[str] = mapped_column(String(60), nullable=False)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1, nullable=False)
    status: Mapped[str] = mapped_column(String(16), server_default="draft", default="draft")
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID | None] = user_fk()
    submitted_by: Mapped[uuid.UUID | None] = user_fk()
    previous_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


# --- P02 policy -----------------------------------------------------------------------------------


class ProcurementPolicy(_Doc):
    """An effective-dated purchasing policy of one project. An active policy is never edited: a
    revision is a new record pointing at it (``previous_id``) and supersedes it on activation."""

    __tablename__ = "procurement_policies"
    __table_args__ = (
        project_fk("procurement_policies"),
        CheckConstraint(sql_in("status", MASTER_STATUSES), name="status"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint("quote_minimum >= 1 AND reminder_days >= 0", name="counts"),
        CheckConstraint(
            "price_tolerance BETWEEN 0 AND 1 AND quantity_tolerance BETWEEN 0 AND 1",
            name="tolerance",
        ),
        CheckConstraint("min_approval >= 0", name="min_approval"),
        CheckConstraint("cardinality(workflow_ids) >= 1", name="workflows"),
        UniqueConstraint("project_id", "reference", name="uq_procurement_policies_reference"),
        # two active policies may never take effect on the same day in one project
        Index(
            "uq_procurement_policies_active_day",
            "project_id",
            "effective_on",
            unique=True,
            postgresql_where="status = 'active'",
        ),
        Index("ix_procurement_policies_effective", "project_id", "status", "effective_on"),
    )

    effective_on: Mapped[date] = mapped_column(Date, nullable=False)
    quote_minimum: Mapped[int] = mapped_column(Integer, nullable=False)
    require_qc: Mapped[bool] = mapped_column(Boolean, nullable=False)
    allow_direct: Mapped[bool] = mapped_column(Boolean, nullable=False)
    allow_non_po: Mapped[bool] = mapped_column(Boolean, nullable=False)
    price_tolerance: Mapped[Decimal] = fraction_col()
    quantity_tolerance: Mapped[Decimal] = fraction_col()
    min_approval: Mapped[Decimal] = money()
    reminder_days: Mapped[int] = mapped_column(Integer, nullable=False)
    workflow_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(Uuid), nullable=False)
    activated_by: Mapped[uuid.UUID | None] = user_fk()
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# --- P03 suppliers and beneficiaries --------------------------------------------------------------


class ProcurementVendorParty(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The organization-wide identity of one supplier, shared by every project that links it."""

    __tablename__ = "procurement_vendor_parties"
    __table_args__ = (
        UniqueConstraint("organization_id", "code_key", name="uq_procurement_vendor_parties_code"),
        Index(
            "uq_procurement_vendor_parties_registration",
            "organization_id",
            "registration_key",
            unique=True,
            postgresql_where="registration_key IS NOT NULL",
        ),
        CheckConstraint("char_length(code_key) >= 1", name="code_key"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    code: Mapped[str] = mapped_column(String(500), nullable=False)
    code_key: Mapped[str] = mapped_column(String(500), nullable=False)
    legal_name: Mapped[str] = mapped_column(String(500), nullable=False)
    name_key: Mapped[str] = mapped_column(String(500), nullable=False)
    tax_registration: Mapped[str | None] = mapped_column(String(500))
    registration_key: Mapped[str | None] = mapped_column(String(500))
    created_by: Mapped[uuid.UUID | None] = user_fk()


class ProcurementVendorAlias(UUIDPrimaryKeyMixin, Base):
    """Normalized names a supplier is known by (its code, legal name and registration), unique
    within the organization, so an invoice alias resolves to exactly one party."""

    __tablename__ = "procurement_vendor_aliases"
    __table_args__ = (
        UniqueConstraint("organization_id", "alias_key", name="uq_procurement_vendor_aliases_key"),
        CheckConstraint("source IN ('code', 'name', 'registration')", name="source"),
        Index("ix_procurement_vendor_aliases_party", "party_id"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    party_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_vendor_parties.id", ondelete="CASCADE"), nullable=False
    )
    alias_key: Mapped[str] = mapped_column(String(500), nullable=False)
    source: Mapped[str] = mapped_column(String(12), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ProcurementVendor(_Doc):
    """One project's link to a supplier party, with the project's own terms and lifecycle. The
    record id is what every other document calls ``vendor_id``."""

    __tablename__ = "procurement_vendors"
    __table_args__ = (
        project_fk("procurement_vendors"),
        CheckConstraint(sql_in("status", MASTER_STATUSES), name="status"),
        CheckConstraint(sql_in("classification", CLASSIFICATIONS), name="classification"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint("payment_days >= 0", name="payment_days"),
        UniqueConstraint("project_id", "reference", name="uq_procurement_vendors_reference"),
        UniqueConstraint("project_id", "party_id", name="uq_procurement_vendors_party"),
        Index("ix_procurement_vendors_list", "project_id", "status", "updated_at", "id"),
    )

    party_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_vendor_parties.id", ondelete="RESTRICT"), nullable=False
    )
    # the identity as this record proposes it; the party is updated when an approval accepts it
    legal_name: Mapped[str] = mapped_column(String(500), nullable=False)
    code: Mapped[str] = mapped_column(String(500), nullable=False)
    tax_registration: Mapped[str | None] = mapped_column(String(500))
    classification: Mapped[str] = mapped_column(String(16), nullable=False)
    contact: Mapped[str] = mapped_column(String(500), nullable=False)
    email: Mapped[str] = mapped_column(String(500), nullable=False)
    phone: Mapped[str] = mapped_column(String(500), nullable=False)
    address: Mapped[str] = mapped_column(String(500), nullable=False)
    payment_days: Mapped[int] = mapped_column(Integer, nullable=False)
    evidence: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default="{}", default=list
    )
    # the currently approved beneficiary (an opaque token); never bank data
    beneficiary_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    activated_by: Mapped[uuid.UUID | None] = user_fk()
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ProcurementBeneficiary(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A proposed bank beneficiary of one project's supplier: submitted, verified by someone
    independent with evidence, then approved by a third person. The account and routing code are
    stored only as ciphertext of the existing field cipher; reads show the masked label."""

    __tablename__ = "procurement_beneficiaries"
    __table_args__ = (
        project_fk("procurement_beneficiaries"),
        CheckConstraint(sql_in("status", BENEFICIARY_STATUSES), name="status"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint(
            "num_nonnulls(account_encrypted, account_key_id, account_fingerprint, account_last4) = 4",
            name="account_sealed",
        ),
        CheckConstraint(
            "num_nonnulls(routing_encrypted, routing_key_id) = 2", name="routing_sealed"
        ),
        CheckConstraint(
            "NOT verified OR (verified_by IS NOT NULL AND verification_evidence_id IS NOT NULL)",
            name="verified",
        ),
        # one open proposal per supplier at a time
        Index(
            "uq_procurement_beneficiaries_open",
            "vendor_id",
            unique=True,
            postgresql_where="status IN ('draft', 'submitted', 'returned')",
        ),
        # at most one approved beneficiary per supplier is kept by the approval applier under the
        # supplier's row lock (the replaced one is superseded in the same transaction)
        Index("ix_procurement_beneficiaries_vendor", "project_id", "vendor_id", "created_at"),
        Index("ix_procurement_beneficiaries_fingerprint", "organization_id", "account_fingerprint"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    vendor_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_vendors.id", ondelete="CASCADE"), nullable=False
    )
    reference: Mapped[str] = mapped_column(String(60), nullable=False)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1, nullable=False)
    status: Mapped[str] = mapped_column(String(16), server_default="draft", default="draft")
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID | None] = user_fk()
    submitted_by: Mapped[uuid.UUID | None] = user_fk()
    holder: Mapped[str] = mapped_column(String(500), nullable=False)
    bank_name: Mapped[str] = mapped_column(String(500), nullable=False)
    account_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    account_key_id: Mapped[int | None] = mapped_column(SmallInteger)
    account_fingerprint: Mapped[str | None] = mapped_column(String(64))
    account_last4: Mapped[str | None] = mapped_column(String(4))
    routing_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    routing_key_id: Mapped[int | None] = mapped_column(SmallInteger)
    proof_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    replaces_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("procurement_beneficiaries.id", ondelete="RESTRICT")
    )
    reason: Mapped[str] = mapped_column(String(1000), nullable=False)
    verified: Mapped[bool] = mapped_column(Boolean, server_default="false", default=False)
    verified_by: Mapped[uuid.UUID | None] = user_fk()
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verification_evidence_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    approved_by: Mapped[uuid.UUID | None] = user_fk()
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# --- P02/P04 reference data -----------------------------------------------------------------------


class ProcurementReference(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A category, unit or tax code of one project. Its current values are a cache of the newest
    version; history lives in ``procurement_reference_versions`` and is never rewritten."""

    __tablename__ = "procurement_references"
    __table_args__ = (
        project_fk("procurement_references"),
        CheckConstraint(sql_in("kind", REFERENCE_KINDS), name="kind"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint("rate IS NULL OR rate BETWEEN 0 AND 1", name="rate"),
        CheckConstraint("kind <> 'tax_code' OR rate IS NOT NULL", name="tax_rate"),
        UniqueConstraint("project_id", "kind", "code_key", name="uq_procurement_references_code"),
        Index("ix_procurement_references_list", "project_id", "kind", "created_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    kind: Mapped[str] = mapped_column(String(12), nullable=False)
    code: Mapped[str] = mapped_column(String(500), nullable=False)
    code_key: Mapped[str] = mapped_column(String(500), nullable=False)
    label: Mapped[str] = mapped_column(String(500), nullable=False)
    external_reference: Mapped[str | None] = mapped_column(String(500))
    rate: Mapped[Decimal | None] = fraction_col(nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, server_default="true", default=True)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1, nullable=False)
    created_by: Mapped[uuid.UUID | None] = user_fk()


class ProcurementReferenceVersion(UUIDPrimaryKeyMixin, Base):
    """Append-only: each version of a reference value, effective from a project-local date. A
    document dated ``d`` uses the newest version effective on ``d``; later versions never change
    the tax of an earlier document."""

    __tablename__ = "procurement_reference_versions"
    __table_args__ = (
        project_fk("procurement_reference_versions"),
        UniqueConstraint(
            "reference_id", "version", name="uq_procurement_reference_versions_version"
        ),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint("rate IS NULL OR rate BETWEEN 0 AND 1", name="rate"),
        Index(
            "ix_procurement_reference_versions_dated", "reference_id", "effective_from", "version"
        ),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    reference_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_references.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    code: Mapped[str] = mapped_column(String(500), nullable=False)
    label: Mapped[str] = mapped_column(String(500), nullable=False)
    external_reference: Mapped[str | None] = mapped_column(String(500))
    rate: Mapped[Decimal | None] = fraction_col(nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(1000))
    actor_id: Mapped[uuid.UUID | None] = user_fk()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


# --- P04 catalogue and stores ---------------------------------------------------------------------


class ProcurementItem(_Doc):
    __tablename__ = "procurement_items"
    __table_args__ = (
        project_fk("procurement_items"),
        CheckConstraint(sql_in("status", MASTER_STATUSES), name="status"),
        CheckConstraint(sql_in("nature", NATURES), name="nature"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint("reorder_level >= 0", name="reorder_level"),
        UniqueConstraint("project_id", "reference", name="uq_procurement_items_reference"),
        UniqueConstraint("project_id", "code_key", name="uq_procurement_items_code"),
        Index("ix_procurement_items_list", "project_id", "status", "updated_at", "id"),
    )

    code: Mapped[str] = mapped_column(String(500), nullable=False)
    code_key: Mapped[str] = mapped_column(String(500), nullable=False)
    name: Mapped[str] = mapped_column(String(500), nullable=False)
    nature: Mapped[str] = mapped_column(String(10), nullable=False)
    category_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_references.id", ondelete="RESTRICT"), nullable=False
    )
    unit: Mapped[str] = mapped_column(String(500), nullable=False)
    unit_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_references.id", ondelete="RESTRICT"), nullable=False
    )
    specification: Mapped[str] = mapped_column(String(500), nullable=False)
    reorder_level: Mapped[Decimal] = qty_col()
    inspection_required: Mapped[bool] = mapped_column(Boolean, nullable=False)
    tax_code: Mapped[str | None] = mapped_column(String(500))
    tax_code_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("procurement_references.id", ondelete="RESTRICT")
    )
    activated_by: Mapped[uuid.UUID | None] = user_fk()


class ProcurementStore(_Doc):
    __tablename__ = "procurement_stores"
    __table_args__ = (
        project_fk("procurement_stores"),
        CheckConstraint(sql_in("status", MASTER_STATUSES), name="status"),
        CheckConstraint("version >= 1", name="version"),
        UniqueConstraint("project_id", "reference", name="uq_procurement_stores_reference"),
        UniqueConstraint("project_id", "code_key", name="uq_procurement_stores_code"),
        Index("ix_procurement_stores_list", "project_id", "status", "updated_at", "id"),
    )

    code: Mapped[str] = mapped_column(String(500), nullable=False)
    code_key: Mapped[str] = mapped_column(String(500), nullable=False)
    name: Mapped[str] = mapped_column(String(500), nullable=False)
    location: Mapped[str] = mapped_column(String(500), nullable=False)
    custodian_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    activated_by: Mapped[uuid.UUID | None] = user_fk()


# --- P05/P06 requisitions -------------------------------------------------------------------------


class ProcurementRequisition(_Doc):
    __tablename__ = "procurement_requisitions"
    __table_args__ = (
        project_fk("procurement_requisitions"),
        CheckConstraint(sql_in("status", REQUISITION_STATUSES), name="status"),
        CheckConstraint("priority IN ('normal', 'urgent')", name="priority"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint("estimated_total >= 0", name="total"),
        UniqueConstraint("project_id", "reference", name="uq_procurement_requisitions_reference"),
        Index("ix_procurement_requisitions_list", "project_id", "status", "requested_on", "id"),
    )

    requested_on: Mapped[date] = mapped_column(Date, nullable=False)
    priority: Mapped[str] = mapped_column(String(8), nullable=False)
    justification: Mapped[str] = mapped_column(String(1000), nullable=False)
    documents: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default="{}", default=list
    )
    estimated_total: Mapped[Decimal] = zero_money()
    department_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default="{}", default=list
    )
    closed_reason: Mapped[str | None] = mapped_column(String(1000))


class ProcurementRequisitionLine(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One need. ``reserved`` is what RFQ invitations and direct orders hold of the approved
    quantity (maintained under the line's row lock with the reservation ledger)."""

    __tablename__ = "procurement_requisition_lines"
    __table_args__ = (
        project_fk("procurement_requisition_lines"),
        UniqueConstraint("requisition_id", "line_key", name="uq_procurement_requisition_lines_key"),
        CheckConstraint("quantity > 0", name="quantity"),
        CheckConstraint("estimated_rate >= 0 AND amount >= 0", name="money"),
        CheckConstraint("reserved >= 0 AND reserved <= quantity", name="reserved"),
        CheckConstraint("converted >= 0 AND converted <= amount", name="converted"),
        Index("ix_procurement_requisition_lines_item", "project_id", "item_id"),
        Index(
            "ix_procurement_requisition_lines_budget",
            "project_id",
            "budget_line_key",
            "budget_month",
        ),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    requisition_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_requisitions.id", ondelete="CASCADE"), nullable=False
    )
    line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_items.id", ondelete="RESTRICT"), nullable=False
    )
    item_version: Mapped[int] = mapped_column(Integer, nullable=False)
    quantity: Mapped[Decimal] = qty_col()
    estimated_rate: Mapped[Decimal] = rate_col()
    amount: Mapped[Decimal] = money()
    needed_on: Mapped[date] = mapped_column(Date, nullable=False)
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("procurement_stores.id", ondelete="RESTRICT")
    )
    specification: Mapped[str] = mapped_column(String(500), nullable=False)
    department_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    cost_code_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    cost_center_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    budget_plan_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    budget_line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    budget_month: Mapped[date] = mapped_column(Date, nullable=False)  # first day of the month
    wbs_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    boq_line_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reserved: Mapped[Decimal] = mapped_column(
        Numeric(15, 3), server_default="0", default=Decimal(0), nullable=False
    )
    # earmark amount already converted into order commitment (never above the line amount)
    converted: Mapped[Decimal] = zero_money()


class ProcurementSourceReservation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Who holds how much of an approved source line: an RFQ invitation or an order line holding a
    requisition line, or an order line holding an award line. One row per consumer line; a new
    reservation by the same consumer line replaces its quantity."""

    __tablename__ = "procurement_source_reservations"
    __table_args__ = (
        project_fk("procurement_source_reservations"),
        CheckConstraint(sql_in("source_kind", SOURCE_KINDS), name="source_kind"),
        CheckConstraint(sql_in("consumer_kind", CONSUMER_KINDS), name="consumer_kind"),
        CheckConstraint("quantity > 0", name="quantity"),
        UniqueConstraint(
            "source_kind",
            "source_id",
            "line_key",
            "consumer_kind",
            "consumer_id",
            "consumer_line_key",
            name="uq_procurement_source_reservations_consumer",
        ),
        Index("ix_procurement_source_reservations_source", "project_id", "source_id", "line_key"),
        Index("ix_procurement_source_reservations_consumer", "project_id", "consumer_id"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    source_kind: Mapped[str] = mapped_column(String(12), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    consumer_kind: Mapped[str] = mapped_column(String(8), nullable=False)
    consumer_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    consumer_line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    quantity: Mapped[Decimal] = qty_col()


# --- P07 RFQs -------------------------------------------------------------------------------------


class ProcurementRfq(_Doc):
    __tablename__ = "procurement_rfqs"
    __table_args__ = (
        project_fk("procurement_rfqs"),
        CheckConstraint(sql_in("status", RFQ_STATUSES), name="status"),
        CheckConstraint("version >= 1", name="version"),
        UniqueConstraint("project_id", "reference", name="uq_procurement_rfqs_reference"),
        Index("ix_procurement_rfqs_list", "project_id", "status", "closes_at", "id"),
    )

    issued_on: Mapped[date] = mapped_column(Date, nullable=False)
    closes_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    terms: Mapped[str] = mapped_column(String(500), nullable=False)
    documents: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default="{}", default=list
    )
    department_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default="{}", default=list
    )
    # the scope is locked when the RFQ is issued; bids are opened when it is closed
    issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    issued_by: Mapped[uuid.UUID | None] = user_fk()
    issued_version: Mapped[int | None] = mapped_column(Integer)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_by: Mapped[uuid.UUID | None] = user_fk()


class ProcurementRfqSupplier(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "procurement_rfq_suppliers"
    __table_args__ = (
        project_fk("procurement_rfq_suppliers"),
        UniqueConstraint("rfq_id", "vendor_id", name="uq_procurement_rfq_suppliers_vendor"),
        Index("ix_procurement_rfq_suppliers_vendor", "project_id", "vendor_id"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    rfq_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_rfqs.id", ondelete="CASCADE"), nullable=False
    )
    vendor_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_vendors.id", ondelete="RESTRICT"), nullable=False
    )
    vendor_version: Mapped[int] = mapped_column(Integer, nullable=False)


class ProcurementRfqLine(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """An invitation: a quantity of one approved requisition line put out to tender."""

    __tablename__ = "procurement_rfq_lines"
    __table_args__ = (
        project_fk("procurement_rfq_lines"),
        UniqueConstraint("rfq_id", "line_key", name="uq_procurement_rfq_lines_key"),
        UniqueConstraint(
            "rfq_id", "requisition_id", "requisition_line_key", name="uq_procurement_rfq_lines_need"
        ),
        CheckConstraint("quantity > 0", name="quantity"),
        Index(
            "ix_procurement_rfq_lines_need", "project_id", "requisition_id", "requisition_line_key"
        ),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    rfq_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_rfqs.id", ondelete="CASCADE"), nullable=False
    )
    line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    requisition_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_requisitions.id", ondelete="RESTRICT"), nullable=False
    )
    requisition_version: Mapped[int] = mapped_column(Integer, nullable=False)
    requisition_line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_items.id", ondelete="RESTRICT"), nullable=False
    )
    quantity: Mapped[Decimal] = qty_col()
    needed_on: Mapped[date] = mapped_column(Date, nullable=False)
    department_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    store_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


# --- P08 quotes -----------------------------------------------------------------------------------


class ProcurementQuote(_Doc):
    __tablename__ = "procurement_quotes"
    __table_args__ = (
        project_fk("procurement_quotes"),
        CheckConstraint(sql_in("status", QUOTE_STATUSES), name="status"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint("valid_until >= quoted_on", name="validity"),
        CheckConstraint("base >= 0 AND tax >= 0 AND charges >= 0 AND gross >= 0", name="money"),
        UniqueConstraint("project_id", "reference", name="uq_procurement_quotes_reference"),
        # one live quote per invited supplier and RFQ
        Index(
            "uq_procurement_quotes_live",
            "rfq_id",
            "vendor_id",
            unique=True,
            postgresql_where="status NOT IN ('cancelled', 'rejected', 'expired')",
        ),
        Index("ix_procurement_quotes_rfq", "project_id", "rfq_id", "status"),
        Index("ix_procurement_quotes_expiry", "project_id", "status", "valid_until"),
    )

    rfq_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_rfqs.id", ondelete="RESTRICT"), nullable=False
    )
    rfq_version: Mapped[int] = mapped_column(Integer, nullable=False)
    vendor_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_vendors.id", ondelete="RESTRICT"), nullable=False
    )
    vendor_reference: Mapped[str] = mapped_column(String(500), nullable=False)
    quoted_on: Mapped[date] = mapped_column(Date, nullable=False)
    valid_until: Mapped[date] = mapped_column(Date, nullable=False)
    payment_terms: Mapped[str] = mapped_column(String(500), nullable=False)
    documents: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default="{}", default=list
    )
    base: Mapped[Decimal] = zero_money()
    tax: Mapped[Decimal] = zero_money()
    charges: Mapped[Decimal] = zero_money()
    gross: Mapped[Decimal] = zero_money()
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ProcurementQuoteLine(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "procurement_quote_lines"
    __table_args__ = (
        project_fk("procurement_quote_lines"),
        UniqueConstraint("quote_id", "line_key", name="uq_procurement_quote_lines_key"),
        UniqueConstraint(
            "quote_id", "invitation_key", name="uq_procurement_quote_lines_invitation"
        ),
        CheckConstraint("quantity > 0", name="quantity"),
        CheckConstraint(
            "unit_rate >= 0 AND discount >= 0 AND freight >= 0 AND other >= 0 AND base >= 0"
            " AND tax >= 0 AND charges >= 0 AND gross >= 0",
            name="money",
        ),
        CheckConstraint("tax_rate BETWEEN 0 AND 1", name="tax_rate"),
        Index("ix_procurement_quote_lines_invitation", "project_id", "rfq_id", "invitation_key"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    quote_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_quotes.id", ondelete="CASCADE"), nullable=False
    )
    rfq_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    invitation_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    quantity: Mapped[Decimal] = qty_col()
    unit_rate: Mapped[Decimal] = rate_col()
    discount: Mapped[Decimal] = money()
    tax_code: Mapped[str | None] = mapped_column(String(500))
    tax_rate: Mapped[Decimal] = fraction_col()
    freight: Mapped[Decimal] = money()
    other: Mapped[Decimal] = money()
    base: Mapped[Decimal] = money()
    tax: Mapped[Decimal] = money()
    charges: Mapped[Decimal] = money()
    gross: Mapped[Decimal] = money()
    delivery_on: Mapped[date] = mapped_column(Date, nullable=False)
    warranty: Mapped[str | None] = mapped_column(String(500))


# --- P09 awards -----------------------------------------------------------------------------------


class ProcurementAward(_Doc):
    __tablename__ = "procurement_awards"
    __table_args__ = (
        project_fk("procurement_awards"),
        CheckConstraint(sql_in("status", AWARD_STATUSES), name="status"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint("total >= 0", name="total"),
        UniqueConstraint("project_id", "reference", name="uq_procurement_awards_reference"),
        Index("ix_procurement_awards_rfq", "project_id", "rfq_id", "status"),
    )

    rfq_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_rfqs.id", ondelete="RESTRICT"), nullable=False
    )
    rfq_version: Mapped[int] = mapped_column(Integer, nullable=False)
    selection_reason: Mapped[str] = mapped_column(String(1000), nullable=False)
    waiver_reason: Mapped[str | None] = mapped_column(String(1000))
    total: Mapped[Decimal] = zero_money()
    department_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default="{}", default=list
    )


class ProcurementAwardLine(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One awarded share of one quoted line. ``reserved`` is what order lines hold of it."""

    __tablename__ = "procurement_award_lines"
    __table_args__ = (
        project_fk("procurement_award_lines"),
        UniqueConstraint("award_id", "line_key", name="uq_procurement_award_lines_key"),
        UniqueConstraint("award_id", "quote_line_id", name="uq_procurement_award_lines_offer"),
        CheckConstraint("quantity > 0", name="quantity"),
        CheckConstraint("reserved >= 0 AND reserved <= quantity", name="reserved"),
        CheckConstraint(
            "unit_rate >= 0 AND base >= 0 AND tax >= 0 AND charges >= 0"
            " AND amount = base + tax + charges",
            name="money",
        ),
        Index("ix_procurement_award_lines_invitation", "project_id", "rfq_id", "invitation_key"),
        Index("ix_procurement_award_lines_offer", "project_id", "quote_line_id"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    award_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_awards.id", ondelete="CASCADE"), nullable=False
    )
    rfq_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    quote_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_quotes.id", ondelete="RESTRICT"), nullable=False
    )
    quote_version: Mapped[int] = mapped_column(Integer, nullable=False)
    quote_line_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_quote_lines.id", ondelete="RESTRICT"), nullable=False
    )
    quote_line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    invitation_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    vendor_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    requisition_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    requisition_line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    quantity: Mapped[Decimal] = qty_col()
    unit_rate: Mapped[Decimal] = rate_col()
    tax_rate: Mapped[Decimal] = fraction_col()
    # the quoted line's money for this share (discount and charges pro rata, each rounded half-up)
    base: Mapped[Decimal] = money()
    tax: Mapped[Decimal] = money()
    charges: Mapped[Decimal] = money()
    amount: Mapped[Decimal] = money()  # landed gross = base + tax + charges
    delivery_on: Mapped[date] = mapped_column(Date, nullable=False)
    reserved: Mapped[Decimal] = mapped_column(
        Numeric(15, 3), server_default="0", default=Decimal(0), nullable=False
    )


# --- immutable history ----------------------------------------------------------------------------


class ProcurementSourcingRevision(UUIDPrimaryKeyMixin, Base):
    """Append-only: the exact data of each saved version of a sourcing document, so an issued RFQ,
    an approved award or an old supplier record can always be shown as it was."""

    __tablename__ = "procurement_sourcing_revisions"
    __table_args__ = (
        project_fk("procurement_sourcing_revisions"),
        CheckConstraint(sql_in("kind", REVISION_KINDS), name="kind"),
        UniqueConstraint(
            "record_id", "version", "event", name="uq_procurement_sourcing_revisions_version"
        ),
        Index("ix_procurement_sourcing_revisions_record", "project_id", "record_id", "version"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    record_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    event: Mapped[str] = mapped_column(String(16), nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(1000))
    actor_id: Mapped[uuid.UUID | None] = user_fk()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


__all__ = [
    "ProcurementAward",
    "ProcurementAwardLine",
    "ProcurementBeneficiary",
    "ProcurementItem",
    "ProcurementPolicy",
    "ProcurementQuote",
    "ProcurementQuoteLine",
    "ProcurementReference",
    "ProcurementReferenceVersion",
    "ProcurementRequisition",
    "ProcurementRequisitionLine",
    "ProcurementRfq",
    "ProcurementRfqLine",
    "ProcurementRfqSupplier",
    "ProcurementSourceReservation",
    "ProcurementSourcingRevision",
    "ProcurementStore",
    "ProcurementVendor",
    "ProcurementVendorAlias",
    "ProcurementVendorParty",
]
