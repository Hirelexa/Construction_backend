"""Marketing plans: the funnel worked backwards from a month's net bookings.

A plan holds the exact ratios (numerator and denominator, never a rounded percentage), the pipeline
already in hand, the sales cycle and one budget line per channel. The computed funnel is stored with
the plan version so what was approved can always be read back; a version is never edited.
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
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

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


def _sql(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True, nullable=False
    )


def _user() -> Mapped[uuid.UUID | None]:
    return mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))


class MarketingPlan(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "marketing_plans"
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_marketing_plans_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["sales_plan_id", "project_id", "organization_id"],
            ["sales_plans.id", "sales_plans.project_id", "sales_plans.organization_id"],
            name="fk_marketing_plans_sales_plan_id_sales_plans",
        ),
        ForeignKeyConstraint(
            ["baseline_id", "organization_id"],
            ["marketing_plans.id", "marketing_plans.organization_id"],
            name="fk_marketing_plans_baseline_id_marketing_plans",
        ),
        UniqueConstraint("id", "organization_id", name="uq_marketing_plans_id_organization_id"),
        UniqueConstraint(
            "id", "project_id", "organization_id", name="uq_marketing_plans_id_project"
        ),
        CheckConstraint("extract(day FROM month) = 1", name="month"),
        CheckConstraint("version >= 1 AND target >= 0 AND cycle_days >= 0", name="counts"),
        CheckConstraint(f"status IN ({_sql(PLAN_STATES)})", name="status"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency"),
        # One live plan per sales plan and month.
        Index(
            "uq_marketing_plans_one_active",
            "sales_plan_id",
            "month",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        # A sales plan version makes each month's budget draft once, however often it is replayed.
        Index(
            "uq_marketing_plans_generated",
            "sales_plan_id",
            "month",
            "generated_from_version",
            unique=True,
            postgresql_where=text("generated_from_version IS NOT NULL"),
        ),
        Index("ix_marketing_plans_project", "project_id", "month", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    sales_plan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    month: Mapped[date] = mapped_column(Date)
    currency: Mapped[str] = mapped_column(String(3))
    target: Mapped[int] = mapped_column(Integer)
    rates: Mapped[dict[str, Any]] = mapped_column(JSONB)
    pipeline: Mapped[dict[str, Any]] = mapped_column(JSONB)
    cycle_days: Mapped[int] = mapped_column(Integer)
    funnel: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(15), server_default="draft", default="draft")
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    baseline_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    approval_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    generated_from_version: Mapped[int | None] = mapped_column(Integer)
    created_by: Mapped[uuid.UUID | None] = _user()
    submitted_by: Mapped[uuid.UUID | None] = _user()
    approved_by: Mapped[uuid.UUID | None] = _user()


class MarketingPlanChannel(UUIDPrimaryKeyMixin, Base):
    """One channel's share of the sales and its cost per lead. The shares of a plan add to 100."""

    __tablename__ = "marketing_plan_channels"
    __table_args__ = (
        ForeignKeyConstraint(
            ["plan_id", "project_id", "organization_id"],
            ["marketing_plans.id", "marketing_plans.project_id", "marketing_plans.organization_id"],
            ondelete="CASCADE",
            name="fk_marketing_plan_channels_plan_id_marketing_plans",
        ),
        UniqueConstraint("plan_id", "channel_id", name="uq_marketing_plan_channels_channel"),
        CheckConstraint("share >= 0 AND share <= 100 AND cpl >= 0", name="ranges"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    channel_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    share: Mapped[Decimal] = mapped_column(Numeric(11, 8))
    cpl: Mapped[Decimal] = mapped_column(Numeric(16, 2))
    paid: Mapped[bool] = mapped_column(Boolean)
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class MarketingPlanVersion(UUIDPrimaryKeyMixin, Base):
    """The plan and its computed funnel at one version. Never updated or deleted."""

    __tablename__ = "marketing_plan_versions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["plan_id", "project_id", "organization_id"],
            ["marketing_plans.id", "marketing_plans.project_id", "marketing_plans.organization_id"],
            ondelete="RESTRICT",
            name="fk_marketing_plan_versions_plan_id_marketing_plans",
        ),
        UniqueConstraint("plan_id", "version", name="uq_marketing_plan_versions_plan_version"),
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
