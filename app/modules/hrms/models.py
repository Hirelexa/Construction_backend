"""HRMS tables (migration 0049 is the truth; these mirror it for queries and the registry).

Every table carries ``organization_id``, and every parent link is a composite foreign key
``(parent_id, organization_id)`` in the migration, so a row cannot point into another
organization. Row level security backs the repository filters.
"""

import secrets
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

EMPLOYMENT_TYPES = ("full_time", "part_time", "contract", "intern")
WORKER_KINDS = ("office", "site", "both")
EMPLOYEE_STATUSES = ("active", "on_notice", "exited")
POSITION_STATUSES = ("open", "on_hold", "closed")
CANDIDATE_STAGES = ("applied", "screening", "interview", "offer", "hired", "rejected")
ATTENDANCE_SOURCES = ("qr_gps", "biometric", "manual")
DEVICE_STATUSES = ("active", "disabled")


def _fk(
    *columns: str, to: str, ondelete: str | None = None, use_alter: bool = False
) -> ForeignKeyConstraint:
    """A composite link ``(column, organization_id)`` to ``table(id, organization_id)``, so a row
    can never point into another organization. Its name follows the naming convention."""
    return ForeignKeyConstraint(
        [*columns, "organization_id"],
        [f"{to}.id", f"{to}.organization_id"],
        ondelete=ondelete,
        use_alter=use_alter,
    )


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True, nullable=False
    )


