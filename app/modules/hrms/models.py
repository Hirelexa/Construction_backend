"""HRMS tables (migration 0049 is the truth; these mirror it for queries and the registry).

Every table carries ``organization_id``, and every parent link is a composite foreign key
``(parent_id, organization_id)`` in the migration, so a row cannot point into another
organization. Row level security backs the repository filters.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    SmallInteger,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

EMPLOYMENT_TYPES = ("full_time", "part_time", "contract", "intern")
WORKER_KINDS = ("office", "site")
EMPLOYEE_STATUSES = ("active", "on_notice", "exited")
POSITION_STATUSES = ("open", "on_hold", "closed")
CANDIDATE_STAGES = ("applied", "screening", "interview", "offer", "hired", "rejected")
ATTENDANCE_SOURCES = ("qr_gps", "biometric", "manual")
DEVICE_STATUSES = ("active", "disabled")


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True, nullable=False
    )


class EmployeeCounter(Base):
    """The last employee number given out in an organization (one atomic upsert per new code)."""

    __tablename__ = "employee_counters"

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    last_number: Mapped[int] = mapped_column(BigInteger, server_default="0", default=0)


class Department(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "departments"

    organization_id: Mapped[uuid.UUID] = _org()
    name: Mapped[str] = mapped_column(Text, nullable=False)
    code: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    head_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)


class Employee(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "employees"

    organization_id: Mapped[uuid.UUID] = _org()
    employee_code: Mapped[str] = mapped_column(Text, nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))
    department_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    manager_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    project_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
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
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))


class Position(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "positions"

    organization_id: Mapped[uuid.UUID] = _org()
    department_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    project_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    openings: Mapped[int] = mapped_column(SmallInteger, server_default="1", default=1)
    employment_type: Mapped[str] = mapped_column(Text, server_default="full_time")
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="open")
    opened_on: Mapped[date] = mapped_column(Date, server_default=func.current_date())
    closed_on: Mapped[date | None] = mapped_column(Date)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))


class Candidate(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "candidates"

    organization_id: Mapped[uuid.UUID] = _org()
    position_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    full_name: Mapped[str] = mapped_column(Text, nullable=False)
    email: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(Text)
    stage: Mapped[str] = mapped_column(Text, server_default="applied")
    notes: Mapped[str | None] = mapped_column(Text)
    rejected_reason: Mapped[str | None] = mapped_column(Text)
    employee_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    stage_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))


class WorkSite(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A place people check in at: a point on the map, a radius around it and a QR token."""

    __tablename__ = "work_sites"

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
    corrected_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))
    corrected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    corrected_reason: Mapped[str | None] = mapped_column(Text)
