"""HRMS contract labour & site safety tables. Migrations are the source of truth."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CHAR,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

CONTRACTOR_STATUSES = ("active", "inactive", "blocked")
DEPLOYMENT_STATUSES = ("active", "completed")
MUSTER_SOURCES = ("generated", "legacy_manual")
MUSTER_STATUSES = ("draft", "submitted", "hr_verified", "locked", "returned")
PERMIT_TYPES = ("hot_work", "height", "excavation", "electrical", "confined_space", "general")
PERMIT_STATUSES = ("draft", "active", "closed", "revoked")
INCIDENT_TYPES = ("inspection", "incident", "near_miss")
INCIDENT_SEVERITIES = ("low", "medium", "high", "critical")
INCIDENT_STATUSES = ("open", "investigating", "resolved")


def _sql_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)


def _project_fk(table_name: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["project_id", "organization_id"],
        ["projects.id", "projects.organization_id"],
        ondelete="CASCADE",
        name=f"fk_{table_name}_project_id_projects",
    )


class LabourContractor(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Registered labour contractor firm supplying trade crews to organization sites."""

    __tablename__ = "labour_contractors"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(CONTRACTOR_STATUSES)})", name="status"),
        UniqueConstraint("id", "organization_id", name="uq_labour_contractors_id_organization_id"),
        UniqueConstraint(
            "organization_id", "name", name="uq_labour_contractors_organization_id_name"
        ),
        Index("ix_labour_contractors_organization_id", "organization_id"),
        Index(
            "uq_labour_contractors_org_code",
            "organization_id",
            "contractor_code",
            unique=True,
            postgresql_where=text("contractor_code IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    name: Mapped[str] = mapped_column(String(120))
    trade: Mapped[str] = mapped_column(String(60))
    contact_person: Mapped[str | None] = mapped_column(String(120))
    phone: Mapped[str | None] = mapped_column(String(30))
    registration_no: Mapped[str | None] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")
    # Expanded master (migration 0059, docs/HRMS_SCHEMA_AND_STORIES.md section 4.3).
    contractor_code: Mapped[str | None] = mapped_column(String(30))
    company_name: Mapped[str | None] = mapped_column(String(150))
    contractor_type: Mapped[str | None] = mapped_column(String(40))
    email: Mapped[str | None] = mapped_column(String(150))
    address: Mapped[str | None] = mapped_column(String(300))
    pan_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    pan_key_id: Mapped[int | None] = mapped_column(SmallInteger)
    pan_hash: Mapped[str | None] = mapped_column(CHAR(64))
    pan_last4: Mapped[str | None] = mapped_column(CHAR(4))
    gstin: Mapped[str | None] = mapped_column(String(20))
    registration_valid_to: Mapped[date | None] = mapped_column(Date)
    bank_beneficiary: Mapped[str | None] = mapped_column(String(150))
    bank_name: Mapped[str | None] = mapped_column(String(100))
    bank_ifsc: Mapped[str | None] = mapped_column(String(20))
    bank_account_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    bank_account_key_id: Mapped[int | None] = mapped_column(SmallInteger)
    bank_account_last4: Mapped[str | None] = mapped_column(CHAR(4))
    authorised_representative: Mapped[str | None] = mapped_column(String(120))
    escalation_contact: Mapped[str | None] = mapped_column(String(120))


class ContractorDeployment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Contractor crew rate card and active assignment on a project site."""

    __tablename__ = "contractor_deployments"
    __table_args__ = (
        CheckConstraint("daily_wage_rate >= 0", name="daily_wage_rate"),
        CheckConstraint("overtime_hourly_rate >= 0", name="overtime_hourly_rate"),
        CheckConstraint("end_date IS NULL OR end_date >= start_date", name="date_order"),
        CheckConstraint(f"status IN ({_sql_in(DEPLOYMENT_STATUSES)})", name="status"),
        UniqueConstraint(
            "id", "organization_id", name="uq_contractor_deployments_id_organization_id"
        ),
        _project_fk("contractor_deployments"),
        ForeignKeyConstraint(
            ["contractor_id", "organization_id"],
            ["labour_contractors.id", "labour_contractors.organization_id"],
            ondelete="CASCADE",
            name="fk_contractor_deployments_contractor_id_labour_contractors",
        ),
        ForeignKeyConstraint(
            ["work_order_id", "organization_id"],
            ["contractor_work_orders.id", "contractor_work_orders.organization_id"],
            ondelete="RESTRICT",
            name="fk_contractor_deployments_work_order_id_contractor_work_orders",
        ),
        Index("ix_contractor_deployments_organization_id", "organization_id"),
        Index("ix_contractor_deployments_project_status", "project_id", "status"),
        Index("ix_contractor_deployments_work_order_id", "work_order_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    contractor_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    trade: Mapped[str] = mapped_column(String(60))
    daily_wage_rate: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    overtime_hourly_rate: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), server_default=text("0")
    )
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")
    # The work order this deployment was converted to (decision D9). The row is kept read only.
    work_order_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class MusterRoll(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A muster roll. Legacy rows (``source='legacy_manual'``) are a daily headcount, overtime and
    wage for one deployment. Generated rows (``source='generated'``, migration 0063) are built from
    worker attendance for one contractor, work order, date and shift, and move through
    draft, submitted, hr_verified and locked."""

    __tablename__ = "muster_rolls"
    __table_args__ = (
        CheckConstraint(
            "headcount IS NULL OR (headcount > 0 AND headcount <= 5000)", name="headcount"
        ),
        CheckConstraint("overtime_hours >= 0", name="overtime_hours"),
        CheckConstraint("total_wage >= 0", name="total_wage"),
        CheckConstraint(f"source IN ({_sql_in(MUSTER_SOURCES)})", name="source"),
        CheckConstraint(f"status IN ({_sql_in(MUSTER_STATUSES)})", name="status"),
        CheckConstraint(
            "source = 'legacy_manual' OR "
            "(contractor_id IS NOT NULL AND work_order_id IS NOT NULL AND shift_id IS NOT NULL)",
            name="generated_scope",
        ),
        UniqueConstraint("id", "organization_id", name="uq_muster_rolls_id_organization_id"),
        _project_fk("muster_rolls"),
        ForeignKeyConstraint(
            ["deployment_id", "organization_id"],
            ["contractor_deployments.id", "contractor_deployments.organization_id"],
            ondelete="CASCADE",
            name="fk_muster_rolls_deployment_id_contractor_deployments",
        ),
        ForeignKeyConstraint(
            ["contractor_id", "organization_id"],
            ["labour_contractors.id", "labour_contractors.organization_id"],
            ondelete="RESTRICT",
            name="fk_muster_rolls_contractor_id_labour_contractors",
        ),
        ForeignKeyConstraint(
            ["work_order_id", "organization_id"],
            ["contractor_work_orders.id", "contractor_work_orders.organization_id"],
            ondelete="RESTRICT",
            name="fk_muster_rolls_work_order_id_contractor_work_orders",
        ),
        ForeignKeyConstraint(
            ["shift_id", "organization_id"],
            ["hrms_shifts.id", "hrms_shifts.organization_id"],
            ondelete="RESTRICT",
            name="fk_muster_rolls_shift_id_hrms_shifts",
        ),
        Index("ix_muster_rolls_organization_id", "organization_id"),
        Index("ix_muster_rolls_project_date", "project_id", "work_date"),
        Index("ix_muster_rolls_contractor_date", "contractor_id", "work_date"),
        Index(
            "uq_muster_rolls_deployment_id_work_date",
            "deployment_id",
            "work_date",
            unique=True,
            postgresql_where=text("source = 'legacy_manual'"),
        ),
        Index(
            "uq_muster_rolls_generated_scope",
            "organization_id",
            "contractor_id",
            "work_order_id",
            "work_date",
            "shift_id",
            unique=True,
            postgresql_where=text("source = 'generated'"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    deployment_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    work_date: Mapped[date] = mapped_column(Date)
    headcount: Mapped[int | None] = mapped_column(SmallInteger)
    overtime_hours: Mapped[Decimal] = mapped_column(
        Numeric(7, 2), default=Decimal("0.00"), server_default=text("0")
    )
    total_wage: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    notes: Mapped[str | None] = mapped_column(String(300))
    recorded_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    # Generated muster rolls (migration 0063).
    # The database default is the legacy value so the old headcount endpoint keeps working; the
    # generated flow sets both explicitly.
    source: Mapped[str] = mapped_column(String(20), server_default="legacy_manual")
    status: Mapped[str] = mapped_column(String(20), server_default="locked")
    contractor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    work_order_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    shift_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    submitted_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locked_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    return_reason: Mapped[str | None] = mapped_column(String(300))
    worker_count: Mapped[int] = mapped_column(SmallInteger, default=0, server_default=text("0"))
    present_count: Mapped[int] = mapped_column(SmallInteger, default=0, server_default=text("0"))
    absent_count: Mapped[int] = mapped_column(SmallInteger, default=0, server_default=text("0"))
    half_day_count: Mapped[int] = mapped_column(SmallInteger, default=0, server_default=text("0"))
    regular_hours: Mapped[Decimal] = mapped_column(
        Numeric(9, 2), default=Decimal("0"), server_default=text("0")
    )
    total_overtime_hours: Mapped[Decimal] = mapped_column(
        Numeric(9, 2), default=Decimal("0"), server_default=text("0")
    )
    regular_wages: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    overtime_wages: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    version: Mapped[int] = mapped_column(SmallInteger, default=1, server_default=text("1"))


class SiteMusterRoll(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """System-calculated muster for a site, contractor, work order, shift, and date."""

    __tablename__ = "site_muster_rolls"
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_site_muster_rolls_id_organization_id"),
        UniqueConstraint(
            "organization_id",
            "project_id",
            "work_site_id",
            "contractor_id",
            "work_order_id",
            "shift_id",
            "work_date",
            name="uq_site_muster_rolls_scope_date",
        ),
        _project_fk("site_muster_rolls"),
        ForeignKeyConstraint(
            ["work_site_id", "project_id", "organization_id"],
            ["work_sites.id", "work_sites.project_id", "work_sites.organization_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["contractor_id", "organization_id"],
            ["labour_contractors.id", "labour_contractors.organization_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["work_order_id", "project_id", "organization_id"],
            [
                "contractor_work_orders.id",
                "contractor_work_orders.project_id",
                "contractor_work_orders.organization_id",
            ],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["shift_id", "organization_id"],
            ["hrms_shifts.id", "hrms_shifts.organization_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        ForeignKeyConstraint(["submitted_by"], ["users.id"], ondelete="SET NULL"),
        ForeignKeyConstraint(["verified_by"], ["users.id"], ondelete="SET NULL"),
        ForeignKeyConstraint(["locked_by"], ["users.id"], ondelete="SET NULL"),
        ForeignKeyConstraint(["returned_by"], ["users.id"], ondelete="SET NULL"),
        CheckConstraint(
            "status IN ('draft', 'submitted', 'hr_verified', 'returned', 'locked')",
            name="status",
        ),
        CheckConstraint("attendance_count > 0", name="attendance_count_positive"),
        CheckConstraint("total_payable_days >= 0", name="payable_days_nonnegative"),
        CheckConstraint("total_regular_hours >= 0", name="regular_hours_nonnegative"),
        CheckConstraint("total_overtime_hours >= 0", name="overtime_hours_nonnegative"),
        CheckConstraint("total_wage >= 0", name="total_wage_nonnegative"),
        Index("ix_site_muster_rolls_organization_id", "organization_id"),
        Index("ix_site_muster_rolls_status_date", "organization_id", "status", "work_date"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    work_site_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    contractor_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    work_order_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    shift_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    work_date: Mapped[date] = mapped_column(Date, nullable=False)
    attendance_count: Mapped[int] = mapped_column(Integer, nullable=False)
    present_count: Mapped[int] = mapped_column(Integer, nullable=False)
    absent_count: Mapped[int] = mapped_column(Integer, nullable=False)
    half_day_count: Mapped[int] = mapped_column(Integer, nullable=False)
    total_payable_days: Mapped[Decimal] = mapped_column(Numeric(10, 1), nullable=False)
    total_regular_hours: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    total_overtime_hours: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    total_wage: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    status: Mapped[str] = mapped_column(String(20), server_default="draft", nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    submitted_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locked_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    returned_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    returned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    return_reason: Mapped[str | None] = mapped_column(Text)


class SiteMusterRollLine(UUIDPrimaryKeyMixin, Base):
    """Immutable attendance and rate snapshot attached to a generated muster."""

    __tablename__ = "site_muster_roll_lines"
    __table_args__ = (
        ForeignKeyConstraint(
            ["muster_roll_id", "organization_id"],
            ["site_muster_rolls.id", "site_muster_rolls.organization_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["attendance_id", "organization_id"],
            ["worker_attendance.id", "worker_attendance.organization_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["worker_id", "organization_id"],
            ["contractor_workers.id", "contractor_workers.organization_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["trade_id", "organization_id"],
            ["trades.id", "trades.organization_id"],
            ondelete="RESTRICT",
        ),
        UniqueConstraint("organization_id", "attendance_id", name="uq_site_muster_line_attendance"),
        CheckConstraint("payable_days IN (0, 0.5, 1)", name="payable_days"),
        CheckConstraint("regular_hours >= 0 AND overtime_hours >= 0", name="hours_nonnegative"),
        CheckConstraint("total_wage >= 0", name="total_wage_nonnegative"),
        Index("ix_site_muster_roll_lines_roll", "muster_roll_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    muster_roll_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    attendance_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    attendance_code: Mapped[str] = mapped_column(String(30), nullable=False)
    worker_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    worker_code: Mapped[str] = mapped_column(String(30), nullable=False)
    worker_name: Mapped[str] = mapped_column(String(160), nullable=False)
    trade_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    trade_name: Mapped[str] = mapped_column(String(80), nullable=False)
    contractor_name: Mapped[str] = mapped_column(String(160), nullable=False)
    work_order_no: Mapped[str] = mapped_column(String(60), nullable=False)
    shift_name: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    check_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    check_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    break_minutes: Mapped[int | None] = mapped_column(SmallInteger)
    payable_days: Mapped[Decimal] = mapped_column(Numeric(3, 1), nullable=False)
    regular_hours: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    overtime_hours: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    overtime_status: Mapped[str] = mapped_column(String(20), nullable=False)
    daily_rate: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    overtime_rate: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    total_wage: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)


class SafetyPermit(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Permit-to-Work (PTW) governing hazardous site work on a project."""

    __tablename__ = "safety_permits"
    __table_args__ = (
        CheckConstraint(f"permit_type IN ({_sql_in(PERMIT_TYPES)})", name="permit_type"),
        CheckConstraint("valid_to >= valid_from", name="valid_window"),
        CheckConstraint(f"status IN ({_sql_in(PERMIT_STATUSES)})", name="status"),
        _project_fk("safety_permits"),
        Index("ix_safety_permits_organization_id", "organization_id"),
        Index("ix_safety_permits_project_status", "project_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    title: Mapped[str] = mapped_column(String(160))
    permit_type: Mapped[str] = mapped_column(String(30))
    location: Mapped[str] = mapped_column(String(120))
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    valid_to: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), default="draft", server_default="draft")
    issuer_name: Mapped[str | None] = mapped_column(String(120))
    remarks: Mapped[str | None] = mapped_column(String(500))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )


class ToolboxTalk(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """On-site safety briefing log with attendee count."""

    __tablename__ = "toolbox_talks"
    __table_args__ = (
        CheckConstraint("attendee_count >= 1 AND attendee_count <= 5000", name="attendee_count"),
        _project_fk("toolbox_talks"),
        Index("ix_toolbox_talks_organization_id", "organization_id"),
        Index("ix_toolbox_talks_project_date", "project_id", "talk_date"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    talk_date: Mapped[date] = mapped_column(Date)
    topic: Mapped[str] = mapped_column(String(160))
    conductor_name: Mapped[str] = mapped_column(String(120))
    attendee_count: Mapped[int] = mapped_column(SmallInteger)
    summary: Mapped[str | None] = mapped_column(String(500))


class SafetyIncident(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Site safety inspection findings, near misses, and incidents."""

    __tablename__ = "safety_incidents"
    __table_args__ = (
        CheckConstraint(f"record_type IN ({_sql_in(INCIDENT_TYPES)})", name="record_type"),
        CheckConstraint(f"severity IN ({_sql_in(INCIDENT_SEVERITIES)})", name="severity"),
        CheckConstraint(f"status IN ({_sql_in(INCIDENT_STATUSES)})", name="status"),
        _project_fk("safety_incidents"),
        Index("ix_safety_incidents_organization_id", "organization_id"),
        Index("ix_safety_incidents_project_status", "project_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    record_type: Mapped[str] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(String(160))
    severity: Mapped[str] = mapped_column(String(20))
    location: Mapped[str] = mapped_column(String(120))
    reported_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="open", server_default="open")
    corrective_action: Mapped[str | None] = mapped_column(String(500))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
