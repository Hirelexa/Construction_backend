"""Configurable Tower & Unit Milestone Template and Unit Milestone models (S19, S20)."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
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
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.modules.inventory.models import MILESTONE_TRIGGER_TYPES

UNIT_MILESTONE_STATUSES = ("yet_to_start", "in_progress", "submitted", "approved", "rejected")


def _sql(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True, nullable=False
    )


def _user() -> Mapped[uuid.UUID | None]:
    return mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))


class MilestoneTemplate(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Configurable M01..M12+ project/tower milestone template (never hardcoded slab counts)."""

    __tablename__ = "milestone_templates"
    __table_args__ = (
        CheckConstraint("char_length(name) BETWEEN 1 AND 120", name="name"),
        CheckConstraint("total_slabs >= 0 AND total_slabs <= 250", name="total_slabs"),
        UniqueConstraint("project_id", "name", name="uq_milestone_templates_project_id_name"),
        UniqueConstraint("id", "organization_id", name="uq_milestone_templates_id_org"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_milestone_templates_project_id_projects",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(String(500), server_default="", default="")
    total_slabs: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)
    is_default: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    created_by: Mapped[uuid.UUID | None] = _user()


class MilestoneTemplateItem(UUIDPrimaryKeyMixin, Base):
    """Individual milestone definition inside a template supporting all 5 trigger types."""

    __tablename__ = "milestone_template_items"
    __table_args__ = (
        CheckConstraint("seq > 0", name="seq"),
        CheckConstraint("char_length(code) BETWEEN 1 AND 20", name="code"),
        CheckConstraint("char_length(name) BETWEEN 1 AND 120", name="name"),
        CheckConstraint(f"trigger_type IN ({_sql(MILESTONE_TRIGGER_TYPES)})", name="trigger_type"),
        CheckConstraint("default_percent >= 0 AND default_percent <= 100", name="default_percent"),
        CheckConstraint("due_in_days >= 0", name="due_in_days"),
        UniqueConstraint("template_id", "seq", name="uq_milestone_template_items_tpl_seq"),
        UniqueConstraint("template_id", "code", name="uq_milestone_template_items_tpl_code"),
        ForeignKeyConstraint(
            ["template_id", "organization_id"],
            ["milestone_templates.id", "milestone_templates.organization_id"],
            ondelete="CASCADE",
            name="fk_milestone_template_items_template_id_milestone_templates",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    template_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    seq: Mapped[int] = mapped_column(SmallInteger)
    code: Mapped[str] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(String(120))
    trigger_type: Mapped[str] = mapped_column(String(30))
    default_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), server_default="0", default=0)
    due_in_days: Mapped[int] = mapped_column(SmallInteger, server_default="7", default=7)
    requires_evidence: Mapped[bool] = mapped_column(
        Boolean, server_default=text("true"), default=True
    )
    slab_number: Mapped[int | None] = mapped_column(SmallInteger)


class UnitMilestone(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Per-unit completion milestone (e.g. M09 Flooring, M10 Painting) tracked independently from
    tower-level slabs."""

    __tablename__ = "unit_milestones"
    __table_args__ = (
        CheckConstraint("seq > 0", name="seq"),
        CheckConstraint("char_length(code) BETWEEN 1 AND 20", name="code"),
        CheckConstraint("char_length(name) BETWEEN 1 AND 120", name="name"),
        CheckConstraint(f"trigger_type IN ({_sql(MILESTONE_TRIGGER_TYPES)})", name="trigger_type"),
        CheckConstraint(f"status IN ({_sql(UNIT_MILESTONE_STATUSES)})", name="status"),
        UniqueConstraint("unit_id", "seq", name="uq_unit_milestones_unit_id_seq"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_unit_milestones_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["tower_id", "organization_id"],
            ["towers.id", "towers.organization_id"],
            ondelete="CASCADE",
            name="fk_unit_milestones_tower_id_towers",
        ),
        ForeignKeyConstraint(
            ["unit_id", "organization_id"],
            ["units.id", "units.organization_id"],
            ondelete="CASCADE",
            name="fk_unit_milestones_unit_id_units",
        ),
        Index("ix_unit_milestones_tower_unit", "tower_id", "unit_id", "seq"),
        Index("ix_unit_milestones_status", "project_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    tower_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    unit_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    template_item_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    seq: Mapped[int] = mapped_column(SmallInteger)
    code: Mapped[str] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(String(120))
    trigger_type: Mapped[str] = mapped_column(
        String(30), server_default="unit_construction", default="unit_construction"
    )
    status: Mapped[str] = mapped_column(
        String(20), server_default="yet_to_start", default="yet_to_start"
    )
    baseline_date: Mapped[date | None] = mapped_column(Date)
    revised_forecast_date: Mapped[date | None] = mapped_column(Date)
    actual_approved_date: Mapped[date | None] = mapped_column(Date)
    submitted_by: Mapped[uuid.UUID | None] = _user()
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_by: Mapped[uuid.UUID | None] = _user()
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rejection_reason: Mapped[str | None] = mapped_column(String(500))
    evidence_doc_ids: Mapped[list[str]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb"), default=list
    )
