"""The lead tables that marketing reads: lead sources (the channels), intake keys and leads.

This is the foundation of the leads feature, not the feature: only the columns marketing needs are
here. The rest of the design (sub-sources, duplicates, activity, imports, assignment, the capture
path and the API) is in docs/LEADS_REQUIREMENTS.md and schema/leads.sql, and arrives by later
migrations that add to these tables. Marketing never imports these models; it reads the tables with
its own queries, like any module reading another module's data.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import CITEXT
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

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
SOURCE_KINDS = ("digital", "offline", "built_in")


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True, nullable=False
    )


class LeadSource(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A channel: Google Ads, Instagram, Hoarding, Walk-in. Organization-wide, shared by leads and
    marketing spend, so a channel added once is available to both."""

    __tablename__ = "lead_sources"
    __table_args__ = (
        CheckConstraint(f"kind IN ({_in(SOURCE_KINDS)})", name="kind"),
        UniqueConstraint("organization_id", "name", name="uq_lead_sources_organization_id_name"),
        UniqueConstraint("id", "organization_id", name="uq_lead_sources_id_organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    name: Mapped[str] = mapped_column(CITEXT)
    kind: Mapped[str] = mapped_column(String(20))
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    sort_order: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)


class IntakeKey(UUIDPrimaryKeyMixin, Base):
    """A secret that lets one outside system send leads for one source into one project. Only the
    hash is stored. An active key is what makes a digital channel "Connected"."""

    __tablename__ = "intake_keys"
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_intake_keys_id_organization_id"),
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
        Index("ix_intake_keys_project_source", "project_id", "source_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(80))
    key_prefix: Mapped[str] = mapped_column(String(12))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )


class Lead(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One person in one project, with the fields marketing counts. A lead is never hard deleted:
    ``archived_at`` hides it and ``anonymized_at`` erases the person, and both still count."""

    __tablename__ = "leads"
    __table_args__ = (
        CheckConstraint(f"status IN ({_in(LEAD_STATUSES)})", name="status"),
        CheckConstraint(f"qualification_status IN ({_in(QUALIFICATIONS)})", name="qualification"),
        CheckConstraint(f"rating IN ({_in(RATINGS)})", name="rating"),
        CheckConstraint("created_via IN ('manual', 'import', 'intake')", name="created_via"),
        CheckConstraint("site_visit_count >= 0", name="site_visit_count"),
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
            ["merged_into_id", "organization_id"],
            ["leads.id", "leads.organization_id"],
            name="fk_leads_merged_into_id_leads",
        ),
        Index("ix_leads_source_created", "project_id", "source_id", "created_at"),
        Index(
            "ix_leads_project_campaign_key",
            "project_id",
            "campaign_key",
            postgresql_where=text("campaign_key IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    lead_number: Mapped[int] = mapped_column(BigInteger)
    first_name: Mapped[str] = mapped_column(String(100), server_default="", default="")
    last_name: Mapped[str] = mapped_column(String(100), server_default="", default="")
    phone_e164: Mapped[str | None] = mapped_column(String(20))
    source_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    campaign: Mapped[str | None] = mapped_column(String(200))
    # Spend and leads are matched by campaign through one normalised key.
    campaign_key: Mapped[str | None] = mapped_column(
        String(200),
        Computed("lower(regexp_replace(btrim(campaign), '\\s+', ' ', 'g'))", persisted=True),
    )
    created_via: Mapped[str] = mapped_column(String(10), server_default="manual", default="manual")
    status: Mapped[str] = mapped_column(
        String(30), server_default="Not Contacted", default="Not Contacted"
    )
    qualification_status: Mapped[str] = mapped_column(
        String(30), server_default="Qualification Pending", default="Qualification Pending"
    )
    rating: Mapped[str | None] = mapped_column(String(10))
    site_visit_count: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    merged_into_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    anonymized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
