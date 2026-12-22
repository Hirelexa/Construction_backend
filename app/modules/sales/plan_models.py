"""Sales plans: a header, its monthly lines, immutable version snapshots and fulfilment links.

A plan is what the project means to sell by tower and month. It never holds a flat: a real booking
replaces the matching assumption through a fulfilment link and the variance stays visible. When a
plan is activated, its tower and month totals are published to ``sales_targets`` (the legacy table
keeps the same meaning), and those rows then belong to the plan until it is superseded.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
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
from sqlalchemy.dialects.postgresql import JSONB, ExcludeConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

PLAN_METHODS = ("units", "value", "area", "tower", "configuration", "specific")
PLAN_STATES = (
    "draft",
    "submitted",
    "returned",
    "approved",
    "active",
    "completed",
    "superseded",
    "cancelled",
    "rejected",
)
ALLOCATION_KINDS = ("salesperson", "channel_partner")
EXCLUSION_REASONS = (
    "owner_reserved",
    "litigation",
    "design_hold",
    "management_hold",
    "handed_over",
    "not_for_sale",
    "other",
)
MATCH_KINDS = ("exact_unit", "tower_configuration", "tower", "unmatched")
LINK_STATES = ("matched", "cancelled")


def _sql(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True, nullable=False
    )


def _user() -> Mapped[uuid.UUID | None]:
    return mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))


class SalesPlan(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "sales_plans"
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_sales_plans_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["baseline_id", "organization_id"],
            ["sales_plans.id", "sales_plans.organization_id"],
            name="fk_sales_plans_baseline_id_sales_plans",
        ),
        UniqueConstraint("id", "organization_id", name="uq_sales_plans_id_organization_id"),
        UniqueConstraint("id", "project_id", "organization_id", name="uq_sales_plans_id_project"),
        CheckConstraint("date_from <= date_to", name="range"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint(f"status IN ({_sql(PLAN_STATES)})", name="status"),
        CheckConstraint(f"method IN ({_sql(PLAN_METHODS)})", name="method"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency"),
        # Two active plans of one project may not cover the same days.
        ExcludeConstraint(
            ("project_id", "="),
            (text("daterange(date_from, date_to, '[]')"), "&&"),
            where=text("status = 'active'"),
            using="gist",
            name="ex_sales_plans_active_no_overlap",
        ),
        Index("ix_sales_plans_project", "project_id", "date_from", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(160))
    date_from: Mapped[date] = mapped_column(Date)
    date_to: Mapped[date] = mapped_column(Date)
    currency: Mapped[str] = mapped_column(String(3))
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"))
    method: Mapped[str] = mapped_column(String(15))
    scenario_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(15), server_default="draft", default="draft")
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    baseline_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    approval_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID | None] = _user()
    submitted_by: Mapped[uuid.UUID | None] = _user()
    approved_by: Mapped[uuid.UUID | None] = _user()
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SalesPlanLine(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "sales_plan_lines"
    __table_args__ = (
        ForeignKeyConstraint(
            ["plan_id", "project_id", "organization_id"],
            ["sales_plans.id", "sales_plans.project_id", "sales_plans.organization_id"],
            ondelete="CASCADE",
            name="fk_sales_plan_lines_plan_id_sales_plans",
        ),
        ForeignKeyConstraint(
            ["tower_id", "organization_id"],
            ["towers.id", "towers.organization_id"],
            name="fk_sales_plan_lines_tower_id_towers",
        ),
        ForeignKeyConstraint(
            ["payment_plan_id", "organization_id"],
            ["payment_plans.id", "payment_plans.organization_id"],
            name="fk_sales_plan_lines_payment_plan_id_payment_plans",
        ),
        CheckConstraint("extract(day FROM month) = 1", name="month"),
        CheckConstraint("quantity >= 1", name="quantity"),
        CheckConstraint("area_per_unit_sqft >= 0 AND rate_per_sqft >= 0", name="area_rate"),
        CheckConstraint("premium_per_unit >= 0 AND discount_per_unit >= 0", name="adjustments"),
        CheckConstraint("sales_value >= 0", name="sales_value"),
        Index("ix_sales_plan_lines_plan", "plan_id", "month", "tower_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    position: Mapped[int] = mapped_column(SmallInteger)
    month: Mapped[date] = mapped_column(Date)
    tower_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    unit_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    unit_type_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    quantity: Mapped[int] = mapped_column(Integer)
    area_per_unit_sqft: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    rate_per_sqft: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    premium_per_unit: Mapped[Decimal] = mapped_column(Numeric(16, 2), server_default="0")
    discount_per_unit: Mapped[Decimal] = mapped_column(Numeric(16, 2), server_default="0")
    payment_plan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    assignee_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    channel_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    sales_value: Mapped[Decimal] = mapped_column(Numeric(18, 2))


class SalesPlanVersion(UUIDPrimaryKeyMixin, Base):
    """What a plan said at one version. Never updated or deleted (a trigger refuses both)."""

    __tablename__ = "sales_plan_versions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["plan_id", "project_id", "organization_id"],
            ["sales_plans.id", "sales_plans.project_id", "sales_plans.organization_id"],
            ondelete="RESTRICT",
            name="fk_sales_plan_versions_plan_id_sales_plans",
        ),
        UniqueConstraint("plan_id", "version", name="uq_sales_plan_versions_plan_version"),
        CheckConstraint("version >= 1", name="version"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(15))
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_by: Mapped[uuid.UUID | None] = _user()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SalesPlanFulfilment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A booking that replaced part of a plan: which line it matched and how well. A cancelled
    booking keeps its row, marked cancelled, so the history stays."""

    __tablename__ = "sales_plan_fulfilments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["plan_id", "project_id", "organization_id"],
            ["sales_plans.id", "sales_plans.project_id", "sales_plans.organization_id"],
            ondelete="CASCADE",
            name="fk_sales_plan_fulfilments_plan_id_sales_plans",
        ),
        ForeignKeyConstraint(
            ["booking_id", "project_id", "organization_id"],
            ["bookings.id", "bookings.project_id", "bookings.organization_id"],
            ondelete="CASCADE",
            name="fk_sales_plan_fulfilments_booking_id_bookings",
        ),
        ForeignKeyConstraint(
            ["line_id"], ["sales_plan_lines.id"], ondelete="SET NULL", name="fk_fulfilment_line"
        ),
        UniqueConstraint("plan_id", "booking_id", name="uq_sales_plan_fulfilments_booking"),
        CheckConstraint(f"match_kind IN ({_sql(MATCH_KINDS)})", name="match_kind"),
        CheckConstraint(f"state IN ({_sql(LINK_STATES)})", name="state"),
        Index("ix_sales_plan_fulfilments_plan", "plan_id", "month", "tower_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    booking_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    line_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    tower_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    month: Mapped[date] = mapped_column(Date)
    match_kind: Mapped[str] = mapped_column(String(20))
    state: Mapped[str] = mapped_column(String(10), server_default="matched", default="matched")
    agreement_value: Mapped[Decimal] = mapped_column(Numeric(16, 2), server_default="0")
    assignee_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    channel_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class SalesPlanAllocation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """What one salesperson or channel partner is asked to sell in one month of a draft plan. The
    party is a user or a partner (checked by the service); the plan's month total is the ceiling."""

    __tablename__ = "sales_plan_allocations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["plan_id", "project_id", "organization_id"],
            ["sales_plans.id", "sales_plans.project_id", "sales_plans.organization_id"],
            ondelete="CASCADE",
            name="fk_sales_plan_allocations_plan_id_sales_plans",
        ),
        UniqueConstraint(
            "plan_id", "month", "party_kind", "party_id", name="uq_sales_plan_allocations_party"
        ),
        CheckConstraint(f"party_kind IN ({_sql(ALLOCATION_KINDS)})", name="party_kind"),
        CheckConstraint("extract(day FROM month) = 1", name="month"),
        CheckConstraint("units >= 0 AND value >= 0", name="amounts"),
        Index("ix_sales_plan_allocations_plan", "plan_id", "month"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    month: Mapped[date] = mapped_column(Date)
    party_kind: Mapped[str] = mapped_column(String(15))
    party_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    units: Mapped[int] = mapped_column(Integer)
    value: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    created_by: Mapped[uuid.UUID | None] = _user()


class SalesPlanExclusion(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A unit the plan does not count on selling, and why (inventory held back from the plan)."""

    __tablename__ = "sales_plan_exclusions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["plan_id", "project_id", "organization_id"],
            ["sales_plans.id", "sales_plans.project_id", "sales_plans.organization_id"],
            ondelete="CASCADE",
            name="fk_sales_plan_exclusions_plan_id_sales_plans",
        ),
        ForeignKeyConstraint(
            ["unit_id", "organization_id"],
            ["units.id", "units.organization_id"],
            name="fk_sales_plan_exclusions_unit_id_units",
        ),
        UniqueConstraint("plan_id", "unit_id", name="uq_sales_plan_exclusions_unit"),
        CheckConstraint(f"reason IN ({_sql(EXCLUSION_REASONS)})", name="reason"),
        Index("ix_sales_plan_exclusions_plan", "plan_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    unit_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    reason: Mapped[str] = mapped_column(String(20))
    note: Mapped[str | None] = mapped_column(String(300))
    created_by: Mapped[uuid.UUID | None] = _user()
