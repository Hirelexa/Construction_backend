"""Leads tables. Design reference: schema/leads.sql (the migrations are the truth).

Every table carries ``organization_id`` and every parent link is a composite foreign key
``(parent_id, organization_id)``, so a row can never point at another organization's parent even if
code passes the wrong id. Row level security backs the repository filters.
Personal data (phone, email, name) lives in ``leads``, ``lead_duplicates`` and intake payloads, and
never goes into logs or audit text.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    literal_column,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, CITEXT, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

SOURCE_KINDS = ("digital", "offline", "built_in")
CREATED_VIA = ("manual", "import", "intake")
LEAD_STATUSES = (
    "Not Contacted",
    "Active",
    "Interested",
    "Requested Callback",
    "Junk/Invalid",
    "Lost",
    "Converted to Opportunity",
)
QUALIFICATIONS = ("Qualification Pending", "Qualified", "Unqualified")
RATINGS = ("Cold", "Warm", "Hot", "Hold", "Booked")
PROPERTY_TYPES = ("1 BHK", "2 BHK", "3 BHK", "4 BHK", "5+ BHK", "Villa", "Plot", "Commercial")
PURCHASE_TIMELINES = ("immediate", "30_days", "90_days", "6_months", "later")
ACTIVITY_TYPES = (
    "note",
    "call",
    "follow_up",
    "follow_up_done",
    "email",
    "status_change",
    "assignment",
    "source_change",
    "duplicate",
    "merge",
    "import",
    "archive",
    "restore",
)
IMPORT_STATUSES = ("validated", "completed", "failed")
CAMPAIGN_KINDS = ("engagement", "acquisition")
CAMPAIGN_STATUSES = ("draft", "scheduled", "running", "completed", "cancelled")
CAMPAIGN_CHANNELS = (
    "whatsapp",
    "email",
    "sms",
    "ai_calling",
    "phone_call",
    "site_visit_event",
    "google_ads",
    "meta_ads",
    "property_portals",
    "website",
    "exhibition",
    "print",
    "other",
)
LIST_CATEGORIES = (
    "event",
    "database",
    "project",
    "partner",
    "sales",
    "vip",
    "import",
    "referral",
    "other",
)
INTAKE_OUTCOMES = ("created", "duplicate", "rejected")


def _sql(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True, nullable=False
    )


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class LeadSource(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A managed list, so reports are not split across 'Instagram', 'instagram' and 'IG'."""

    __tablename__ = "lead_sources"
    __table_args__ = (
        CheckConstraint(f"kind IN ({_sql(SOURCE_KINDS)})", name="kind"),
        UniqueConstraint("organization_id", "name", name="uq_lead_sources_organization_id_name"),
        UniqueConstraint("id", "organization_id", name="uq_lead_sources_id_organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    name: Mapped[str] = mapped_column(CITEXT)
    kind: Mapped[str] = mapped_column(String(20))
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    sort_order: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)
    allow_direct_sales_bypass: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), default=False
    )


