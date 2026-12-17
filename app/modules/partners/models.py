"""Partner tables. Design reference: schema/partners.sql (migrations are the truth).

Every table carries ``organization_id`` and every parent link is a composite foreign key
``(parent_id, organization_id)``. Row level security backs the repository filters. Two rules live
in database triggers (migration 0010): a rule's tranches add up to 100 at commit, and a project
never has two default rules on the same day.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    PrimaryKeyConstraint,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, CITEXT
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

PARTNER_STATUSES = ("pending", "active", "suspended", "terminated")
BASES = ("agreement_value", "base_price")
TRIGGERS = ("booking", "agreement", "registration", "collection_percent")


def _sql_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org(*, index: bool = True) -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=index, nullable=False
    )


def _user() -> Mapped[uuid.UUID | None]:
    return mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))


class PartnerCounter(Base):
    """The last partner number given out in an organization (one atomic upsert per new code)."""

    __tablename__ = "partner_counters"
    __table_args__ = (CheckConstraint("last_number >= 0", name="last_number"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    last_number: Mapped[int] = mapped_column(BigInteger, server_default="0", default=0)


class Partner(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A channel partner or broker. ``status`` changes only through the action code; PAN and bank
    account are encrypted by the application and only their last four characters are readable."""

    __tablename__ = "partners"
    __table_args__ = (
        CheckConstraint("partner_code ~ '^[A-Z0-9-]{3,20}$'", name="partner_code"),
        CheckConstraint(
            "gst_number ~ '^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$'", name="gst_number"
        ),
        CheckConstraint("bank_ifsc ~ '^[A-Z]{4}0[A-Z0-9]{6}$'", name="bank_ifsc"),
        CheckConstraint("tds_percent >= 0 AND tds_percent <= 100", name="tds_percent"),
        CheckConstraint(
            "commission_percent IS NULL OR (commission_percent >= 0 AND commission_percent <= 100)",
            name="commission_percent",
        ),
        CheckConstraint("cardinality(alternate_emails) <= 3", name="alternate_emails"),
        CheckConstraint("cardinality(alternate_phones) <= 3", name="alternate_phones"),
        CheckConstraint(f"status IN ({_sql_list(PARTNER_STATUSES)})", name="status"),
        CheckConstraint(
            "num_nonnulls(pan_encrypted, pan_key_id, pan_hash, pan_last4) IN (0, 4)",
            name="pan_all_or_none",
        ),
        CheckConstraint(
            "num_nonnulls(aadhaar_encrypted, aadhaar_key_id, aadhaar_hash, aadhaar_last4) "
            "IN (0, 4)",
            name="aadhaar_all_or_none",
        ),
        CheckConstraint(
            "num_nonnulls(bank_account_encrypted, bank_key_id, bank_account_last4, bank_ifsc, "
            "bank_account_holder) IN (0, 5)",
            name="bank_all_or_none",
        ),
        CheckConstraint(
            "status IN ('pending', 'terminated') "
            "OR (pan_hash IS NOT NULL AND bank_ifsc IS NOT NULL AND approved_at IS NOT NULL)",
            name="active_complete",
        ),
        CheckConstraint(
            "status NOT IN ('suspended', 'terminated') OR status_reason IS NOT NULL",
            name="status_reason",
        ),
        CheckConstraint("phone_e164 IS NOT NULL OR email IS NOT NULL", name="has_contact"),
        UniqueConstraint(
            "organization_id", "partner_code", name="uq_partners_organization_id_partner_code"
        ),
        UniqueConstraint("id", "organization_id", name="uq_partners_id_organization_id"),
        Index(
            "uq_partners_pan",
            "organization_id",
            "pan_hash",
            unique=True,
            postgresql_where=text("pan_hash IS NOT NULL"),
        ),
        Index(
            "uq_partners_aadhaar",
            "organization_id",
            "aadhaar_hash",
            unique=True,
            postgresql_where=text("aadhaar_hash IS NOT NULL"),
        ),
        Index(
            "uq_partners_rera",
            "organization_id",
            "rera_number",
            unique=True,
            postgresql_where=text("rera_number IS NOT NULL"),
        ),
        Index("ix_partners_status", "organization_id", "status"),
        Index("ix_partners_labels", "labels", postgresql_using="gin"),
        # One login per partner, and a login belongs to one partner (the partner portal).
        Index(
            "uq_partners_portal_user",
            "organization_id",
            "portal_user_id",
            unique=True,
            postgresql_where=text("portal_user_id IS NOT NULL"),
        ),
        Index(
            "ix_partners_source_manager",
            "organization_id",
            "source_manager_id",
            postgresql_where=text("source_manager_id IS NOT NULL"),
        ),
        Index(
            "ix_partners_locality",
            "organization_id",
            "locality",
            postgresql_where=text("locality IS NOT NULL"),
        ),
        Index(
            "ix_partners_postal_code",
            "organization_id",
            "postal_code",
            postgresql_where=text("postal_code IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org(index=False)  # led by ix_partners_status
    partner_code: Mapped[str] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(String(200))
    company_name: Mapped[str | None] = mapped_column(String(200))
    phone_e164: Mapped[str | None] = mapped_column(String(20))
    email: Mapped[str | None] = mapped_column(CITEXT)
    alternate_emails: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'"), default=list
    )
    alternate_phones: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'"), default=list
    )
    labels: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'"), default=list
    )
    source_manager_id: Mapped[uuid.UUID | None] = _user()
    # The person who signs in to the partner portal as this partner. Set by staff (partners:manage).
    portal_user_id: Mapped[uuid.UUID | None] = _user()
    # The percentage this partner earns when no commission rule of the project says otherwise.
    commission_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    existing_cp_code: Mapped[str | None] = mapped_column(String(40))
    date_of_birth: Mapped[date | None] = mapped_column(Date)
    address_line: Mapped[str | None] = mapped_column(String(300))
    locality: Mapped[str | None] = mapped_column(String(100))
    city: Mapped[str | None] = mapped_column(String(100))
    state: Mapped[str | None] = mapped_column(String(100))
    postal_code: Mapped[str | None] = mapped_column(String(10))
    lead_protection_days: Mapped[int] = mapped_column(Integer, server_default="30", default=30)
    rera_number: Mapped[str | None] = mapped_column(String(60))
    gst_number: Mapped[str | None] = mapped_column(String(15))
    pan_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    pan_key_id: Mapped[int | None] = mapped_column(SmallInteger)
    pan_hash: Mapped[str | None] = mapped_column(CHAR(64))
    pan_last4: Mapped[str | None] = mapped_column(CHAR(4))
    aadhaar_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    aadhaar_key_id: Mapped[int | None] = mapped_column(SmallInteger)
    aadhaar_hash: Mapped[str | None] = mapped_column(CHAR(64))
    aadhaar_last4: Mapped[str | None] = mapped_column(CHAR(4))
    tds_percent: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), server_default="0", default=Decimal(0)
    )
    bank_name: Mapped[str | None] = mapped_column(String(100))
    bank_account_holder: Mapped[str | None] = mapped_column(String(150))
    bank_account_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    bank_key_id: Mapped[int | None] = mapped_column(SmallInteger)
    bank_account_last4: Mapped[str | None] = mapped_column(CHAR(4))
    bank_ifsc: Mapped[str | None] = mapped_column(CHAR(11))
    status: Mapped[str] = mapped_column(String(10), server_default="pending", default="pending")
    status_reason: Mapped[str | None] = mapped_column(String(300))
    approved_by: Mapped[uuid.UUID | None] = _user()
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    created_by: Mapped[uuid.UUID | None] = _user()