class EmployeeCounter(Base):
    """The last employee number given out in an organization (one atomic upsert per new code)."""

    __tablename__ = "employee_counters"
    __table_args__ = (Index("ix_employee_counters_organization_id", "organization_id"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    last_number: Mapped[int] = mapped_column(BigInteger, server_default="0", default=0)


class Department(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "departments"
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_departments_id_organization_id"),
        Index(
            "uq_departments_name",
            "organization_id",
            text("lower(name)"),
            unique=True,
            postgresql_where=text("is_active"),
        ),
        _fk("parent_id", to="departments"),
        # Departments and employees point at each other; this one is added afterwards.
        _fk("head_id", to="employees", use_alter=True),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    name: Mapped[str] = mapped_column(Text, nullable=False)
    code: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    head_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)


class Employee(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "employees"
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_employees_id_organization_id"),
        UniqueConstraint("organization_id", "employee_code", name="uq_employees_code"),
        UniqueConstraint("organization_id", "user_id", name="uq_employees_user"),
        _fk("department_id", to="departments"),
        _fk("manager_id", to="employees"),
        Index("ix_employees_department", "department_id"),
        Index("ix_employees_status", "organization_id", "status"),
        CheckConstraint(
            "num_nonnulls(pan_encrypted, pan_key_id, pan_hash, pan_last4) IN (0, 4)",
            name="pan_sealed",
        ),
        CheckConstraint(
            "num_nonnulls(bank_account_encrypted, bank_account_key_id, "
            "bank_account_hash, bank_account_last4) IN (0, 4)",
            name="bank_sealed",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    employee_code: Mapped[str] = mapped_column(Text, nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    department_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    manager_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    full_name: Mapped[str] = mapped_column(Text, nullable=False)
    email: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(Text)
    designation: Mapped[str | None] = mapped_column(Text)
    employment_type: Mapped[str] = mapped_column(Text, server_default="full_time")
    worker_kind: Mapped[str] = mapped_column(Text, server_default="office")
    status: Mapped[str] = mapped_column(Text, server_default="active")
    joined_on: Mapped[date] = mapped_column(Date, nullable=False)
    exited_on: Mapped[date | None] = mapped_column(Date)
    address: Mapped[str | None] = mapped_column(Text)
    emergency_contact_name: Mapped[str | None] = mapped_column(Text)
    emergency_contact_phone: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    date_of_birth: Mapped[date | None] = mapped_column(Date)
    gender: Mapped[str | None] = mapped_column(String(20))
    blood_group: Mapped[str | None] = mapped_column(String(10))
    personal_email: Mapped[str | None] = mapped_column(String(200))
    alternate_phone: Mapped[str | None] = mapped_column(String(30))
    permanent_address: Mapped[str | None] = mapped_column(Text)
    probation_end_date: Mapped[date | None] = mapped_column(Date)
    grade: Mapped[str | None] = mapped_column(String(40))
    statutory_uan: Mapped[str | None] = mapped_column(String(20))
    pf_no: Mapped[str | None] = mapped_column(String(30))
    esic_no: Mapped[str | None] = mapped_column(String(30))
    bank_name: Mapped[str | None] = mapped_column(String(120))
    bank_ifsc: Mapped[str | None] = mapped_column(String(20))
    pan_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    pan_key_id: Mapped[int | None] = mapped_column(SmallInteger)
    pan_hash: Mapped[str | None] = mapped_column(CHAR(64))
    pan_last4: Mapped[str | None] = mapped_column(String(4))
    bank_account_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    bank_account_key_id: Mapped[int | None] = mapped_column(SmallInteger)
    bank_account_hash: Mapped[str | None] = mapped_column(CHAR(64))
    bank_account_last4: Mapped[str | None] = mapped_column(String(4))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )


class EmployeeHistory(UUIDPrimaryKeyMixin, Base):
    """Audit trail of employee profile, role, compensation, and status changes."""

    __tablename__ = "employee_history"
    __table_args__ = (
        _fk("employee_id", to="employees", ondelete="CASCADE"),
        Index("ix_employee_history_organization_id", "organization_id"),
        Index("ix_employee_history_employee", "employee_id", text("created_at DESC")),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    employee_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    field_name: Mapped[str] = mapped_column(String(60), nullable=False)
    previous_value: Mapped[str | None] = mapped_column(Text)
    new_value: Mapped[str | None] = mapped_column(Text)
    effective_date: Mapped[date | None] = mapped_column(Date)
    changed_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Position(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "positions"
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_positions_id_organization_id"),
        _fk("department_id", to="departments"),
        Index("ix_positions_status", "organization_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    department_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    openings: Mapped[int] = mapped_column(SmallInteger, server_default="1", default=1)
    employment_type: Mapped[str] = mapped_column(Text, server_default="full_time")
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="open")
    opened_on: Mapped[date] = mapped_column(Date, server_default=func.current_date())
    closed_on: Mapped[date | None] = mapped_column(Date)
    share_token: Mapped[str] = mapped_column(
        Text, nullable=False, unique=True, default=lambda: secrets.token_urlsafe(16)
    )
    job_boards: Mapped[list[str]] = mapped_column(
        JSONB, server_default="[]", default=list, nullable=False
    )
    board_statuses: Mapped[dict[str, str]] = mapped_column(
        JSONB, server_default="{}", default=dict, nullable=False
    )
    application_questions: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default="[]", default=list, nullable=False
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )


class EmployeeProject(Base):
    """A project an employee works on. An employee may have several (and none)."""

    __tablename__ = "employee_projects"
    __table_args__ = (
        _fk("employee_id", to="employees", ondelete="CASCADE"),
        _fk("project_id", to="projects"),
        Index("ix_employee_projects_project_id", "project_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    employee_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class PositionProject(Base):
    """A project a position is open for. A position may be open for several (or none)."""

    __tablename__ = "position_projects"
    __table_args__ = (
        _fk("position_id", to="positions", ondelete="CASCADE"),
        _fk("project_id", to="projects"),
        Index("ix_position_projects_project_id", "project_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    position_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Candidate(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "candidates"
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_candidates_id_organization_id"),
        _fk("position_id", to="positions"),
        _fk("employee_id", to="employees"),
        Index("ix_candidates_position", "position_id", "stage"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    position_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    full_name: Mapped[str] = mapped_column(Text, nullable=False)
    email: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(Text)
    stage: Mapped[str] = mapped_column(Text, server_default="applied")
    notes: Mapped[str | None] = mapped_column(Text)
    answers: Mapped[dict[str, str]] = mapped_column(
        JSONB, server_default="{}", default=dict, nullable=False
    )
    resume_filename: Mapped[str | None] = mapped_column(Text)
    resume_content_type: Mapped[str | None] = mapped_column(Text)
    resume_data: Mapped[bytes | None] = mapped_column(LargeBinary)
    file_attachments: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default="[]", default=list, nullable=False
    )
    rejected_reason: Mapped[str | None] = mapped_column(Text)
    employee_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    stage_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )


class WorkSite(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A place people check in at: a point on the map, a radius around it and a QR token."""

    __tablename__ = "work_sites"
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_work_sites_id_organization_id"),
        UniqueConstraint("qr_token", name="uq_work_sites_qr_token"),
        UniqueConstraint("project_id", "name", name="uq_work_sites_name"),
        _fk("project_id", to="projects", ondelete="CASCADE"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    latitude: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    longitude: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    radius_m: Mapped[int] = mapped_column(Integer, server_default="100", default=100)
    qr_token: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)


class BiometricDevice(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A fingerprint or face device at a site. It pushes punches with an API key, of which only
    the hash and the last four characters are kept."""

    __tablename__ = "biometric_devices"
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_biometric_devices_id_organization_id"),
        UniqueConstraint("organization_id", "serial_number", name="uq_biometric_devices_serial"),
        UniqueConstraint("key_hash", name="uq_biometric_devices_key_hash"),
        _fk("work_site_id", to="work_sites"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    work_site_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    vendor: Mapped[str | None] = mapped_column(Text)
    serial_number: Mapped[str] = mapped_column(Text, nullable=False)
    key_hash: Mapped[str] = mapped_column(Text, nullable=False)
    key_last4: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, server_default="active")
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BiometricEnrolment(UUIDPrimaryKeyMixin, Base):
    """Which person a device's own user code stands for."""

    __tablename__ = "biometric_enrolments"
    __table_args__ = (
        UniqueConstraint("device_id", "device_user_code", name="uq_biometric_enrolments_code"),
        UniqueConstraint("device_id", "employee_id", name="uq_biometric_enrolments_employee"),
        _fk("device_id", to="biometric_devices", ondelete="CASCADE"),
        _fk("employee_id", to="employees"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    employee_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    device_user_code: Mapped[str] = mapped_column(Text, nullable=False)
    enrolled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class AttendanceRecord(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One stretch of work: a check-in and, once it happens, a check-out."""

    __tablename__ = "attendance_records"
    __table_args__ = (
        _fk("employee_id", to="employees"),
        _fk("work_site_id", to="work_sites"),
        _fk("device_id", to="biometric_devices"),
        Index("ix_attendance_day", "organization_id", "work_date"),
        Index("ix_attendance_employee_day", "employee_id", "work_date"),
        Index(
            "uq_attendance_one_open",
            "employee_id",
            unique=True,
            postgresql_where=text("check_out_at IS NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    employee_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    work_site_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    device_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    work_date: Mapped[date] = mapped_column(Date, nullable=False)
    check_in_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    check_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source: Mapped[str] = mapped_column(Text, nullable=False)
    in_latitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    in_longitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    in_distance_m: Mapped[int | None] = mapped_column(Integer)
    out_latitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    out_longitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    out_distance_m: Mapped[int | None] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(Text)
    corrected_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    corrected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    corrected_reason: Mapped[str | None] = mapped_column(Text)
