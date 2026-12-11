"""Marketing assets and spend. Channels are the organization's lead sources, and every lead count
and cost number is computed from leads and spend when it is read, so no total is ever stored.

Design reference: schema/marketing.sql (migrations are the truth). Spend is a record: channel, date
and amount never change after creation; a wrong entry is voided with a reason and a new one added.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Computed,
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
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

ORIGINS = ("manual", "invoice", "synced")
CONTENT_TYPES = ("application/pdf", "image/png", "image/jpeg")
MAX_AMOUNT = Decimal("1000000000")
MAX_FILE_BYTES = 10 * 1024 * 1024


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True, nullable=False
    )


class SpendEntry(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "spend_entries"
    __table_args__ = (
        CheckConstraint(f"amount > 0 AND amount <= {MAX_AMOUNT}", name="amount"),
        CheckConstraint("origin IN ('manual', 'invoice', 'synced')", name="origin"),
        CheckConstraint("origin <> 'synced' OR external_ref IS NOT NULL", name="synced_needs_ref"),
        CheckConstraint(
            "(voided_at IS NULL AND void_reason IS NULL)"
            " OR (voided_at IS NOT NULL AND void_reason IS NOT NULL)",
            name="void_complete",
        ),
        UniqueConstraint("id", "organization_id", name="uq_spend_entries_id_organization_id"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_spend_entries_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["source_id", "organization_id"],
            ["lead_sources.id", "lead_sources.organization_id"],
            name="fk_spend_entries_source_id_lead_sources",
        ),
        # A connector re-sending the same entry changes nothing.
        Index(
            "uq_spend_external_ref",
            "project_id",
            "source_id",
            "external_ref",
            unique=True,
            postgresql_where=text("external_ref IS NOT NULL"),
        ),
        # A repeated request with the same Idempotency-Key returns the first result.
        Index(
            "uq_spend_idempotency",
            "organization_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        # Totals per channel and period. Voided entries are not in the index.
        Index(
            "ix_spend_project_source_date",
            "project_id",
            "source_id",
            "spend_date",
            postgresql_where=text("voided_at IS NULL"),
        ),
        Index(
            "ix_spend_project_campaign",
            "project_id",
            "campaign_key",
            "spend_date",
            postgresql_where=text("voided_at IS NULL AND campaign_key IS NOT NULL"),
        ),
        # Keyset order for the log: newest first, read backwards.
        Index("ix_spend_keyset", "project_id", "spend_date", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    spend_date: Mapped[date] = mapped_column(Date)
    campaign: Mapped[str | None] = mapped_column(String(200))
    campaign_key: Mapped[str | None] = mapped_column(
        String(200),
        Computed("lower(regexp_replace(btrim(campaign), '\\s+', ' ', 'g'))", persisted=True),
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    origin: Mapped[str] = mapped_column(String(10))
    external_ref: Mapped[str | None] = mapped_column(String(200))
    idempotency_key: Mapped[str | None] = mapped_column(String(100))
    request_hash: Mapped[str | None] = mapped_column(String(64))
    note: Mapped[str | None] = mapped_column(String(500))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    created_by_label: Mapped[str] = mapped_column(String(150))
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    voided_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    void_reason: Mapped[str | None] = mapped_column(String(300))
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)


class SpendAttachment(UUIDPrimaryKeyMixin, Base):
    """Invoice and receipt files. Only metadata is here; the bytes are in object storage."""

    __tablename__ = "spend_attachments"
    __table_args__ = (
        CheckConstraint(
            "content_type IN ('application/pdf', 'image/png', 'image/jpeg')", name="content_type"
        ),
        CheckConstraint(f"size_bytes > 0 AND size_bytes <= {MAX_FILE_BYTES}", name="size_bytes"),
        ForeignKeyConstraint(
            ["spend_entry_id", "organization_id"],
            ["spend_entries.id", "spend_entries.organization_id"],
            ondelete="RESTRICT",
            name="fk_spend_attachments_spend_entry_id_spend_entries",
        ),
        Index(
            "ix_spend_attachments_entry",
            "spend_entry_id",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "ix_spend_attachments_purge",
            "deleted_at",
            postgresql_where=text("deleted_at IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    spend_entry_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    file_name: Mapped[str] = mapped_column(String(255))  # display only, never used as a path
    content_type: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(String(300), unique=True)  # generated by the server
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    asset_group_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    title: Mapped[str | None] = mapped_column(String(200))
    asset_type: Mapped[str] = mapped_column(String(30), server_default="brochure", default="brochure")
    version_number: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    is_current: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    approval_status: Mapped[str] = mapped_column(
        String(24), server_default="approved", default="approved"
    )
    valid_from: Mapped[date | None] = mapped_column(Date)
    valid_until: Mapped[date | None] = mapped_column(Date)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )


class AdChannelConnection(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "ad_channel_connections"

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    platform: Mapped[str] = mapped_column(String(40), nullable=False)
    account_ref: Mapped[str] = mapped_column(String(160), nullable=False)
    status: Mapped[str] = mapped_column(String(24), server_default="connected", default="connected")
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    credentials_encrypted: Mapped[str | None] = mapped_column(Text)


class MarketingAsset(UUIDPrimaryKeyMixin, Base):
    """A project-scoped brochure or image used by the marketing team."""

    __tablename__ = "marketing_assets"
    __table_args__ = (
        CheckConstraint(
            "content_type IN ('application/pdf', 'image/png', 'image/jpeg')", name="content_type"
        ),
        CheckConstraint(f"size_bytes > 0 AND size_bytes <= {MAX_FILE_BYTES}", name="size_bytes"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_marketing_assets_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["source_id", "organization_id"],
            ["lead_sources.id", "lead_sources.organization_id"],
            ondelete="RESTRICT",
            name="fk_marketing_assets_source_id_lead_sources",
        ),
        Index(
            "ix_marketing_assets_project_created",
            "project_id",
            text("created_at DESC"),
            text("id DESC"),
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "ix_marketing_assets_source_created",
            "source_id",
            text("created_at DESC"),
            text("id DESC"),
            postgresql_where=text("deleted_at IS NULL AND source_id IS NOT NULL"),
        ),
        Index(
            "ix_marketing_assets_purge",
            "deleted_at",
            postgresql_where=text("deleted_at IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    # The channel this asset belongs to; null for a project-wide asset uploaded before channels had
    # their own.
    source_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    file_name: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(String(300), unique=True)
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    asset_group_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    title: Mapped[str | None] = mapped_column(String(200))
    asset_type: Mapped[str] = mapped_column(String(30), server_default="brochure", default="brochure")
    version_number: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    is_current: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    approval_status: Mapped[str] = mapped_column(
        String(24), server_default="approved", default="approved"
    )
    valid_from: Mapped[date | None] = mapped_column(Date)
    valid_until: Mapped[date | None] = mapped_column(Date)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )


class AdChannelConnection(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "ad_channel_connections"

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    platform: Mapped[str] = mapped_column(String(40), nullable=False)
    account_ref: Mapped[str] = mapped_column(String(160), nullable=False)
    status: Mapped[str] = mapped_column(String(24), server_default="connected", default="connected")
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    credentials_encrypted: Mapped[str | None] = mapped_column(Text)