class LeadSubSource(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "lead_sub_sources"
    __table_args__ = (
        UniqueConstraint("source_id", "name", name="uq_lead_sub_sources_source_id_name"),
        UniqueConstraint("id", "organization_id", name="uq_lead_sub_sources_id_organization_id"),
        ForeignKeyConstraint(
            ["source_id", "organization_id"],
            ["lead_sources.id", "lead_sources.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_sub_sources_source_id_lead_sources",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(CITEXT)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    created_at: Mapped[datetime] = _created_at()


class LeadAssignmentRule(UUIDPrimaryKeyMixin, Base):
    """Optional round robin for one source in one project."""

    __tablename__ = "lead_assignment_rules"
    __table_args__ = (
        UniqueConstraint(
            "project_id", "source_id", name="uq_lead_assignment_rules_project_id_source_id"
        ),
        UniqueConstraint(
            "id", "organization_id", name="uq_lead_assignment_rules_id_organization_id"
        ),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_assignment_rules_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["source_id", "organization_id"],
            ["lead_sources.id", "lead_sources.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_assignment_rules_source_id_lead_sources",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    auto_assign: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    round_robin_cursor: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    rule_type: Mapped[str] = mapped_column(
        String(24), server_default="round_robin", default="round_robin"
    )
    working_hours: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )
    sla_minutes: Mapped[int] = mapped_column(Integer, server_default="30", default=30)
    fallback_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )


class LeadAssignmentMember(Base):
    __tablename__ = "lead_assignment_members"
    __table_args__ = (
        ForeignKeyConstraint(
            ["rule_id", "organization_id"],
            ["lead_assignment_rules.id", "lead_assignment_rules.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_assignment_members_rule_id_lead_assignment_rules",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    rule_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)
    weight: Mapped[int] = mapped_column(SmallInteger, server_default="1", default=1)
    is_available: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    last_assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class IntakeKey(UUIDPrimaryKeyMixin, Base):
    """A secret that lets one outside system send leads for one source into one project."""

    __tablename__ = "intake_keys"
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_intake_keys_id_organization_id"),
        Index("ix_intake_keys_project_source", "project_id", "source_id"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_intake_keys_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["source_id", "organization_id"],
            ["lead_sources.id", "lead_sources.organization_id"],
            ondelete="CASCADE",
            name="fk_intake_keys_source_id_lead_sources",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(80))
    key_prefix: Mapped[str] = mapped_column(String(12))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()


class LeadCaptureForm(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A public form / QR code destination bound to one source in one project."""

    __tablename__ = "lead_capture_forms"
    __table_args__ = (
        CheckConstraint("char_length(btrim(name)) >= 1", name="name"),
        CheckConstraint("submissions_count >= 0", name="submissions"),
        Index("ix_lead_capture_forms_org_project", "organization_id", "project_id", "source_id"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_capture_forms_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["source_id", "organization_id"],
            ["lead_sources.id", "lead_sources.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_capture_forms_source_id_lead_sources",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(100))
    token: Mapped[str] = mapped_column(String(64), unique=True)
    campaign: Mapped[str | None] = mapped_column(String(200))
    headline: Mapped[str] = mapped_column(String(200), server_default="", default="")
    subtitle: Mapped[str] = mapped_column(String(500), server_default="", default="")
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    submissions_count: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    last_submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )


class LeadCounter(Base):
    """Allocates readable per-organization lead numbers. Never reused, never counted."""

    __tablename__ = "lead_counters"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    last_number: Mapped[int] = mapped_column(BigInteger, server_default="0", default=0)


class LeadImport(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "lead_imports"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql(IMPORT_STATUSES)})", name="status"),
        CheckConstraint("total_rows <= 5000", name="total_rows"),
        UniqueConstraint("id", "organization_id", name="uq_lead_imports_id_organization_id"),
        Index("ix_lead_imports_project", "project_id", text("created_at DESC")),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_lead_imports_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["source_id", "organization_id"],
            ["lead_sources.id", "lead_sources.organization_id"],
            name="fk_lead_imports_source_id_lead_sources",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    file_name: Mapped[str] = mapped_column(String(255))
    source_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(20))
    total_rows: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    created_count: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    duplicate_count: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    error_count: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    created_at: Mapped[datetime] = _created_at()
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LeadImportError(Base):
    """Never contains the cell value (it may be personal data)."""

    __tablename__ = "lead_import_errors"
    __table_args__ = (Index("ix_lead_import_errors_import", "import_id", "row_number"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    import_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("lead_imports.id", ondelete="CASCADE")
    )
    row_number: Mapped[int] = mapped_column(Integer)
    field: Mapped[str | None] = mapped_column(String(60))
    message: Mapped[str] = mapped_column(String(300))


class Lead(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One person in one project. Never hard deleted: ``archived_at`` hides it, ``anonymized_at``
    erases the personal fields and keeps the row and its counts."""

    __tablename__ = "leads"
    __table_args__ = (
        CheckConstraint(
            "phone_e164 IS NOT NULL OR email IS NOT NULL OR anonymized_at IS NOT NULL",
            name="has_contact",
        ),
        CheckConstraint("status <> 'Lost' OR lost_reason IS NOT NULL", name="lost_reason"),
        CheckConstraint(f"status IN ({_sql(LEAD_STATUSES)})", name="status"),
        CheckConstraint(f"qualification_status IN ({_sql(QUALIFICATIONS)})", name="qualification"),
        CheckConstraint(f"rating IN ({_sql(RATINGS)})", name="rating"),
        CheckConstraint(f"created_via IN ({_sql(CREATED_VIA)})", name="created_via"),
        CheckConstraint("octet_length(ad_info::text) <= 8192", name="ad_info_size"),
        CheckConstraint("octet_length(profile::text) <= 8192", name="profile_size"),
        CheckConstraint("age BETWEEN 0 AND 130", name="age"),
        CheckConstraint("site_visit_count >= 0", name="site_visit_count"),
        CheckConstraint("re_engaged_count >= 0", name="re_engaged_count"),
        CheckConstraint("budget IS NULL OR (budget > 0 AND budget <= 10000000000)", name="budget"),
        CheckConstraint(
            f"property_types <@ ARRAY[{_sql(PROPERTY_TYPES)}]::varchar(20)[]",
            name="property_types",
        ),
        CheckConstraint(
            f"purchase_timeline IN ({_sql(PURCHASE_TIMELINES)})", name="purchase_timeline"
        ),
        UniqueConstraint(
            "organization_id", "lead_number", name="uq_leads_organization_id_lead_number"
        ),
        UniqueConstraint("id", "organization_id", name="uq_leads_id_organization_id"),
        # Bookings link to a lead in the same project (schema/sales.sql); added by migration 0011.
        UniqueConstraint("id", "project_id", "organization_id", name="uq_leads_id_project"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_leads_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["source_id", "organization_id"],
            ["lead_sources.id", "lead_sources.organization_id"],
            name="fk_leads_source_id_lead_sources",
        ),
        ForeignKeyConstraint(
            ["sub_source_id", "organization_id"],
            ["lead_sub_sources.id", "lead_sub_sources.organization_id"],
            name="fk_leads_sub_source_id_lead_sub_sources",
        ),
        ForeignKeyConstraint(
            ["import_id", "organization_id"],
            ["lead_imports.id", "lead_imports.organization_id"],
            name="fk_leads_import_id_lead_imports",
        ),
        ForeignKeyConstraint(
            ["merged_into_id", "organization_id"],
            ["leads.id", "leads.organization_id"],
            name="fk_leads_merged_into_id_leads",
        ),
        ForeignKeyConstraint(
            ["partner_id", "organization_id"],
            ["partners.id", "partners.organization_id"],
            ondelete="RESTRICT",
            name="fk_leads_partner_id_partners",
        ),
        Index(
            "ix_leads_project_partner",
            "project_id",
            "partner_id",
            postgresql_where=text("partner_id IS NOT NULL"),
        ),
        Index(
            "uq_leads_phone",
            "project_id",
            "phone_e164",
            unique=True,
            postgresql_where=text(
                "phone_e164 IS NOT NULL AND merged_into_id IS NULL AND anonymized_at IS NULL"
            ),
        ),
        Index("ix_leads_email", "project_id", "email", postgresql_where=text("email IS NOT NULL")),
        Index(
            "ix_leads_phone_org",
            "organization_id",
            "phone_e164",
            postgresql_where=text("phone_e164 IS NOT NULL"),
        ),
        Index("ix_leads_secondary_phones", "secondary_phones", postgresql_using="gin"),
        Index("ix_leads_keyset", "project_id", text("created_at DESC"), text("id DESC")),
        Index("ix_leads_owner_status", "project_id", "owner_id", "status"),
        Index("ix_leads_source_created", "project_id", "source_id", "created_at"),
        Index(
            "ix_leads_follow_up",
            "owner_id",
            "next_follow_up_at",
            postgresql_where=text("next_follow_up_at IS NOT NULL AND archived_at IS NULL"),
        ),
        Index("ix_leads_import", "import_id", postgresql_where=text("import_id IS NOT NULL")),
        Index(
            "ix_leads_budget", "project_id", "budget", postgresql_where=text("budget IS NOT NULL")
        ),
        Index(
            "ix_leads_project_campaign_key",
            "project_id",
            "campaign_key",
            postgresql_where=text("campaign_key IS NOT NULL"),
        ),
        # Migration 0013: gin ((first_name || ' ' || last_name) gin_trgm_ops). Written with the
        # explicit left-associative grouping PostgreSQL reports, so Alembic can compare it.
        Index(
            "ix_leads_name_trgm",
            literal_column("((first_name || ' ') || last_name)").label("full_name"),
            postgresql_using="gin",
            postgresql_ops={"full_name": "gin_trgm_ops"},
        ),
        Index("ix_leads_lead_owner_id", "lead_owner_id"),
        Index("ix_leads_contact_id", "contact_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    lead_number: Mapped[int] = mapped_column(BigInteger)
    first_name: Mapped[str] = mapped_column(String(100), server_default="", default="")
    last_name: Mapped[str] = mapped_column(String(100), server_default="", default="")
    email: Mapped[str | None] = mapped_column(CITEXT)
    country_code: Mapped[str | None] = mapped_column(String(6))
    phone_e164: Mapped[str | None] = mapped_column(String(20))
    secondary_phones: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'"), default=list
    )
    source_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    sub_source_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # The channel partner or broker who brought this lead, if one did.
    partner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    campaign: Mapped[str | None] = mapped_column(String(200))
    # Spend and leads are matched by campaign through one normalised key (marketing).
    campaign_key: Mapped[str | None] = mapped_column(
        String(200),
        Computed(r"lower(regexp_replace(btrim(campaign), '\s+', ' ', 'g'))", persisted=True),
    )
    source_updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    lead_owner_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    contact_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("crm_contacts.id", ondelete="SET NULL")
    )
    first_touch_source_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("lead_sources.id", ondelete="SET NULL")
    )
    latest_touch_source_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("lead_sources.id", ondelete="SET NULL")
    )
    assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    created_via: Mapped[str] = mapped_column(String(10))
    import_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(30), server_default="Not Contacted")
    lost_reason: Mapped[str | None] = mapped_column(String(200))
    qualification_status: Mapped[str] = mapped_column(
        String(30), server_default="Qualification Pending"
    )
    rating: Mapped[str | None] = mapped_column(String(10))
    labels: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'"), default=list
    )
    description: Mapped[str] = mapped_column(Text, server_default="", default="")
    referral_name: Mapped[str | None] = mapped_column(String(150))
    cp_accompanied_customer: Mapped[str | None] = mapped_column(String(150))
    ad_info: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )
    profile: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )
    age: Mapped[int | None] = mapped_column(SmallInteger)
    annual_income: Mapped[str | None] = mapped_column(String(40))
    # What the buyer can spend on a home, in rupees. Not personal data: kept when anonymised.
    budget: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    # What the buyer is looking for (migration 0028). Not personal data either: kept when
    # anonymised. The city they live in is, and is erased with the rest.
    property_types: Mapped[list[str]] = mapped_column(
        ARRAY(String(20)), server_default=text("'{}'"), default=list
    )
    purchase_timeline: Mapped[str | None] = mapped_column(String(12))
    qualification_notes: Mapped[str | None] = mapped_column(Text)
    loan_required: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), default=False
    )
    preferred_tower_ids: Mapped[list[Any]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb"), default=list
    )
    disqualified_reason: Mapped[str | None] = mapped_column(Text)
    temperature_score: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)
    temperature_band: Mapped[str] = mapped_column(String(10), server_default="Cold", default="Cold")
    score_factors: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )
    city: Mapped[str | None] = mapped_column(String(80))
    nri: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    company: Mapped[str | None] = mapped_column(String(150))
    designation: Mapped[str | None] = mapped_column(String(150))
    activity_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    next_follow_up_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    site_visit_count: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    re_engaged_count: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    ivr_missed: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    email_replied: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), default=False
    )
    merged_into_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    anonymized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)


