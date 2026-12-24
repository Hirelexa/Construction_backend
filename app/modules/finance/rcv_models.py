"""Collections tables (Bonsai SP-CF v1): payment rules, billing batches, payment evidence,
follow-ups, customer loans and refund requests.

They sit beside the legacy finance tables and never replace them: an invoice stays the receivable, a
payment stays the receipt. Every parent link carries the organization (and the project where a
record must stay inside one), so a foreign id can never be joined in.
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

MAPPING_TRIGGERS = ("on_booking", "on_agreement", "on_registration", "on_date", "on_stage")
SCOPE_KINDS = ("project", "tower", "unit")
CERT_POLICIES = ("required", "contract_only")
BATCH_STATES = (
    "draft",
    "submitted",
    "returned",
    "approved",
    "issuing",
    "partial",
    "issued",
    "failed",
    "rejected",
)
VERIFICATIONS = ("submitted", "verified", "returned", "rejected")
SETTLEMENTS = ("pending", "cleared", "failed", "bounced", "reversed")
FOLLOWUP_STATES = ("open", "snoozed", "disputed", "resolved")
LOAN_STATES = (
    "applied",
    "review",
    "sanctioned",
    "documentation",
    "requested",
    "processing",
    "partial",
    "disbursed",
    "rejected",
    "closed",
)
DISBURSEMENT_STATES = ("requested", "processing", "partial", "received", "rejected")
REFUND_STATES = ("requested", "approved", "rejected", "settled", "reconciled")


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


def _booking_fk(table: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["booking_id", "project_id", "organization_id"],
        ["bookings.id", "bookings.project_id", "bookings.organization_id"],
        ondelete="RESTRICT",
        name=f"fk_{table}_booking_id_bookings",
    )


def _money() -> Mapped[Decimal]:
    return mapped_column(Numeric(16, 2))


class PaymentPlanVersion(UUIDPrimaryKeyMixin, Base):
    """A payment plan's terms at one version. The plan itself carries no version, so a version is
    taken the first time its exact terms are looked up and a new one whenever they change."""

    __tablename__ = "payment_plan_versions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["plan_id", "organization_id"],
            ["payment_plans.id", "payment_plans.organization_id"],
            ondelete="CASCADE",
            name="fk_payment_plan_versions_plan_id_payment_plans",
        ),
        UniqueConstraint("plan_id", "version", name="uq_payment_plan_versions_version"),
        UniqueConstraint("plan_id", "source_digest", name="uq_payment_plan_versions_digest"),
        CheckConstraint("version >= 1 AND char_length(source_digest) = 64", name="valid"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer)
    source_digest: Mapped[str] = mapped_column(String(64))
    terms: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class PaymentMilestoneMapping(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Which part of the project (and which certificate, if one is needed) releases a payment-plan
    stage. Tied to the plan version it was written against."""

    __tablename__ = "payment_milestone_mappings"
    __table_args__ = (
        _project_fk("payment_milestone_mappings"),
        ForeignKeyConstraint(
            ["payment_plan_id", "organization_id"],
            ["payment_plans.id", "payment_plans.organization_id"],
            name="fk_payment_milestone_mappings_payment_plan_id_payment_plans",
        ),
        ForeignKeyConstraint(
            ["tower_id", "organization_id"],
            ["towers.id", "towers.organization_id"],
            name="fk_payment_milestone_mappings_tower_id_towers",
        ),
        UniqueConstraint(
            "id", "organization_id", name="uq_payment_milestone_mappings_id_organization_id"
        ),
        CheckConstraint(f"trigger IN ({_sql(MAPPING_TRIGGERS)})", name="trigger"),
        CheckConstraint(f"scope_kind IN ({_sql(SCOPE_KINDS)})", name="scope_kind"),
        CheckConstraint(f"certificate_policy IN ({_sql(CERT_POLICIES)})", name="policy"),
        CheckConstraint("sequence BETWEEN 1 AND 30", name="sequence"),
        CheckConstraint("offset_days BETWEEN 0 AND 365", name="offset_days"),
        CheckConstraint("percentage > 0 AND percentage <= 100", name="percentage"),
        CheckConstraint("version >= 1 AND plan_version >= 1", name="versions"),
        CheckConstraint(
            "(scope_kind = 'project' AND tower_id IS NULL AND unit_id IS NULL)"
            " OR (scope_kind = 'tower' AND tower_id IS NOT NULL AND unit_id IS NULL)"
            " OR (scope_kind = 'unit' AND unit_id IS NOT NULL)",
            name="scope_shape",
        ),
        Index(
            "uq_payment_milestone_mappings_slot",
            "payment_plan_id",
            "plan_version",
            "sequence",
            text("coalesce(tower_id, '00000000-0000-0000-0000-000000000000'::uuid)"),
            text("coalesce(unit_id, '00000000-0000-0000-0000-000000000000'::uuid)"),
            unique=True,
        ),
        Index("ix_payment_milestone_mappings_project", "project_id", "payment_plan_id", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    payment_plan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    plan_version: Mapped[int] = mapped_column(Integer)
    sequence: Mapped[int] = mapped_column(SmallInteger)
    trigger: Mapped[str] = mapped_column(String(20))
    scope_kind: Mapped[str] = mapped_column(String(10))
    tower_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    unit_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    offset_days: Mapped[int] = mapped_column(SmallInteger)
    certificate_policy: Mapped[str] = mapped_column(String(15))
    wbs_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    milestone_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    percentage: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    # What must be certified before the rule releases its stage: as_certified (a rule written before
    # conditions existed), unit_certified, tower_certified (the tower's own milestone) or
    # all_units_certified (every unit of the scope with the milestone's code). A unit's milestone
    # alone never releases a whole tower.
    release_condition: Mapped[str] = mapped_column(
        String(20), server_default="as_certified", default="as_certified"
    )


class BillingCertificate(UUIDPrimaryKeyMixin, Base):
    """A certified construction stage: the evidence that a stage is eligible for billing. A
    re-certification is a new version, never an edit. Written when a milestone is approved."""

    __tablename__ = "billing_certificates"
    __table_args__ = (
        _project_fk("billing_certificates"),
        UniqueConstraint("id", "organization_id", name="uq_billing_certificates_id_org"),
        UniqueConstraint("subject_key", "version", name="uq_billing_certificates_subject_version"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint("status IN ('certified', 'revoked')", name="status"),
        CheckConstraint(f"scope_kind IN ({_sql(SCOPE_KINDS)})", name="scope_kind"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    subject_key: Mapped[str] = mapped_column(
        String(80)
    )  # what is certified: the milestone it comes from
    version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(10), server_default="certified", default="certified")
    milestone_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    wbs_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    scope_kind: Mapped[str] = mapped_column(String(10))
    tower_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    unit_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    certified_on: Mapped[date] = mapped_column(Date)
    certified_by: Mapped[uuid.UUID | None] = _user()
    reference: Mapped[str | None] = mapped_column(String(80))
    evidence_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reason: Mapped[str | None] = mapped_column(String(300))  # why this version revises or revokes
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class BillingAdjustment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A proposed correction of an invoice raised against a certificate that was later revised or
    revoked. The invoice is never edited or deleted: a person with the finance authority reviews the
    proposal and corrects it through the existing invoice and credit processes."""

    __tablename__ = "billing_adjustments"
    __table_args__ = (
        _project_fk("billing_adjustments"),
        ForeignKeyConstraint(
            ["invoice_id", "organization_id"],
            ["invoices.id", "invoices.organization_id"],
            ondelete="RESTRICT",
            name="fk_billing_adjustments_invoice_id_invoices",
        ),
        UniqueConstraint("invoice_id", "certificate_version", name="uq_billing_adjustments_once"),
        CheckConstraint("status IN ('proposed', 'applied', 'dismissed')", name="status"),
        CheckConstraint("amount > 0 AND version >= 1", name="valid"),
        Index("ix_billing_adjustments_project", "project_id", "status", "created_at"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    certificate_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    certificate_version: Mapped[int] = mapped_column(Integer)  # the revising/revoking version
    invoice_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    amount: Mapped[Decimal] = _money()  # the taxable amount that was over-billed
    reason: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(10), server_default="proposed", default="proposed")
    decided_by: Mapped[uuid.UUID | None] = _user()
    decision_note: Mapped[str | None] = mapped_column(String(300))


class BillingObligation(UUIDPrimaryKeyMixin, Base):
    """The stable identity of one amount owed: a booking's accepted schedule component. Several
    invoices may belong to it over time (each a numbered tranche); the net of the live ones is what
    has been billed."""

    __tablename__ = "billing_obligations"
    __table_args__ = (
        _booking_fk("billing_obligations"),
        UniqueConstraint("id", "organization_id", name="uq_billing_obligations_id_org"),
        UniqueConstraint("booking_id", "component", name="uq_billing_obligations_component"),
        CheckConstraint("tranches >= 0", name="tranches"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    booking_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    component: Mapped[str] = mapped_column(
        String(40)
    )  # the stage sequence of the booking's schedule
    tranches: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class BillingObligationInvoice(UUIDPrimaryKeyMixin, Base):
    """One tranche: the invoice raised for an obligation and the certificate that released it."""

    __tablename__ = "billing_obligation_invoices"
    __table_args__ = (
        ForeignKeyConstraint(
            ["obligation_id", "organization_id"],
            ["billing_obligations.id", "billing_obligations.organization_id"],
            ondelete="RESTRICT",
            name="fk_billing_obligation_invoices_obligation_id",
        ),
        ForeignKeyConstraint(
            ["invoice_id", "organization_id"],
            ["invoices.id", "invoices.organization_id"],
            ondelete="RESTRICT",
            name="fk_billing_obligation_invoices_invoice_id_invoices",
        ),
        UniqueConstraint("obligation_id", "tranche", name="uq_billing_obligation_invoices_tranche"),
        UniqueConstraint("invoice_id", name="uq_billing_obligation_invoices_invoice"),
        CheckConstraint("tranche >= 1 AND amount > 0", name="valid"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    obligation_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    tranche: Mapped[int] = mapped_column(Integer)
    invoice_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    amount: Mapped[Decimal] = _money()
    batch_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    certificate_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    certificate_version: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class BillingPreview(UUIDPrimaryKeyMixin, Base):
    """What a certificate would bill, worked out without any side effect, and frozen with a digest
    of every input so a stale preview cannot be turned into a batch."""

    __tablename__ = "billing_previews"
    __table_args__ = (
        _project_fk("billing_previews"),
        UniqueConstraint("id", "organization_id", name="uq_billing_previews_id_org"),
        CheckConstraint("char_length(source_digest) = 64", name="source_digest"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    certificate_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    certificate_version: Mapped[int] = mapped_column(Integer)
    scope: Mapped[dict[str, Any]] = mapped_column(JSONB)
    source_digest: Mapped[str] = mapped_column(String(64))
    currency: Mapped[str] = mapped_column(String(3))
    lines: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    exclusions: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    total: Mapped[Decimal] = _money()
    created_by: Mapped[uuid.UUID | None] = _user()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class BillingBatch(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "billing_batches"
    __table_args__ = (
        _project_fk("billing_batches"),
        ForeignKeyConstraint(
            ["preview_id", "organization_id"],
            ["billing_previews.id", "billing_previews.organization_id"],
            name="fk_billing_batches_preview_id_billing_previews",
        ),
        UniqueConstraint("id", "organization_id", name="uq_billing_batches_id_org"),
        # A preview becomes one batch, however many times it is sent.
        UniqueConstraint("preview_id", name="uq_billing_batches_preview"),
        CheckConstraint(f"status IN ({_sql(BATCH_STATES)})", name="status"),
        CheckConstraint("version >= 1", name="version"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    preview_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_digest: Mapped[str] = mapped_column(String(64))
    currency: Mapped[str] = mapped_column(String(3))
    lines: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    exclusions: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    total: Mapped[Decimal] = _money()
    status: Mapped[str] = mapped_column(String(10), server_default="draft", default="draft")
    approval_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID | None] = _user()
    submitted_by: Mapped[uuid.UUID | None] = _user()


class PaymentSubmission(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Evidence that money was paid: the proof, who verified it, and when the bank confirmed it. It
    is not the receipt. Verifying records the receipt once through the existing payment service."""

    __tablename__ = "payment_submissions"
    __table_args__ = (
        _project_fk("payment_submissions"),
        _booking_fk("payment_submissions"),
        ForeignKeyConstraint(
            ["payment_id", "organization_id"],
            ["payments.id", "payments.organization_id"],
            name="fk_payment_submissions_payment_id_payments",
        ),
        UniqueConstraint("id", "organization_id", name="uq_payment_submissions_id_org"),
        CheckConstraint(f"verification IN ({_sql(VERIFICATIONS)})", name="verification"),
        CheckConstraint(f"settlement IN ({_sql(SETTLEMENTS)})", name="settlement"),
        CheckConstraint("amount > 0 AND version >= 1", name="valid"),
        # The database, not a lookup, refuses the same proof or the same payment twice.
        Index(
            "uq_payment_submissions_proof",
            "organization_id",
            "proof_id",
            unique=True,
            postgresql_where=text("proof_id IS NOT NULL"),
        ),
        Index(
            "uq_payment_submissions_reference",
            "project_id",
            "mode",
            "reference",
            "amount",
            unique=True,
            postgresql_where=text(
                "reference IS NOT NULL AND verification IN ('submitted', 'verified')"
            ),
        ),
        Index(
            "uq_payment_submissions_payment",
            "payment_id",
            unique=True,
            postgresql_where=text("payment_id IS NOT NULL"),
        ),
        Index("ix_payment_submissions_project", "project_id", "created_at", "id"),
        # One bank line clears one receipt.
        Index(
            "uq_payment_submissions_bank_line",
            "bank_transaction_id",
            unique=True,
            postgresql_where=text("bank_transaction_id IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    booking_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    currency: Mapped[str] = mapped_column(String(3))
    amount: Mapped[Decimal] = _money()
    payer_name: Mapped[str | None] = mapped_column(String(200))
    mode: Mapped[str | None] = mapped_column(String(15))
    reference: Mapped[str | None] = mapped_column(String(100))
    instrument_date: Mapped[date | None] = mapped_column(Date)
    received_on: Mapped[date | None] = mapped_column(Date)
    drawee_bank: Mapped[str | None] = mapped_column(String(100))
    bank_account_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    note: Mapped[str | None] = mapped_column(String(300))
    allocations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'"))
    auto_allocate: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    proof_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    payment_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    bank_evidence_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    bank_transaction_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    verification: Mapped[str] = mapped_column(String(10), server_default="submitted")
    settlement: Mapped[str] = mapped_column(String(10), server_default="pending")
    created_by: Mapped[uuid.UUID | None] = _user()
    verified_by: Mapped[uuid.UUID | None] = _user()
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CollectionFollowup(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "collection_followups"
    __table_args__ = (
        _project_fk("collection_followups"),
        ForeignKeyConstraint(
            ["invoice_id", "organization_id"],
            ["invoices.id", "invoices.organization_id"],
            name="fk_collection_followups_invoice_id_invoices",
        ),
        CheckConstraint(f"status IN ({_sql(FOLLOWUP_STATES)})", name="status"),
        CheckConstraint("version >= 1", name="version"),
        # One live follow-up per invoice: a second is the same conversation.
        Index(
            "uq_collection_followups_live",
            "invoice_id",
            unique=True,
            postgresql_where=text("status <> 'resolved'"),
        ),
        Index("ix_collection_followups_project", "project_id", "next_on", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    invoice_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"))
    promise_on: Mapped[date | None] = mapped_column(Date)
    next_on: Mapped[date] = mapped_column(Date)
    reason: Mapped[str] = mapped_column(String(2000))
    status: Mapped[str] = mapped_column(String(10), server_default="open", default="open")
    escalated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID | None] = _user()


class CustomerLoan(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A buyer's home loan. A sanction is a promise and a disbursement request is a request: neither
    is a receipt until the money is recorded as a payment."""

    __tablename__ = "customer_loans"
    __table_args__ = (
        _project_fk("customer_loans"),
        _booking_fk("customer_loans"),
        UniqueConstraint("id", "organization_id", name="uq_customer_loans_id_org"),
        CheckConstraint(f"status IN ({_sql(LOAN_STATES)})", name="status"),
        CheckConstraint("sanction_amount IS NULL OR sanction_amount > 0", name="sanction"),
        CheckConstraint("version >= 1", name="version"),
        Index("ix_customer_loans_booking", "booking_id", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    booking_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    bank: Mapped[str] = mapped_column(String(160))
    currency: Mapped[str] = mapped_column(String(3))
    application_reference: Mapped[str] = mapped_column(String(2000))
    sanction_amount: Mapped[Decimal | None] = mapped_column(Numeric(16, 2))
    sanction_on: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(15), server_default="applied", default="applied")
    created_by: Mapped[uuid.UUID | None] = _user()


class LoanDisbursement(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "loan_disbursements"
    __table_args__ = (
        _project_fk("loan_disbursements"),
        ForeignKeyConstraint(
            ["loan_id", "organization_id"],
            ["customer_loans.id", "customer_loans.organization_id"],
            ondelete="CASCADE",
            name="fk_loan_disbursements_loan_id_customer_loans",
        ),
        ForeignKeyConstraint(
            ["payment_id", "organization_id"],
            ["payments.id", "payments.organization_id"],
            name="fk_loan_disbursements_payment_id_payments",
        ),
        CheckConstraint(f"status IN ({_sql(DISBURSEMENT_STATES)})", name="status"),
        CheckConstraint("amount > 0 AND version >= 1", name="valid"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    loan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    amount: Mapped[Decimal] = _money()
    expected_on: Mapped[date] = mapped_column(Date)
    splits: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    evidence_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    payment_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(10), server_default="requested", default="requested")
    created_by: Mapped[uuid.UUID | None] = _user()


class RefundRequest(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Money owed back after a cancellation. A separate outflow with its own approval; it never
    edits the receipt it refunds."""

    __tablename__ = "refund_requests"
    __table_args__ = (
        _project_fk("refund_requests"),
        ForeignKeyConstraint(
            ["settlement_id", "organization_id"],
            ["cancellation_settlements.id", "cancellation_settlements.organization_id"],
            name="fk_refund_requests_settlement_id_cancellation_settlements",
        ),
        ForeignKeyConstraint(
            ["payment_id", "organization_id"],
            ["payments.id", "payments.organization_id"],
            name="fk_refund_requests_payment_id_payments",
        ),
        UniqueConstraint("id", "organization_id", name="uq_refund_requests_id_org"),
        CheckConstraint(f"status IN ({_sql(REFUND_STATES)})", name="status"),
        CheckConstraint("amount > 0 AND version >= 1", name="valid"),
        Index("ix_refund_requests_project", "project_id", "created_at", "id"),
        # One bank line backs one refund.
        Index(
            "uq_refund_requests_bank_line",
            "bank_transaction_id",
            unique=True,
            postgresql_where=text("bank_transaction_id IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    settlement_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    payment_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    currency: Mapped[str] = mapped_column(String(3))
    amount: Mapped[Decimal] = _money()
    reason: Mapped[str] = mapped_column(String(2000))
    status: Mapped[str] = mapped_column(String(12), server_default="requested", default="requested")
    evidence_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    bank_transaction_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # The day the refund was paid; updated_at moves when it is reconciled, so it cannot say this.
    settled_on: Mapped[date | None] = mapped_column(Date)
    approval_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID | None] = _user()
