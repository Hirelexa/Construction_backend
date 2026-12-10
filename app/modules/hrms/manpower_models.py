"""Manpower plans, manpower requisitions and worker transfers (spec 5.6 HR-WFM-001, 7 SITE-006/007).

Migration 0073 is the source of truth. Every table carries ``organization_id`` with row level
security and links to its parents with composite foreign keys ``(parent_id, organization_id)``.
Approving a transfer ends the old allocation the day before the new one starts, in one commit, so
the non-overlap exclusion constraint on ``worker_allocations`` never fires.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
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
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

PLAN_STATUSES = ("active", "closed")
REQUISITION_STATUSES = ("pending", "approved", "rejected", "fulfilled", "cancelled")
REQUISITION_PRIORITIES = ("low", "medium", "high", "urgent")
FULFILLMENT_MODES = ("employee", "contractor", "undecided")
TRANSFER_STATUSES = ("requested", "approved", "rejected", "cancelled")


def _sql_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)


def _fk(
    table: str, column: str, parent: str, *, ondelete: str = "RESTRICT"
) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        [column, "organization_id"],
        [f"{parent}.id", f"{parent}.organization_id"],
        ondelete=ondelete,
        name=f"fk_{table}_{column}_{parent}",
    )


class ManpowerPlan(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """How many workers of one trade (and skill level) a project or site needs, and when."""

    __tablename__ = "manpower_plans"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(PLAN_STATUSES)})", name="status"),
        CheckConstraint("required_count > 0", name="required_count"),
        CheckConstraint("end_date IS NULL OR end_date >= start_date", name="date_order"),
        CheckConstraint(
            "estimated_daily_cost IS NULL OR estimated_daily_cost >= 0", name="estimated_cost"
        ),
        UniqueConstraint("id", "organization_id", name="uq_manpower_plans_id_organization_id"),
        _fk("manpower_plans", "project_id", "projects", ondelete="CASCADE"),
        _fk("manpower_plans", "work_site_id", "work_sites"),
        _fk("manpower_plans", "activity_id", "construction_activities"),
        _fk("manpower_plans", "trade_id", "trades"),
        _fk("manpower_plans", "shift_id", "hrms_shifts"),
        Index("ix_manpower_plans_organization_id", "organization_id"),
        Index("ix_manpower_plans_project_id", "project_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    work_site_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    activity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    trade_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    skill_level: Mapped[str | None] = mapped_column(String(30))
    required_count: Mapped[int] = mapped_column(Integer)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    shift_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    estimated_daily_cost: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    status: Mapped[str] = mapped_column(String(12), default="active", server_default="active")
    created_by_account: Mapped[uuid.UUID] = mapped_column(Uuid)


class ManpowerRequisition(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A site's request for more workers of a trade. HR approves, rejects or marks it fulfilled."""

    __tablename__ = "manpower_requisitions"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(REQUISITION_STATUSES)})", name="status"),
        CheckConstraint(f"priority IN ({_sql_in(REQUISITION_PRIORITIES)})", name="priority"),
        CheckConstraint(
            f"fulfillment_mode IN ({_sql_in(FULFILLMENT_MODES)})", name="fulfillment_mode"
        ),
        CheckConstraint("required_count > 0", name="required_count"),
        CheckConstraint("duration_days > 0", name="duration_days"),
        UniqueConstraint(
            "id", "organization_id", name="uq_manpower_requisitions_id_organization_id"
        ),
        _fk("manpower_requisitions", "project_id", "projects", ondelete="CASCADE"),
        _fk("manpower_requisitions", "work_site_id", "work_sites"),
        _fk("manpower_requisitions", "activity_id", "construction_activities"),
        _fk("manpower_requisitions", "trade_id", "trades"),
        Index("ix_manpower_requisitions_organization_id", "organization_id"),
        Index("ix_manpower_requisitions_project_status", "project_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    work_site_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    activity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    trade_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    skill_level: Mapped[str | None] = mapped_column(String(30))
    required_count: Mapped[int] = mapped_column(Integer)
    needed_from: Mapped[date] = mapped_column(Date)
    duration_days: Mapped[int] = mapped_column(Integer)
    priority: Mapped[str] = mapped_column(String(10), default="medium", server_default="medium")
    fulfillment_mode: Mapped[str] = mapped_column(
        String(12), default="undecided", server_default="undecided"
    )
    justification: Mapped[str] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(12), default="pending", server_default="pending")
    requested_by_account: Mapped[uuid.UUID] = mapped_column(Uuid)
    decided_by_account: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_note: Mapped[str | None] = mapped_column(String(300))
    fulfilled_by_account: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    fulfilled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WorkerTransfer(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Move a deployed worker to another site or work order of the same contractor."""

    __tablename__ = "worker_transfers"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(TRANSFER_STATUSES)})", name="status"),
        UniqueConstraint("id", "organization_id", name="uq_worker_transfers_id_organization_id"),
        _fk("worker_transfers", "worker_id", "contractor_workers", ondelete="CASCADE"),
        _fk("worker_transfers", "from_allocation_id", "worker_allocations", ondelete="CASCADE"),
        _fk("worker_transfers", "to_allocation_id", "worker_allocations", ondelete="CASCADE"),
        _fk("worker_transfers", "from_project_id", "projects", ondelete="CASCADE"),
        _fk("worker_transfers", "to_project_id", "projects", ondelete="CASCADE"),
        _fk("worker_transfers", "from_site_id", "work_sites"),
        _fk("worker_transfers", "to_site_id", "work_sites"),
        _fk("worker_transfers", "to_work_order_id", "contractor_work_orders", ondelete="CASCADE"),
        Index("ix_worker_transfers_organization_id", "organization_id"),
        Index("ix_worker_transfers_status", "organization_id", "status"),
        # One open transfer per deployment.
        Index(
            "uq_worker_transfers_open",
            "from_allocation_id",
            unique=True,
            postgresql_where=text("status = 'requested'"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    worker_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    from_allocation_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    to_allocation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    from_project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    to_project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    from_site_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    to_site_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    to_work_order_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    effective_date: Mapped[date] = mapped_column(Date)
    reason: Mapped[str] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(12), default="requested", server_default="requested")
    requested_by_account: Mapped[uuid.UUID] = mapped_column(Uuid)
    decided_by_account: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_note: Mapped[str | None] = mapped_column(String(300))
