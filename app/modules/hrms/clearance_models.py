"""Safety clearances, worker gate passes and daily zone safety checklists (spec 5.7, 5.14, 7).

Migration 0073 is the source of truth. Every table carries ``organization_id`` with row level
security, and children link to their parents with composite foreign keys
``(parent_id, organization_id)`` like the rest of HRMS.

A missing induction or medical clearance is a warning, never a block: allocating a worker and
recording their attendance work as before.
"""

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

INDUCTION_STATUSES = ("pending", "passed", "expired")
MEDICAL_STATUSES = ("pending", "fit", "unfit", "expired")
GATE_PASS_STATUSES = ("active", "suspended", "expired", "revoked")
CHECK_ITEM_STATUSES = ("pass", "fail")
CHECKLIST_STATUSES = ("pass", "action_required")


def _sql_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)


def _child_fk(
    table: str, column: str, parent: str, *, ondelete: str = "CASCADE"
) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        [column, "organization_id"],
        [f"{parent}.id", f"{parent}.organization_id"],
        ondelete=ondelete,
        name=f"fk_{table}_{column}_{parent}",
    )


class WorkerSafetyClearance(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One worker's safety readiness on one project: induction, medical fitness and PPE."""

    __tablename__ = "worker_safety_clearances"
    __table_args__ = (
        CheckConstraint(f"induction_status IN ({_sql_in(INDUCTION_STATUSES)})", name="induction"),
        CheckConstraint(f"medical_fitness IN ({_sql_in(MEDICAL_STATUSES)})", name="medical"),
        UniqueConstraint("worker_id", "project_id", name="uq_worker_safety_clearances_worker"),
        _child_fk("worker_safety_clearances", "worker_id", "contractor_workers"),
        _child_fk("worker_safety_clearances", "project_id", "projects"),
        Index("ix_worker_safety_clearances_organization_id", "organization_id"),
        Index("ix_worker_safety_clearances_project_id", "project_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    worker_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    induction_status: Mapped[str] = mapped_column(
        String(10), default="pending", server_default="pending"
    )
    induction_date: Mapped[date | None] = mapped_column(Date)
    medical_fitness: Mapped[str] = mapped_column(
        String(10), default="pending", server_default="pending"
    )
    medical_valid_to: Mapped[date | None] = mapped_column(Date)
    ppe_issued: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    ppe_items: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    ppe_issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WorkerGatePass(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A scannable pass that lets a worker through a project's gate between two dates. A worker
    holds at most one active pass per project."""

    __tablename__ = "worker_gate_passes"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(GATE_PASS_STATUSES)})", name="status"),
        CheckConstraint("valid_to >= valid_from", name="date_order"),
        UniqueConstraint("organization_id", "pass_number", name="uq_worker_gate_passes_number"),
        UniqueConstraint("qr_token", name="uq_worker_gate_passes_qr_token"),
        _child_fk("worker_gate_passes", "worker_id", "contractor_workers"),
        _child_fk("worker_gate_passes", "project_id", "projects"),
        _child_fk("worker_gate_passes", "work_site_id", "work_sites", ondelete="RESTRICT"),
        Index("ix_worker_gate_passes_organization_id", "organization_id"),
        Index("ix_worker_gate_passes_worker_id", "worker_id"),
        Index(
            "uq_worker_gate_passes_active",
            "worker_id",
            "project_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    worker_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    work_site_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    pass_number: Mapped[str] = mapped_column(String(30))
    qr_token: Mapped[str] = mapped_column(String(64))
    valid_from: Mapped[date] = mapped_column(Date)
    valid_to: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(12), default="active", server_default="active")
    issued_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoke_reason: Mapped[str | None] = mapped_column(String(300))


class SiteSafetyChecklist(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A daily safety inspection of a tower or zone. Each item passes or fails; a failed item names
    who will fix it and how. Any failure makes the whole checklist ``action_required``."""

    __tablename__ = "site_safety_checklists"
    __table_args__ = (
        CheckConstraint(f"overall_status IN ({_sql_in(CHECKLIST_STATUSES)})", name="overall"),
        _child_fk("site_safety_checklists", "project_id", "projects"),
        _child_fk("site_safety_checklists", "work_site_id", "work_sites"),
        _child_fk("site_safety_checklists", "location_id", "site_locations", ondelete="RESTRICT"),
        Index("ix_site_safety_checklists_organization_id", "organization_id"),
        Index("ix_site_safety_checklists_site_date", "work_site_id", "check_date"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    work_site_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    location_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    check_date: Mapped[date] = mapped_column(Date)
    checklist_title: Mapped[str] = mapped_column(String(150))
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    overall_status: Mapped[str] = mapped_column(String(20))
    submitted_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
