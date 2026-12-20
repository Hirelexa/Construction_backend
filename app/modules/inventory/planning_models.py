"""Inventory generation batches and mortgage register."""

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
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


def _project_fk(table: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["project_id", "organization_id"],
        ["projects.id", "projects.organization_id"],
        name=f"fk_{table}_project_id_projects",
        ondelete="CASCADE",
    )


class InventoryBatch(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "inventory_batches"
    __table_args__ = (
        _project_fk("inventory_batches"),
        UniqueConstraint("id", "organization_id", name="uq_inventory_batches_id_organization_id"),
        UniqueConstraint("project_id", "number", name="uq_inventory_batches_project_number"),
        CheckConstraint("cardinality(tower_ids) <= 50", name="tower_ids"),
        CheckConstraint("floor_from IS NULL OR floor_from > 0", name="floor_from"),
        CheckConstraint("floor_to IS NULL OR floor_to > 0", name="floor_to"),
        CheckConstraint(
            "floor_from IS NULL OR floor_to IS NULL OR floor_from <= floor_to", name="floor_range"
        ),
        CheckConstraint("unit_count >= 0", name="unit_count"),
        CheckConstraint("pending_checks >= 0", name="pending_checks"),
        CheckConstraint("jsonb_typeof(validation_result) = 'array'", name="validation_result"),
        CheckConstraint(
            "status IN ('draft', 'under_review', 'approved', 'superseded')", name="status"
        ),
        Index("ix_inventory_batches_project_status", "project_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    number: Mapped[int] = mapped_column(Integer)
    scope_label: Mapped[str] = mapped_column(String(120))
    tower_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default=text("'{}'"), default=list
    )
    floor_from: Mapped[int | None] = mapped_column(SmallInteger)
    floor_to: Mapped[int | None] = mapped_column(SmallInteger)
    source_baseline: Mapped[str] = mapped_column(String(80))
    configuration_version: Mapped[str | None] = mapped_column(String(40))
    baseline_version: Mapped[str] = mapped_column(String(20), default="V1.0", server_default="V1.0")
    unit_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    pending_checks: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")
    validation_result: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    validation_notes: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="draft", server_default="draft")


class Mortgage(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "mortgages"
    __table_args__ = (
        _project_fk("mortgages"),
        UniqueConstraint("id", "organization_id", name="uq_mortgages_id_organization_id"),
        UniqueConstraint("project_id", "number", name="uq_mortgages_project_number"),
        ForeignKeyConstraint(
            ["investment_id", "organization_id"],
            ["investments.id", "investments.organization_id"],
            name="fk_mortgages_investment_id_investments",
        ),
        ForeignKeyConstraint(
            ["legal_risk_id", "organization_id"],
            ["legal_risks.id", "legal_risks.organization_id"],
            name="fk_mortgages_legal_risk_id_legal_risks",
        ),
        CheckConstraint("mortgaged_value IS NULL OR mortgaged_value >= 0", name="mortgaged_value"),
        CheckConstraint(
            "mortgage_date IS NULL OR release_date IS NULL OR release_date >= mortgage_date",
            name="dates",
        ),
        CheckConstraint(
            "status IN ('draft', 'active', 'release_pending', 'released')", name="status"
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    number: Mapped[int] = mapped_column(Integer)
    purpose: Mapped[str] = mapped_column(String(120))
    lender: Mapped[str] = mapped_column(String(120))
    agreement_number: Mapped[str | None] = mapped_column(String(60))
    mortgaged_value: Mapped[Decimal | None] = mapped_column(Numeric(16, 2))
    mortgage_date: Mapped[date | None] = mapped_column(Date)
    release_date: Mapped[date | None] = mapped_column(Date)
    release_condition: Mapped[str] = mapped_column(String(200))
    release_document: Mapped[str | None] = mapped_column(String(200))
    approver: Mapped[str | None] = mapped_column(String(120))
    investment_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    legal_risk_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(20), default="draft", server_default="draft")


class MortgageUnit(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "mortgage_units"
    __table_args__ = (
        _project_fk("mortgage_units"),
        ForeignKeyConstraint(
            ["mortgage_id", "organization_id"],
            ["mortgages.id", "mortgages.organization_id"],
            name="fk_mortgage_units_mortgage_id_mortgages",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["unit_id", "organization_id"],
            ["units.id", "units.organization_id"],
            name="fk_mortgage_units_unit_id_units",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("mortgage_id", "unit_id", name="uq_mortgage_units_mortgage_unit"),
        Index(
            "uq_mortgage_units_active",
            "unit_id",
            unique=True,
            postgresql_where=text("released_at IS NULL"),
        ),
        Index("ix_mortgage_units_project", "project_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    mortgage_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    unit_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
