"""The slice of Sales that Owners needs: leads and bookings.

Design reference: schema/leads.sql and schema/sales.sql. The Leads and Sales modules are not built
yet, so only the columns Owners reads are defined here, copied from those files, together with the
links that exist today. When those modules arrive they extend these tables with ``ALTER TABLE``
(more lead columns, the opportunity and cost sheet links on a booking) and take this file over.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import CITEXT
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

BOOKING_STATUSES = ("booked", "registered", "cancelled")


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True, nullable=False
    )


class LeadSource(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A managed list of where leads come from (schema/leads.sql), e.g. 'Google Ads', 'Walk-in'."""

    __tablename__ = "lead_sources"
    __table_args__ = (
        CheckConstraint("kind IN ('digital', 'offline', 'built_in')", name="kind"),
        UniqueConstraint("organization_id", "name", name="uq_lead_sources_organization_id_name"),
        UniqueConstraint("id", "organization_id", name="uq_lead_sources_id_organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    name: Mapped[str] = mapped_column(CITEXT)
    kind: Mapped[str] = mapped_column(String(20))
    is_active: Mapped[bool] = mapped_column(server_default=text("true"), default=True)
    sort_order: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)


class Lead(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One row per person per project (schema/leads.sql). Owners only links to it and shows it."""

    __tablename__ = "leads"
    __table_args__ = (
        CheckConstraint(
            "phone_e164 IS NOT NULL OR email IS NOT NULL OR anonymized_at IS NOT NULL",
            name="has_contact",
        ),
        UniqueConstraint(
            "organization_id", "lead_number", name="uq_leads_organization_id_lead_number"
        ),
        UniqueConstraint("id", "organization_id", name="uq_leads_id_organization_id"),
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
        Index(
            "uq_leads_phone",
            "project_id",
            "phone_e164",
            unique=True,
            postgresql_where=text("phone_e164 IS NOT NULL AND anonymized_at IS NULL"),
        ),
        Index("ix_leads_keyset", "project_id", text("created_at DESC"), text("id DESC")),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    lead_number: Mapped[int] = mapped_column(BigInteger)
    first_name: Mapped[str] = mapped_column(String(100), server_default="", default="")
    last_name: Mapped[str] = mapped_column(String(100), server_default="", default="")
    email: Mapped[str | None] = mapped_column(CITEXT)
    phone_e164: Mapped[str | None] = mapped_column(String(20))
    source_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(
        String(30), server_default="Not Contacted", default="Not Contacted"
    )
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    anonymized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(server_default="1", default=1)


class Booking(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A flat sold to a buyer (schema/sales.sql). Pricing and cancelling belong to Sales."""

    __tablename__ = "bookings"
    __table_args__ = (
        CheckConstraint("status IN ('booked', 'registered', 'cancelled')", name="status"),
        CheckConstraint("base_price >= 0", name="base_price"),
        CheckConstraint("floor_rise_amount >= 0", name="floor_rise_amount"),
        CheckConstraint("view_charge_amount >= 0", name="view_charge_amount"),
        CheckConstraint("parking_amount >= 0", name="parking_amount"),
        CheckConstraint("other_charges_amount >= 0", name="other_charges_amount"),
        CheckConstraint("discount_amount >= 0", name="discount_amount"),
        CheckConstraint("token_amount >= 0", name="token_amount"),
        CheckConstraint("agreement_value > 0", name="agreement_positive"),
        CheckConstraint("token_amount <= agreement_value", name="token_within_value"),
        CheckConstraint("(status = 'registered') = (registered_on IS NOT NULL)", name="registered"),
        CheckConstraint(
            "(status = 'cancelled') = (cancelled_at IS NOT NULL)"
            " AND (status <> 'cancelled' OR cancel_reason IS NOT NULL)",
            name="cancelled",
        ),
        UniqueConstraint(
            "project_id", "booking_number", name="uq_bookings_project_id_booking_number"
        ),
        UniqueConstraint("id", "organization_id", name="uq_bookings_id_organization_id"),
        UniqueConstraint("id", "project_id", "organization_id", name="uq_bookings_id_project"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_bookings_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["unit_id", "project_id", "organization_id"],
            ["units.id", "units.project_id", "units.organization_id"],
            name="fk_bookings_unit_id_units",
        ),
        ForeignKeyConstraint(
            ["lead_id", "project_id", "organization_id"],
            ["leads.id", "leads.project_id", "leads.organization_id"],
            name="fk_bookings_lead_id_leads",
        ),
        Index(
            "uq_bookings_one_live_per_unit",
            "unit_id",
            unique=True,
            postgresql_where=text("status <> 'cancelled'"),
        ),
        Index("ix_bookings_project_status", "project_id", "status"),
        Index("ix_bookings_keyset", "project_id", text("booked_on DESC"), text("id DESC")),
        Index(
            "ix_bookings_executive",
            "sales_executive_id",
            text("booked_on DESC"),
            postgresql_where=text("status <> 'cancelled'"),
        ),
        Index("ix_bookings_lead", "lead_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    booking_number: Mapped[int] = mapped_column(BigInteger)
    unit_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    opportunity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)  # link added with Sales
    cost_sheet_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)  # link added with Sales
    status: Mapped[str] = mapped_column(String(10), server_default="booked", default="booked")
    booked_on: Mapped[date] = mapped_column(Date)
    sales_executive_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    buyer_name: Mapped[str] = mapped_column(String(200))
    buyer_phone_e164: Mapped[str | None] = mapped_column(String(20))
    buyer_email: Mapped[str | None] = mapped_column(CITEXT)
    base_price: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    floor_rise_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal(0)
    )
    view_charge_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal(0)
    )
    parking_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal(0)
    )
    other_charges_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal(0)
    )
    discount_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal(0)
    )
    agreement_value: Mapped[Decimal] = mapped_column(
        Numeric(14, 2),
        Computed(
            "base_price + floor_rise_amount + view_charge_amount + parking_amount"
            " + other_charges_amount - discount_amount",
            persisted=True,
        ),
    )
    token_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal(0)
    )
    registered_on: Mapped[date | None] = mapped_column(Date)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    cancel_reason: Mapped[str | None] = mapped_column(String(300))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    version: Mapped[int] = mapped_column(server_default="1", default=1)