class CommissionRule(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """How much commission a booking earns and when. Commissions copy these numbers, so an edit
    affects only commissions created afterwards."""

    __tablename__ = "commission_rules"
    __table_args__ = (
        CheckConstraint("rate_percent > 0 AND rate_percent <= 100", name="rate_percent"),
        CheckConstraint(f"basis IN ({_sql_list(BASES)})", name="basis"),
        CheckConstraint("gst_percent >= 0 AND gst_percent <= 100", name="gst_percent"),
        CheckConstraint("effective_to IS NULL OR effective_to > effective_from", name="period"),
        UniqueConstraint("project_id", "name", name="uq_commission_rules_project_id_name"),
        UniqueConstraint("id", "organization_id", name="uq_commission_rules_id_organization_id"),
        UniqueConstraint(
            "id",
            "project_id",
            "organization_id",
            name="uq_commission_rules_id_project_id_organization_id",
        ),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_commission_rules_project_id_projects",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(100))
    rate_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    basis: Mapped[str] = mapped_column(
        String(15), server_default="agreement_value", default="agreement_value"
    )
    gst_percent: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), server_default="0", default=Decimal(0)
    )
    is_default: Mapped[bool] = mapped_column(Boolean, server_default="false", default=False)
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
    created_by: Mapped[uuid.UUID | None] = _user()


