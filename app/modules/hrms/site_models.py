"""Site structure, site assignments, daily worker attendance and muster roll lines.

Migrations are the source of truth (0061, 0062, 0063). Design: docs/HRMS_SCHEMA_AND_STORIES.md
sections 4.5 to 4.7. Rules the database enforces on top of these columns, written in the migrations
because the ORM cannot express them: no overlapping hours for one worker (exclusion constraint,
needs ``btree_gist``), locked attendance cannot change (trigger), the change history is append only
(trigger).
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
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

ACTIVITY_STATUSES = ("active", "archived")
ASSIGNMENT_ROLES = ("site_manager", "site_supervisor")
ASSIGNMENT_STATUSES = ("active", "revoked")
ATTENDANCE_STATUSES = ("present", "absent", "half_day")
ATTENDANCE_SOURCES = ("manual", "biometric", "qr")
ATTENDANCE_STATES = ("recorded", "submitted", "hr_verified", "locked")
OVERTIME_STATES = ("none", "approved", "pending_hr", "verified")
CORRECTION_RAISED_AS = ("site_manager", "contractor_dispute", "employee")
CORRECTION_STATUSES = ("pending", "approved", "rejected")
NIL_UUID = "00000000-0000-0000-0000-000000000000"


def _sql_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)


def _child_fk(
    table: str, column: str, parent: str, *, ondelete: str = "CASCADE", name: str | None = None
) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        [column, "organization_id"],
        [f"{parent}.id", f"{parent}.organization_id"],
        ondelete=ondelete,
        name=name or f"fk_{table}_{column}_{parent}",
    )


class SiteLocation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A tower, floor and zone inside a work site. Feeds the location drop-downs."""

    __tablename__ = "site_locations"
    __table_args__ = (
        CheckConstraint("tower IS NOT NULL OR floor IS NOT NULL OR zone IS NOT NULL", name="place"),
        UniqueConstraint("id", "organization_id", name="uq_site_locations_id_organization_id"),
        _child_fk("site_locations", "work_site_id", "work_sites"),
        Index("ix_site_locations_organization_id", "organization_id"),
        Index("ix_site_locations_work_site_id", "work_site_id"),
        Index(
            "uq_site_locations_place",
            "work_site_id",
            text("coalesce(tower, '')"),
            text("coalesce(floor, '')"),
            text("coalesce(zone, '')"),
            unique=True,
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    work_site_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    tower: Mapped[str | None] = mapped_column(String(60))
    floor: Mapped[str | None] = mapped_column(String(60))
    zone: Mapped[str | None] = mapped_column(String(60))


class ConstructionActivity(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "construction_activities"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(ACTIVITY_STATUSES)})", name="status"),
        UniqueConstraint("id", "organization_id", name="uq_construction_activities_id_org"),
        UniqueConstraint("project_id", "code", name="uq_construction_activities_project_code"),
        _child_fk("construction_activities", "project_id", "projects"),
        _child_fk(
            "construction_activities", "parent_id", "construction_activities", ondelete="RESTRICT"
        ),
        Index("ix_construction_activities_organization_id", "organization_id"),
        Index("ix_construction_activities_project_id", "project_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    code: Mapped[str] = mapped_column(String(30))
    name: Mapped[str] = mapped_column(String(150))
    wbs_ref: Mapped[str | None] = mapped_column(String(60))
    uom: Mapped[str | None] = mapped_column(String(20))
    parent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")


class SiteAssignment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Who may record attendance, and where. A null ``work_site_id`` means every site of the
    project. A supervisor's assignment carries ``delegated_by_account``."""

    __tablename__ = "site_assignments"
    __table_args__ = (
        CheckConstraint(f"role IN ({_sql_in(ASSIGNMENT_ROLES)})", name="role"),
        CheckConstraint(f"status IN ({_sql_in(ASSIGNMENT_STATUSES)})", name="status"),
        CheckConstraint("valid_to IS NULL OR valid_to >= valid_from", name="validity"),
        _child_fk("site_assignments", "project_id", "projects"),
        _child_fk("site_assignments", "work_site_id", "work_sites", ondelete="RESTRICT"),
        Index("ix_site_assignments_organization_id", "organization_id"),
        Index("ix_site_assignments_account_id", "account_id"),
        Index("ix_site_assignments_project_id", "project_id"),
        Index(
            "uq_site_assignments_active",
            "account_id",
            "project_id",
            text(f"coalesce(work_site_id, '{NIL_UUID}'::uuid)"),
            "role",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("accounts.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    work_site_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    role: Mapped[str] = mapped_column(String(20))
    delegated_by_account: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("accounts.id", ondelete="SET NULL")
    )
    valid_from: Mapped[date] = mapped_column(Date)
    valid_to: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")


class WorkerAttendance(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One row per worker, shift and day. ``daily_rate``, ``overtime_rate`` and ``total_wage`` are a
    snapshot of the rate effective on ``work_date``, shown only with ``hrms:wage_rate_view``."""

    __tablename__ = "worker_attendance"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(ATTENDANCE_STATUSES)})", name="status"),
        CheckConstraint(f"source IN ({_sql_in(ATTENDANCE_SOURCES)})", name="source"),
        CheckConstraint(f"state IN ({_sql_in(ATTENDANCE_STATES)})", name="state"),
        CheckConstraint(f"overtime_state IN ({_sql_in(OVERTIME_STATES)})", name="overtime_state"),
        CheckConstraint("overtime_hours >= 0 AND regular_hours >= 0", name="hours"),
        CheckConstraint("payable_days IN (0, 0.5, 1)", name="payable_days"),
        CheckConstraint(
            "check_out_at IS NULL OR check_in_at IS NULL OR check_out_at > check_in_at",
            name="time_order",
        ),
        UniqueConstraint("id", "organization_id", name="uq_worker_attendance_id_organization_id"),
        UniqueConstraint(
            "organization_id", "attendance_code", name="uq_worker_attendance_org_code"
        ),
        UniqueConstraint(
            "organization_id",
            "worker_id",
            "work_date",
            "shift_id",
            name="uq_worker_attendance_worker_day_shift",
        ),
        _child_fk("worker_attendance", "project_id", "projects"),
        _child_fk("worker_attendance", "work_site_id", "work_sites", ondelete="RESTRICT"),
        _child_fk("worker_attendance", "location_id", "site_locations", ondelete="RESTRICT"),
        _child_fk("worker_attendance", "contractor_id", "labour_contractors", ondelete="RESTRICT"),
        _child_fk(
            "worker_attendance", "work_order_id", "contractor_work_orders", ondelete="RESTRICT"
        ),
        _child_fk("worker_attendance", "worker_id", "contractor_workers", ondelete="RESTRICT"),
        _child_fk("worker_attendance", "trade_id", "trades", ondelete="RESTRICT"),
        _child_fk(
            "worker_attendance", "activity_id", "construction_activities", ondelete="RESTRICT"
        ),
        _child_fk("worker_attendance", "shift_id", "hrms_shifts", ondelete="RESTRICT"),
        _child_fk("worker_attendance", "muster_roll_id", "muster_rolls", ondelete="RESTRICT"),
        Index("ix_worker_attendance_org_date", "organization_id", "work_date"),
        Index("ix_worker_attendance_project_date", "project_id", "work_date"),
        Index("ix_worker_attendance_contractor_date", "contractor_id", "work_date"),
        Index("ix_worker_attendance_worker_date", "worker_id", "work_date"),
        Index("ix_worker_attendance_muster_roll_id", "muster_roll_id"),
        Index(
            "uq_worker_attendance_client_ref",
            "organization_id",
            "client_ref",
            unique=True,
            postgresql_where=text("client_ref IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    attendance_code: Mapped[str] = mapped_column(String(30))
    work_date: Mapped[date] = mapped_column(Date)
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    work_site_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    location_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    contractor_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    work_order_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    worker_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    trade_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    activity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    shift_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(12))
    check_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    check_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    break_minutes: Mapped[int | None] = mapped_column(Integer)
    regular_hours: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("0"), server_default=text("0")
    )
    overtime_hours: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("0"), server_default=text("0")
    )
    overtime_state: Mapped[str] = mapped_column(String(12), default="none", server_default="none")
    payable_days: Mapped[Decimal] = mapped_column(
        Numeric(3, 1), default=Decimal("0"), server_default=text("0")
    )
    daily_rate: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    overtime_rate: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    total_wage: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    source: Mapped[str] = mapped_column(String(12), default="manual", server_default="manual")
    remarks: Mapped[str | None] = mapped_column(Text)
    evidence_key: Mapped[str | None] = mapped_column(String(120))
    recorded_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    client_ref: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    state: Mapped[str] = mapped_column(String(16), default="recorded", server_default="recorded")
    muster_roll_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    verified_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AttendanceCorrectionRequest(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A requested change to a submitted record. Exactly one target is set: a contractor worker's
    ``worker_attendance`` row, or an employee's ``attendance_records`` row (regularisation)."""

    __tablename__ = "attendance_correction_requests"
    __table_args__ = (
        CheckConstraint(f"raised_as IN ({_sql_in(CORRECTION_RAISED_AS)})", name="raised_as"),
        CheckConstraint(f"status IN ({_sql_in(CORRECTION_STATUSES)})", name="status"),
        CheckConstraint(
            "num_nonnulls(target_attendance_id, target_record_id) = 1", name="one_target"
        ),
        UniqueConstraint("id", "organization_id", name="uq_attendance_correction_requests_id_org"),
        _child_fk(
            "attendance_correction_requests",
            "target_attendance_id",
            "worker_attendance",
            ondelete="RESTRICT",
            name="fk_attendance_corrections_attendance_id",
        ),
        Index("ix_attendance_correction_requests_organization_id", "organization_id"),
        Index("ix_attendance_correction_requests_status", "organization_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    target_attendance_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    target_record_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        ForeignKey(
            "attendance_records.id",
            ondelete="CASCADE",
            name="fk_attendance_corrections_target_record_id",
        ),
    )
    raised_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    raised_as: Mapped[str] = mapped_column(String(20))
    proposed_changes: Mapped[dict[str, Any]] = mapped_column(JSONB)
    reason: Mapped[str] = mapped_column(Text)
    evidence_key: Mapped[str | None] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(20), default="pending", server_default="pending")
    decided_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_note: Mapped[str | None] = mapped_column(Text)


class WorkerAttendanceChange(UUIDPrimaryKeyMixin, Base):
    """Append-only history: previous value, new value, reason, who and when. A trigger rejects
    UPDATE and DELETE."""

    __tablename__ = "worker_attendance_changes"
    __table_args__ = (
        _child_fk(
            "worker_attendance_changes", "attendance_id", "worker_attendance", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["correction_request_id", "organization_id"],
            [
                "attendance_correction_requests.id",
                "attendance_correction_requests.organization_id",
            ],
            ondelete="RESTRICT",
            name="fk_worker_attendance_changes_correction_request_id_requests",
        ),
        Index("ix_worker_attendance_changes_organization_id", "organization_id"),
        Index("ix_worker_attendance_changes_attendance_id", "attendance_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    attendance_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    field: Mapped[str] = mapped_column(String(40))
    previous_value: Mapped[str | None] = mapped_column(Text)
    new_value: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    changed_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    correction_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class MusterRollLine(UUIDPrimaryKeyMixin, Base):
    """A snapshot, taken when the muster roll is generated, of one worker's attendance. Later edits
    to the master data do not change a generated roll."""

    __tablename__ = "muster_roll_lines"
    __table_args__ = (
        _child_fk("muster_roll_lines", "muster_roll_id", "muster_rolls"),
        _child_fk("muster_roll_lines", "attendance_id", "worker_attendance", ondelete="RESTRICT"),
        UniqueConstraint(
            "organization_id", "attendance_id", name="uq_muster_roll_lines_attendance"
        ),
        Index("ix_muster_roll_lines_organization_id", "organization_id"),
        Index("ix_muster_roll_lines_muster_roll_id", "muster_roll_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    muster_roll_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    attendance_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    worker_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    worker_code: Mapped[str] = mapped_column(String(30))
    worker_name: Mapped[str] = mapped_column(String(150))
    trade_name: Mapped[str | None] = mapped_column(String(100))
    activity_name: Mapped[str | None] = mapped_column(String(150))
    status: Mapped[str] = mapped_column(String(12))
    payable_days: Mapped[Decimal] = mapped_column(Numeric(3, 1))
    check_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    check_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    regular_hours: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    overtime_hours: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    daily_rate: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    overtime_rate: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    regular_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    overtime_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    total_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