class LeadFavourite(Base):
    __tablename__ = "lead_favourites"
    __table_args__ = (
        ForeignKeyConstraint(
            ["lead_id", "organization_id"],
            ["leads.id", "leads.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_favourites_lead_id_leads",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    created_at: Mapped[datetime] = _created_at()


class LeadDuplicate(UUIDPrimaryKeyMixin, Base):
    """Every repeat arrival of a person already in ``leads``. ``possible`` marks an email-only
    match that needs a human decision."""

    __tablename__ = "lead_duplicates"
    __table_args__ = (
        CheckConstraint(f"via IN ({_sql(CREATED_VIA)})", name="via"),
        Index("ix_lead_duplicates_lead", "lead_id", text("arrived_at DESC")),
        ForeignKeyConstraint(
            ["lead_id", "organization_id"],
            ["leads.id", "leads.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_duplicates_lead_id_leads",
        ),
        ForeignKeyConstraint(
            ["other_lead_id", "organization_id"],
            ["leads.id", "leads.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_duplicates_other_lead_id_leads",
        ),
        ForeignKeyConstraint(
            ["source_id", "organization_id"],
            ["lead_sources.id", "lead_sources.organization_id"],
            name="fk_lead_duplicates_source_id_lead_sources",
        ),
        ForeignKeyConstraint(
            ["sub_source_id", "organization_id"],
            ["lead_sub_sources.id", "lead_sub_sources.organization_id"],
            name="fk_lead_duplicates_sub_source_id_lead_sub_sources",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    sub_source_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    campaign: Mapped[str | None] = mapped_column(String(200))
    via: Mapped[str] = mapped_column(String(10))
    possible: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    other_lead_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    arrived_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LeadIntakeEvent(UUIDPrimaryKeyMixin, Base):
    """One row per call to the public intake endpoint, rejected ones included. The payload is
    personal data and is set to NULL after the retention period; the row stays."""

    __tablename__ = "lead_intake_events"
    __table_args__ = (
        CheckConstraint(f"outcome IN ({_sql(INTAKE_OUTCOMES)})", name="outcome"),
        CheckConstraint("octet_length(payload::text) <= 32768", name="payload_size"),
        Index(
            "uq_lead_intake_external",
            "project_id",
            "source_id",
            "external_id",
            unique=True,
            postgresql_where=text("external_id IS NOT NULL AND outcome <> 'rejected'"),
        ),
        Index("ix_lead_intake_events_received", "received_at"),
        Index("ix_lead_intake_events_source", "project_id", "source_id", text("received_at DESC")),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_lead_intake_events_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["source_id", "organization_id"],
            ["lead_sources.id", "lead_sources.organization_id"],
            name="fk_lead_intake_events_source_id_lead_sources",
        ),
        ForeignKeyConstraint(
            ["intake_key_id", "organization_id"],
            ["intake_keys.id", "intake_keys.organization_id"],
            name="fk_lead_intake_events_intake_key_id_intake_keys",
        ),
        ForeignKeyConstraint(
            ["lead_id", "organization_id"],
            ["leads.id", "leads.organization_id"],
            name="fk_lead_intake_events_lead_id_leads",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    intake_key_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    external_id: Mapped[str | None] = mapped_column(String(200))
    outcome: Mapped[str] = mapped_column(String(10))
    lead_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    error: Mapped[str | None] = mapped_column(String(300))
    # none_as_null: Python None is SQL NULL, which is what the purge and the anonymise set.
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    dedup_outcome: Mapped[str | None] = mapped_column(String(30))
    signature_valid: Mapped[bool] = mapped_column(
        Boolean, server_default=text("true"), default=True
    )


class LeadActivity(UUIDPrimaryKeyMixin, Base):
    """Notes, calls, status and owner changes, merges. Append-only (database trigger)."""

    __tablename__ = "lead_activities"
    __table_args__ = (
        CheckConstraint(f"type IN ({_sql(ACTIVITY_TYPES)})", name="type"),
        Index("ix_lead_activities_lead", "lead_id", text("created_at DESC")),
        Index(
            "ix_lead_activities_ref",
            "ref_id",
            postgresql_where=text("ref_id IS NOT NULL"),
        ),
        # Recent status changes, for automations on "the status changed to" (migration 0031).
        Index(
            "ix_lead_activities_status_changes",
            "created_at",
            postgresql_where=text("type = 'status_change'"),
        ),
        ForeignKeyConstraint(
            ["lead_id", "organization_id"],
            ["leads.id", "leads.organization_id"],
            ondelete="RESTRICT",
            name="fk_lead_activities_lead_id_leads",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    type: Mapped[str] = mapped_column(String(20))
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    actor_label: Mapped[str] = mapped_column(String(150))
    detail: Mapped[str] = mapped_column(String(1000), server_default="", default="")
    # When a follow-up is due. Only a follow-up has it.
    follow_up_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The follow-up that a follow_up_done entry completes. Entries are never edited, so completing
    # one is a new entry that points at it.
    ref_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("lead_activities.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )


class LeadList(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A static audience: leads picked by hand or imported. Membership changes only when someone
    adds or removes a lead. Deleting a list never touches its leads."""

    __tablename__ = "lead_lists"
    __table_args__ = (
        CheckConstraint(f"category IN ({_sql(LIST_CATEGORIES)})", name="category"),
        CheckConstraint("char_length(name) BETWEEN 1 AND 80", name="name"),
        UniqueConstraint("project_id", "name", name="uq_lead_lists_project_id_name"),
        UniqueConstraint("id", "project_id", "organization_id", name="uq_lead_lists_id_project"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_lists_project_id_projects",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(CITEXT)
    category: Mapped[str] = mapped_column(String(20))
    description: Mapped[str] = mapped_column(String(500), server_default="", default="")
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)


class LeadListMember(Base):
    """One lead in one list. The primary key makes a second copy of the same lead impossible."""

    __tablename__ = "lead_list_members"
    __table_args__ = (
        Index("ix_lead_list_members_lead_id", "lead_id"),
        ForeignKeyConstraint(
            ["list_id", "project_id", "organization_id"],
            ["lead_lists.id", "lead_lists.project_id", "lead_lists.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_list_members_list_id_lead_lists",
        ),
        ForeignKeyConstraint(
            ["lead_id", "project_id", "organization_id"],
            ["leads.id", "leads.project_id", "leads.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_list_members_lead_id_leads",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    list_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    added_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    added_at: Mapped[datetime] = _created_at()


class LeadSegment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A dynamic audience: saved rules over the leads, evaluated when read, so membership is
    always current. Nothing about who matched is stored here."""

    __tablename__ = "lead_segments"
    __table_args__ = (
        CheckConstraint("char_length(name) BETWEEN 1 AND 80", name="name"),
        CheckConstraint(
            "jsonb_typeof(rules) = 'object' AND octet_length(rules::text) <= 8192", name="rules"
        ),
        UniqueConstraint("project_id", "name", name="uq_lead_segments_project_id_name"),
        UniqueConstraint("id", "project_id", "organization_id", name="uq_lead_segments_id_project"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_segments_project_id_projects",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(CITEXT)
    description: Mapped[str] = mapped_column(String(500), server_default="", default="")
    rules: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)


class LeadCampaign(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A planned marketing activity, tracked here (sending is the outreach module's). An engagement
    campaign reaches leads through lists and segments; an acquisition campaign brings in new leads
    and is followed through the campaign name they arrive with (``tracking_key``)."""

    __tablename__ = "lead_campaigns"
    __table_args__ = (
        CheckConstraint("char_length(name) BETWEEN 1 AND 120", name="name"),
        CheckConstraint(f"kind IN ({_sql(CAMPAIGN_KINDS)})", name="kind"),
        CheckConstraint(f"status IN ({_sql(CAMPAIGN_STATUSES)})", name="status"),
        CheckConstraint(
            "cardinality(channels) BETWEEN 1 AND 6 "
            f"AND channels <@ ARRAY[{_sql(CAMPAIGN_CHANNELS)}]::varchar(20)[]",
            name="channels",
        ),
        CheckConstraint("budget IS NULL OR (budget > 0 AND budget <= 10000000000)", name="budget"),
        CheckConstraint(
            "actual_spend IS NULL OR (actual_spend >= 0 AND actual_spend <= 10000000000)",
            name="actual_spend",
        ),
        CheckConstraint(
            "start_date IS NULL OR end_date IS NULL OR end_date >= start_date", name="dates"
        ),
        CheckConstraint("char_length(message) <= 4000", name="message"),
        CheckConstraint(
            "skip_contacted_days IS NULL OR skip_contacted_days BETWEEN 1 AND 30",
            name="skip_contacted_days",
        ),
        CheckConstraint(
            "(repeat_every_days IS NULL OR repeat_every_days BETWEEN 1 AND 90) "
            "AND (repeat_until IS NULL OR repeat_every_days IS NOT NULL)",
            name="repeat",
        ),
        Index(
            "ix_lead_campaigns_series_id",
            "series_id",
            postgresql_where=text("series_id IS NOT NULL"),
        ),
        CheckConstraint(
            "(sent IS NULL OR sent >= 0) AND (delivered IS NULL OR delivered >= 0) "
            "AND (responded IS NULL OR responded >= 0)",
            name="recorded",
        ),
        UniqueConstraint("project_id", "name", name="uq_lead_campaigns_project_id_name"),
        UniqueConstraint(
            "id", "project_id", "organization_id", name="uq_lead_campaigns_id_project"
        ),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_campaigns_project_id_projects",
        ),
        Index("ix_lead_campaigns_project_created", "project_id", text("created_at DESC")),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(CITEXT)
    kind: Mapped[str] = mapped_column(String(12))
    status: Mapped[str] = mapped_column(String(12), server_default="draft", default="draft")
    objective: Mapped[str] = mapped_column(String(300), server_default="", default="")
    channels: Mapped[list[str]] = mapped_column(ARRAY(String(20)))
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    budget: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    message: Mapped[str] = mapped_column(Text, server_default="", default="")
    tracking_name: Mapped[str | None] = mapped_column(String(200))
    # Matches leads.campaign_key and spend_entries.campaign_key (same normalisation).
    tracking_key: Mapped[str | None] = mapped_column(
        String(200),
        Computed(r"lower(regexp_replace(btrim(tracking_name), '\s+', ' ', 'g'))", persisted=True),
    )
    skip_converted: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    skip_lost: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    # Leave out leads with a live booking (or rated Booked), at the start and at every send (0032).
    skip_booked: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    # Skip a lead another campaign or automation messaged within this many days (at send time).
    skip_contacted_days: Mapped[int | None] = mapped_column(SmallInteger)
    # Recurring: every this many days a new occurrence (its own campaign, own fixed members) is
    # scheduled by ``run-campaigns``, until ``repeat_until``. ``series_id``: the first one.
    repeat_every_days: Mapped[int | None] = mapped_column(SmallInteger)
    repeat_until: Mapped[date | None] = mapped_column(Date)
    series_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    sent: Mapped[int | None] = mapped_column(Integer)
    delivered: Mapped[int | None] = mapped_column(Integer)
    responded: Mapped[int | None] = mapped_column(Integer)
    actual_spend: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)


class LeadCampaignAudience(UUIDPrimaryKeyMixin, Base):
    """One list or one segment of an engagement campaign's audience, included or left out."""

    __tablename__ = "lead_campaign_audiences"
    __table_args__ = (
        CheckConstraint("num_nonnulls(list_id, segment_id) = 1", name="one_source"),
        ForeignKeyConstraint(
            ["campaign_id", "project_id", "organization_id"],
            ["lead_campaigns.id", "lead_campaigns.project_id", "lead_campaigns.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_campaign_audiences_campaign_id_lead_campaigns",
        ),
        ForeignKeyConstraint(
            ["list_id", "project_id", "organization_id"],
            ["lead_lists.id", "lead_lists.project_id", "lead_lists.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_campaign_audiences_list_id_lead_lists",
        ),
        ForeignKeyConstraint(
            ["segment_id", "project_id", "organization_id"],
            ["lead_segments.id", "lead_segments.project_id", "lead_segments.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_campaign_audiences_segment_id_lead_segments",
        ),
        Index(
            "uq_lead_campaign_audiences_list",
            "campaign_id",
            "list_id",
            unique=True,
            postgresql_where=text("list_id IS NOT NULL"),
        ),
        Index(
            "uq_lead_campaign_audiences_segment",
            "campaign_id",
            "segment_id",
            unique=True,
            postgresql_where=text("segment_id IS NOT NULL"),
        ),
        Index(
            "ix_lead_campaign_audiences_list_id",
            "list_id",
            postgresql_where=text("list_id IS NOT NULL"),
        ),
        Index(
            "ix_lead_campaign_audiences_segment_id",
            "segment_id",
            postgresql_where=text("segment_id IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    campaign_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    list_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    segment_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    include: Mapped[bool] = mapped_column(Boolean)


class LeadCampaignMember(Base):
    """A person an engagement campaign reached, fixed when it started, with where the lead stood
    then. The primary key keeps each person once per campaign."""

    __tablename__ = "lead_campaign_members"
    __table_args__ = (
        Index("ix_lead_campaign_members_lead_id", "lead_id"),
        ForeignKeyConstraint(
            ["campaign_id", "project_id", "organization_id"],
            ["lead_campaigns.id", "lead_campaigns.project_id", "lead_campaigns.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_campaign_members_campaign_id_lead_campaigns",
        ),
        ForeignKeyConstraint(
            ["lead_id", "project_id", "organization_id"],
            ["leads.id", "leads.project_id", "leads.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_campaign_members_lead_id_leads",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    campaign_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    status_at_start: Mapped[str] = mapped_column(String(30))
    qualified_at_start: Mapped[bool] = mapped_column(Boolean)
    site_visits_at_start: Mapped[int] = mapped_column(Integer)
    added_at: Mapped[datetime] = _created_at()


class LeadScoringModel(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """How a project scores its leads: points per factor and the two band thresholds. The score
    itself is never stored; it is worked out from these weights whenever leads are read. A project
    without a row uses the built-in defaults (``scoring.DEFAULT_WEIGHTS``)."""

    __tablename__ = "lead_scoring_models"
    __table_args__ = (
        CheckConstraint(
            "jsonb_typeof(weights) = 'object' AND octet_length(weights::text) <= 8192",
            name="weights",
        ),
        CheckConstraint(
            "medium_from > 0 AND medium_from < high_from AND high_from <= 100", name="bands"
        ),
        UniqueConstraint("project_id", name="uq_lead_scoring_models_project_id"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_scoring_models_project_id_projects",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    weights: Mapped[dict[str, Any]] = mapped_column(JSONB)
    high_from: Mapped[int] = mapped_column(SmallInteger, server_default="70", default=70)
    medium_from: Mapped[int] = mapped_column(SmallInteger, server_default="40", default=40)
    dimension_weights: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        server_default=text(
            "jsonb_build_object('purchase_intent', 25, 'budget_fit', 20, "
            "'site_visit', 20, 'engagement', 15, 'timeline', 10, 'decision_readiness', 10)"
        ),
        default=dict,
    )
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    # Optimistic lock for the scoring page (migration 0029); scoring.py compares and bumps it.
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)


class CrmContact(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "crm_contacts"
    __table_args__ = (
        UniqueConstraint("organization_id", "primary_phone_e164", name="uq_crm_contacts_org_phone"),
    )

    # Migration 0083 creates no index on organization_id (hence not ``_org()``).
    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    primary_phone_e164: Mapped[str] = mapped_column(String(20), nullable=False)
    secondary_phones: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'"), default=list
    )
    email: Mapped[str | None] = mapped_column(CITEXT)
    full_name: Mapped[str] = mapped_column(String(160), nullable=False)


class LeadTouchpoint(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "lead_touchpoints"
    __table_args__ = (Index("ix_lead_touchpoints_lead", "lead_id", "arrived_at"),)

    # Migration 0083 creates no index on organization_id (hence not ``_org()``).
    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    lead_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("leads.id", ondelete="CASCADE"), nullable=False
    )
    contact_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("crm_contacts.id", ondelete="SET NULL")
    )
    source_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("lead_sources.id", ondelete="SET NULL")
    )
    sub_source_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("lead_sub_sources.id", ondelete="SET NULL")
    )
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    partner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    touch_type: Mapped[str] = mapped_column(String(24), server_default="latest", default="latest")
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )
    arrived_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LeadTemperatureHistory(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "lead_temperature_history"
    __table_args__ = (Index("ix_lead_temp_history_lead", "lead_id", "created_at"),)

    # Migration 0085 creates no index on organization_id (hence not ``_org()``).
    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    lead_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("leads.id", ondelete="CASCADE"), nullable=False
    )
    previous_score: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    new_score: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    previous_band: Mapped[str] = mapped_column(String(10), nullable=False)
    new_band: Mapped[str] = mapped_column(String(10), nullable=False)
    trigger_source: Mapped[str] = mapped_column(String(20), server_default="auto", default="auto")
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    factor_delta: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )
    changed_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class LeadDocument(UUIDPrimaryKeyMixin, Base):
    """Files attached to a lead (ID proofs, enquiry forms, floor-plan markups)."""

    __tablename__ = "lead_documents"
    __table_args__ = (
        CheckConstraint("size_bytes > 0 AND size_bytes <= 10485760", name="size_bytes"),
        CheckConstraint(
            "content_type IN ('application/pdf', 'image/png', 'image/jpeg')",
            name="content_type",
        ),
        UniqueConstraint("storage_key", name="uq_lead_documents_storage_key"),
        UniqueConstraint("id", "organization_id", name="uq_lead_documents_id_organization_id"),
        Index("ix_lead_documents_lead", "lead_id", text("created_at DESC")),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_documents_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["lead_id", "organization_id"],
            ["leads.id", "leads.organization_id"],
            ondelete="CASCADE",
            name="fk_lead_documents_lead_id_leads",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    file_name: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(50))
    size_bytes: Mapped[int] = mapped_column(Integer)
    storage_key: Mapped[str] = mapped_column(String(100))
    sha256: Mapped[str] = mapped_column(String(64))
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = _created_at()