class CommissionRuleTranche(UUIDPrimaryKeyMixin, Base):
    """One part of a rule's payout: a trigger and the share of the commission it releases."""

    __tablename__ = "commission_rule_tranches"
    __table_args__ = (
        CheckConstraint("seq > 0", name="seq"),
        CheckConstraint(f"trigger IN ({_sql_list(TRIGGERS)})", name="trigger"),
        CheckConstraint("trigger_value > 0 AND trigger_value <= 100", name="trigger_value"),
        CheckConstraint("share_percent > 0 AND share_percent <= 100", name="share_percent"),
        CheckConstraint(
            "(trigger = 'collection_percent') = (trigger_value IS NOT NULL)",
            name="trigger_value_needed",
        ),
        UniqueConstraint("rule_id", "seq", name="uq_commission_rule_tranches_rule_id_seq"),
        UniqueConstraint("rule_id", "label", name="uq_commission_rule_tranches_rule_id_label"),
        ForeignKeyConstraint(
            ["rule_id", "organization_id"],
            ["commission_rules.id", "commission_rules.organization_id"],
            ondelete="CASCADE",
            name="fk_commission_rule_tranches_rule_id_commission_rules",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    rule_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    seq: Mapped[int] = mapped_column(SmallInteger)
    label: Mapped[str] = mapped_column(String(80))
    trigger: Mapped[str] = mapped_column(String(20))
    trigger_value: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    share_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2))


class PartnerProject(Base):
    """Empanelment: the partner may work on the project, on its own rule or the project default."""

    __tablename__ = "partner_projects"
    __table_args__ = (
        PrimaryKeyConstraint("partner_id", "project_id", name="pk_partner_projects"),
        UniqueConstraint(
            "partner_id",
            "project_id",
            "organization_id",
            name="uq_partner_projects_partner_id_project_id_organization_id",
        ),
        ForeignKeyConstraint(
            ["partner_id", "organization_id"],
            ["partners.id", "partners.organization_id"],
            ondelete="CASCADE",
            name="fk_partner_projects_partner_id_partners",
        ),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_partner_projects_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["commission_rule_id", "project_id", "organization_id"],
            [
                "commission_rules.id",
                "commission_rules.project_id",
                "commission_rules.organization_id",
            ],
            name="fk_partner_projects_commission_rule_id_commission_rules",
        ),
        Index("ix_partner_projects_project", "project_id", postgresql_where=text("is_active")),
    )

    partner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    organization_id: Mapped[uuid.UUID] = _org()
    commission_rule_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default="true", default=True)
    created_by: Mapped[uuid.UUID | None] = _user()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class PartnerCommission(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "partner_commissions"
    __table_args__ = (Index("ix_partner_commissions_partner", "partner_id"),)

    organization_id: Mapped[uuid.UUID] = _org(index=False)
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    partner_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("partners.id", ondelete="CASCADE"), nullable=False
    )
    booking_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    rule_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    tranche_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    gross_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal("0")
    )
    tds_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal("0")
    )
    gst_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal("0")
    )
    net_payable: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal("0")
    )
    status: Mapped[str] = mapped_column(String(24), server_default="accrued", default="accrued")
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
