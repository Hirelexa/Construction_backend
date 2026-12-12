"""Owners tables. Design reference: schema/owners.sql (migrations are the truth).

Every table carries ``organization_id`` and every parent link is a composite foreign key that
includes it, so a row can never point at another organization's record. Row level security backs
the repository filters. The PAN is stored encrypted, never in plain text (see ``crypto.py``).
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
from sqlalchemy.dialects.postgresql import CITEXT, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

KYC_STATUSES = ("pending", "submitted", "verified", "rejected")
PARTY_ROLES = ("primary", "co_owner")
LOAN_STATUSES = ("not_applied", "applied", "sanctioned", "disbursed")
KYC_DOC_TYPES = (
    "kyc_pan",
    "kyc_aadhaar_masked",
    "kyc_address_proof",
    "kyc_photo",
    "kyc_passport",
    "kyc_other",
)
# Files a project keeps for its sales team (brochures, plans, agreements): they belong to the
# project, not to a customer or a booking. "other" is shared with the customer and booking files.
LIBRARY_DOC_TYPES = (
    "brochure",
    "cost_sheet",
    "application_form",
    "project_plan",
    "floor_plan",
    "unit_plan",
    "municipal_agreement",
    "construction_agreement",
    "rera_document",
)
# Drawings, site layouts, the parking layout and other pictures (a described file), kept for the
# Inventory page. Project files too, but listed there and not in the Sales documents.
MEDIA_DOC_TYPES = ("drawing", "site_layout", "parking_layout", "media_other")
DOC_TYPES = (
    *KYC_DOC_TYPES,
    "agreement_signed",
    "sale_deed",
    "payment_proof",
    *LIBRARY_DOC_TYPES,
    *MEDIA_DOC_TYPES,
    "other",
)
CONTENT_TYPES = ("application/pdf", "image/png", "image/jpeg")
SCAN_STATUSES = ("pending", "clean", "infected")
MAX_FILE_BYTES = 10 * 1024 * 1024  # the documents.size_bytes check; same as app.core.files

_DOC_TYPE_SQL = ", ".join(f"'{t}'" for t in DOC_TYPES)
_CONTENT_SQL = ", ".join(f"'{t}'" for t in CONTENT_TYPES)
_LIBRARY_SQL = ", ".join(f"'{t}'" for t in (*LIBRARY_DOC_TYPES, *MEDIA_DOC_TYPES))


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True, nullable=False
    )


def _user() -> Mapped[uuid.UUID | None]:
    return mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))


class Customer(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A person or company that buys. Belongs to the organization, not to one project."""

    __tablename__ = "customers"
    __table_args__ = (
        CheckConstraint("aadhaar_last4 ~ '^[0-9]{4}$'", name="aadhaar_last4"),
        CheckConstraint(
            "relation_type IN ('son_of', 'daughter_of', 'wife_of', 'husband_of')",
            name="relation_type",
        ),
        CheckConstraint(
            "kyc_status IN ('pending', 'submitted', 'verified', 'rejected')", name="kyc_status"
        ),
        CheckConstraint(
            "num_nonnulls(pan_encrypted, pan_key_id, pan_hash, pan_last4) IN (0, 4)",
            name="pan_all_or_none",
        ),
        CheckConstraint(
            "(kyc_status IN ('verified', 'rejected')) = (kyc_reviewed_at IS NOT NULL)",
            name="kyc_review",
        ),
        CheckConstraint(
            "phone_e164 IS NOT NULL OR email IS NOT NULL OR anonymized_at IS NOT NULL",
            name="has_contact",
        ),
        UniqueConstraint("id", "organization_id", name="uq_customers_id_organization_id"),
        ForeignKeyConstraint(
            ["source_lead_id", "organization_id"],
            ["leads.id", "leads.organization_id"],
            name="fk_customers_source_lead_id_leads",
        ),
        Index(
            "uq_customers_pan",
            "organization_id",
            "pan_hash",
            unique=True,
            postgresql_where=text("pan_hash IS NOT NULL AND archived_at IS NULL"),
        ),
        Index(
            "ix_customers_phone",
            "organization_id",
            "phone_e164",
            postgresql_where=text("phone_e164 IS NOT NULL"),
        ),
        Index(
            "ix_customers_email",
            "organization_id",
            "email",
            postgresql_where=text("email IS NOT NULL"),
        ),
        Index(
            "ix_customers_name_trgm",
            "full_name",
            postgresql_using="gin",
            postgresql_ops={"full_name": "gin_trgm_ops"},
        ),
        Index(
            "ix_customers_kyc",
            "organization_id",
            "kyc_status",
            postgresql_where=text("archived_at IS NULL"),
        ),
        Index("ix_customers_keyset", "organization_id", text("created_at DESC"), text("id DESC")),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    salutation: Mapped[str | None] = mapped_column(String(10))
    full_name: Mapped[str] = mapped_column(String(200))
    # "Son of", "Daughter of", "Wife of" or "Husband of", and the name of that person.
    relation_type: Mapped[str | None] = mapped_column(String(12))
    relative_name: Mapped[str | None] = mapped_column(String(200))
    occupation: Mapped[str | None] = mapped_column(String(100))  # printed in the AOS
    email: Mapped[str | None] = mapped_column(CITEXT)
    phone_e164: Mapped[str | None] = mapped_column(String(20))
    alternate_phone: Mapped[str | None] = mapped_column(String(20))
    date_of_birth: Mapped[date | None] = mapped_column(Date)
    address_line: Mapped[str | None] = mapped_column(String(300))
    landmark: Mapped[str | None] = mapped_column(String(150))
    city: Mapped[str | None] = mapped_column(String(100))
    state: Mapped[str | None] = mapped_column(String(100))
    postal_code: Mapped[str | None] = mapped_column(String(20))
    country_code: Mapped[str] = mapped_column(CHAR(2), server_default="IN", default="IN")
    is_nri: Mapped[bool] = mapped_column(server_default=text("false"), default=False)
    pan_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    pan_key_id: Mapped[int | None] = mapped_column(SmallInteger)
    pan_hash: Mapped[str | None] = mapped_column(CHAR(64))
    pan_last4: Mapped[str | None] = mapped_column(CHAR(4))
    aadhaar_last4: Mapped[str | None] = mapped_column(CHAR(4))
    kyc_status: Mapped[str] = mapped_column(String(10), server_default="pending", default="pending")
    kyc_reviewed_by: Mapped[uuid.UUID | None] = _user()
    kyc_reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    kyc_note: Mapped[str | None] = mapped_column(String(300))
    source_lead_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    anonymized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # erased
    version: Mapped[int] = mapped_column(server_default="1", default=1)
    created_by: Mapped[uuid.UUID | None] = _user()


class BookingParty(UUIDPrimaryKeyMixin, Base):
    """A customer on a booking: the primary buyer or a co-owner."""

    __tablename__ = "booking_parties"
    __table_args__ = (
        CheckConstraint("role IN ('primary', 'co_owner')", name="role"),
        CheckConstraint("share_percent > 0 AND share_percent <= 100", name="share_percent"),
        UniqueConstraint(
            "booking_id", "customer_id", name="uq_booking_parties_booking_id_customer_id"
        ),
        ForeignKeyConstraint(
            ["booking_id", "organization_id"],
            ["bookings.id", "bookings.organization_id"],
            ondelete="RESTRICT",
            name="fk_booking_parties_booking_id_bookings",
        ),
        ForeignKeyConstraint(
            ["customer_id", "organization_id"],
            ["customers.id", "customers.organization_id"],
            ondelete="RESTRICT",
            name="fk_booking_parties_customer_id_customers",
        ),
        Index(
            "uq_booking_parties_one_primary",
            "booking_id",
            unique=True,
            postgresql_where=text("role = 'primary'"),
        ),
        Index("ix_booking_parties_customer", "customer_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    booking_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    customer_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    role: Mapped[str] = mapped_column(String(10))
    share_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class BookingDetails(Base):
    """One row per booking, created on first edit. Only facts not stored elsewhere live here."""

    __tablename__ = "booking_details"
    __table_args__ = (
        CheckConstraint("stamp_duty >= 0", name="stamp_duty"),
        CheckConstraint(
            "loan_status IN ('not_applied', 'applied', 'sanctioned', 'disbursed')",
            name="loan_status",
        ),
        CheckConstraint("loan_sanctioned_amount > 0", name="loan_sanctioned_amount"),
        CheckConstraint("corpus_fund >= 0", name="corpus_fund"),
        CheckConstraint("maintenance_deposit >= 0", name="maintenance_deposit"),
        CheckConstraint("caution_deposit >= 0", name="caution_deposit"),
        CheckConstraint("loan_status = 'not_applied' OR loan_bank IS NOT NULL", name="loan_bank"),
        CheckConstraint(
            "(loan_status IN ('sanctioned', 'disbursed')) = (loan_sanctioned_amount IS NOT NULL)",
            name="loan_amount",
        ),
        CheckConstraint("agreement_no IS NULL OR agreement_date IS NOT NULL", name="agreement"),
        ForeignKeyConstraint(
            ["booking_id", "project_id", "organization_id"],
            ["bookings.id", "bookings.project_id", "bookings.organization_id"],
            ondelete="RESTRICT",
            name="fk_booking_details_booking_id_bookings",
        ),
        Index(
            "uq_booking_details_agreement_no",
            "project_id",
            "agreement_no",
            unique=True,
            postgresql_where=text("agreement_no IS NOT NULL"),
        ),
        Index(
            "uq_booking_details_registration_no",
            "project_id",
            "registration_no",
            unique=True,
            postgresql_where=text("registration_no IS NOT NULL"),
        ),
        Index(
            "ix_booking_details_manager",
            "relationship_manager_id",
            postgresql_where=text("relationship_manager_id IS NOT NULL"),
        ),
    )

    booking_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    agreement_no: Mapped[str | None] = mapped_column(String(60))
    agreement_date: Mapped[date | None] = mapped_column(Date)
    registration_no: Mapped[str | None] = mapped_column(String(60))
    stamp_duty: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    loan_status: Mapped[str] = mapped_column(
        String(12), server_default="not_applied", default="not_applied"
    )
    loan_bank: Mapped[str | None] = mapped_column(String(100))
    loan_sanctioned_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    corpus_fund: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    maintenance_deposit: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    caution_deposit: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    relationship_manager_id: Mapped[uuid.UUID | None] = _user()
    possession_date: Mapped[date | None] = mapped_column(Date)
    updated_by: Mapped[uuid.UUID | None] = _user()
    version: Mapped[int] = mapped_column(server_default="1", default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ContractTemplate(UUIDPrimaryKeyMixin, Base):
    """Plain text with ``{{placeholders}}``. Editing makes a new version (a trigger enforces it)."""

    __tablename__ = "contract_templates"
    __table_args__ = (
        CheckConstraint("version > 0", name="version"),
        CheckConstraint("length(body) BETWEEN 1 AND 200000", name="body"),
        UniqueConstraint(
            "project_id", "name", "version", name="uq_contract_templates_project_id_name"
        ),
        UniqueConstraint("id", "organization_id", name="uq_contract_templates_id_organization_id"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_contract_templates_project_id_projects",
        ),
        Index(
            "uq_contract_templates_one_active",
            "project_id",
            "name",
            unique=True,
            postgresql_where=text("is_active"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(100))
    version: Mapped[int] = mapped_column(Integer)
    body: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(server_default=text("true"), default=True)
    created_by: Mapped[uuid.UUID | None] = _user()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Contract(UUIDPrimaryKeyMixin, Base):
    """A generated contract: the filled-in text is stored and never changes (trigger enforced)."""

    __tablename__ = "contracts"
    __table_args__ = (
        CheckConstraint("generation > 0", name="generation"),
        CheckConstraint("octet_length(placeholder_values::text) <= 16384", name="values_size"),
        UniqueConstraint("booking_id", "generation", name="uq_contracts_booking_id_generation"),
        UniqueConstraint("id", "organization_id", name="uq_contracts_id_organization_id"),
        ForeignKeyConstraint(
            ["booking_id", "project_id", "organization_id"],
            ["bookings.id", "bookings.project_id", "bookings.organization_id"],
            ondelete="RESTRICT",
            name="fk_contracts_booking_id_bookings",
        ),
        ForeignKeyConstraint(
            ["template_id", "organization_id"],
            ["contract_templates.id", "contract_templates.organization_id"],
            name="fk_contracts_template_id_contract_templates",
        ),
        ForeignKeyConstraint(
            ["signed_document_id", "organization_id"],
            ["documents.id", "documents.organization_id"],
            use_alter=True,
            name="fk_contracts_signed_document",
        ),
        Index("ix_contracts_booking", "booking_id", text("generation DESC")),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    booking_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    template_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    generation: Mapped[int] = mapped_column(Integer)
    rendered_body: Mapped[str] = mapped_column(Text)
    placeholder_values: Mapped[dict[str, str]] = mapped_column(JSONB)
    signed_document_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    generated_by: Mapped[uuid.UUID | None] = _user()
    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Document(UUIDPrimaryKeyMixin, Base):
    """Metadata of an uploaded file. The bytes are in storage under a key the server generates."""

    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint(f"doc_type IN ({_DOC_TYPE_SQL})", name="doc_type"),
        CheckConstraint(f"content_type IN ({_CONTENT_SQL})", name="content_type"),
        CheckConstraint("size_bytes > 0 AND size_bytes <= 10485760", name="size_bytes"),
        CheckConstraint("scan_status IN ('pending', 'clean', 'infected')", name="scan_status"),
        CheckConstraint(
            "customer_id IS NOT NULL OR booking_id IS NOT NULL OR project_id IS NOT NULL",
            name="has_owner",
        ),
        CheckConstraint(
            "project_id IS NULL OR (customer_id IS NULL AND booking_id IS NULL)",
            name="project_alone",
        ),
        CheckConstraint(
            f"doc_type NOT IN ({_LIBRARY_SQL}) OR project_id IS NOT NULL",
            name="library_on_project",
        ),
        CheckConstraint("tower_id IS NULL OR project_id IS NOT NULL", name="tower_on_project"),
        CheckConstraint("unit_id IS NULL OR project_id IS NOT NULL", name="unit_on_project"),
        CheckConstraint("char_length(description) BETWEEN 1 AND 500", name="description"),
        CheckConstraint(
            "(doc_type = 'media_other') = (description IS NOT NULL)", name="media_other_described"
        ),
        CheckConstraint(
            "doc_type NOT LIKE 'kyc\\_%' OR customer_id IS NOT NULL", name="kyc_on_customer"
        ),
        CheckConstraint(
            "doc_type NOT IN ('agreement_signed', 'sale_deed') OR booking_id IS NOT NULL",
            name="agreement_on_booking",
        ),
        UniqueConstraint("storage_key", name="uq_documents_storage_key"),
        UniqueConstraint("id", "organization_id", name="uq_documents_id_organization_id"),
        ForeignKeyConstraint(
            ["customer_id", "organization_id"],
            ["customers.id", "customers.organization_id"],
            ondelete="RESTRICT",
            name="fk_documents_customer_id_customers",
        ),
        ForeignKeyConstraint(
            ["booking_id", "organization_id"],
            ["bookings.id", "bookings.organization_id"],
            ondelete="RESTRICT",
            name="fk_documents_booking_id_bookings",
        ),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="RESTRICT",
            name="fk_documents_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["tower_id", "organization_id"],
            ["towers.id", "towers.organization_id"],
            ondelete="RESTRICT",
            name="fk_documents_tower_id_towers",
        ),
        ForeignKeyConstraint(
            ["unit_id", "organization_id"],
            ["units.id", "units.organization_id"],
            ondelete="RESTRICT",
            name="fk_documents_unit_id_units",
        ),
        Index(
            "ix_documents_unit",
            "unit_id",
            text("created_at DESC"),
            postgresql_where=text("unit_id IS NOT NULL AND deleted_at IS NULL"),
        ),
        ForeignKeyConstraint(
            ["contract_id", "organization_id"],
            ["contracts.id", "contracts.organization_id"],
            ondelete="RESTRICT",
            use_alter=True,
            name="fk_documents_contract_id_contracts",
        ),
        ForeignKeyConstraint(
            ["replaced_by", "organization_id"],
            ["documents.id", "documents.organization_id"],
            name="fk_documents_replaced_by_documents",
        ),
        Index(
            "ix_documents_customer",
            "customer_id",
            text("created_at DESC"),
            postgresql_where=text("customer_id IS NOT NULL AND deleted_at IS NULL"),
        ),
        Index(
            "ix_documents_booking",
            "booking_id",
            text("created_at DESC"),
            postgresql_where=text("booking_id IS NOT NULL AND deleted_at IS NULL"),
        ),
        Index(
            "ix_documents_project",
            "project_id",
            text("created_at DESC"),
            postgresql_where=text("project_id IS NOT NULL AND deleted_at IS NULL"),
        ),
        Index("ix_documents_purge", "deleted_at", postgresql_where=text("deleted_at IS NOT NULL")),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    customer_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    booking_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    project_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # A drawing of one tower (its floor plan); empty for a plan of the whole project.
    tower_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # The flat a drawing is of (migration 0041). Site and parking layouts have no flat.
    unit_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    contract_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    doc_type: Mapped[str] = mapped_column(String(30))
    # What an "other" picture of the Inventory page shows (migration 0042); only that type has one.
    description: Mapped[str | None] = mapped_column(String(500))
    file_name: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(CHAR(64))
    storage_key: Mapped[str] = mapped_column(String(300))
    scan_status: Mapped[str] = mapped_column(
        String(10), server_default="pending", default="pending"
    )
    uploaded_by: Mapped[uuid.UUID | None] = _user()
    replaced_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


COMM_CHANNELS = ("email", "whatsapp", "call")
COMM_STATUSES = ("sent", "opened", "replied", "bounced")


class OwnerCommunication(UUIDPrimaryKeyMixin, Base):
    """One email, WhatsApp message or call to the owner of a booking, and what came of it. The
    reports on the Communication page (sent, opened, replied, bounced, response time) are worked
    out from these rows; nothing is stored as a total."""

    __tablename__ = "owner_communications"
    __table_args__ = (
        CheckConstraint(
            "channel IN (" + ", ".join(f"'{c}'" for c in COMM_CHANNELS) + ")", name="channel"
        ),
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in COMM_STATUSES) + ")", name="status"
        ),
        CheckConstraint("char_length(subject) BETWEEN 1 AND 200", name="subject"),
        CheckConstraint("(status = 'replied') = (replied_at IS NOT NULL)", name="replied"),
        CheckConstraint("(status = 'bounced') = (bounced_at IS NOT NULL)", name="bounced"),
        ForeignKeyConstraint(
            ["booking_id", "project_id", "organization_id"],
            ["bookings.id", "bookings.project_id", "bookings.organization_id"],
            ondelete="RESTRICT",
            name="fk_owner_communications_booking_id_bookings",
        ),
        Index(
            "ix_owner_communications_project_sent", "project_id", "channel", text("sent_at DESC")
        ),
        Index("ix_owner_communications_booking", "booking_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    booking_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    channel: Mapped[str] = mapped_column(String(10))
    subject: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(10), server_default="sent", default="sent")
    sent_by: Mapped[uuid.UUID | None] = _user()
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    bounced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CustomerSnag(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Customer post-sales snag, modification request, or SLA-tracked complaint (E7 S18)."""

    __tablename__ = "customer_snags"
    __table_args__ = (
        Index("ix_customer_snags_project_status", "project_id", "status"),
        Index("ix_customer_snags_booking", "booking_id"),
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
    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("customers.id", ondelete="SET NULL")
    )
    unit_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("units.id", ondelete="SET NULL")
    )
    category: Mapped[str] = mapped_column(String(24), server_default="snag", default="snag")
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    priority: Mapped[str] = mapped_column(String(16), server_default="medium", default="medium")
    status: Mapped[str] = mapped_column(String(24), server_default="open", default="open")
    sla_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    assigned_to: Mapped[uuid.UUID | None] = _user()
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution_notes: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = _user()
