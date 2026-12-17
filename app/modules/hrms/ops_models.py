"""HRMS ops & payroll tables: shifts, rosters, leave, timesheets, payroll, appraisals."""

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
    Integer,
    Numeric,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.modules.hrms.labour_safety_models import _org, _project_fk, _sql_in

SIMPLE_STATUSES = ("active", "inactive")
ROSTER_STATUSES = ("scheduled", "active", "completed", "cancelled")
LEAVE_STATUSES = ("pending", "approved", "rejected", "cancelled")
TIMESHEET_STATUSES = ("draft", "submitted", "approved", "rejected")
PAYRUN_STATUSES = ("draft", "approved", "paid")
APPRAISAL_STATUSES = ("self_review", "manager_review", "completed")


BATCH_STATUSES = ("success", "partial", "failed")


class HrmsShift(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Organization shift template with break minutes and overtime threshold."""

    __tablename__ = "hrms_shifts"
    __table_args__ = (
        CheckConstraint("break_minutes >= 0 AND break_minutes <= 240", name="break_minutes"),
        CheckConstraint(
            "overtime_threshold_hours > 0 AND overtime_threshold_hours <= 24",
            name="overtime_threshold_hours",
        ),
        CheckConstraint(f"status IN ({_sql_in(SIMPLE_STATUSES)})", name="status"),
        UniqueConstraint("id", "organization_id", name="uq_hrms_shifts_id_organization_id"),
        UniqueConstraint("organization_id", "name", name="uq_hrms_shifts_organization_id_name"),
        Index("ix_hrms_shifts_organization_id", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    name: Mapped[str] = mapped_column(String(80))
    start_time: Mapped[str] = mapped_column(String(5))
    end_time: Mapped[str] = mapped_column(String(5))
    break_minutes: Mapped[int] = mapped_column(SmallInteger, default=30, server_default=text("30"))
    overtime_threshold_hours: Mapped[Decimal] = mapped_column(
        Numeric(4, 2), default=Decimal("8.00"), server_default=text("8.00")
    )
    is_night_shift: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")


class HrmsRoster(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Site roster assignment linking staff and shift template for a date range."""

    __tablename__ = "hrms_rosters"
    __table_args__ = (
        CheckConstraint("end_date >= start_date", name="date_order"),
        CheckConstraint("allocation_pct >= 1 AND allocation_pct <= 100", name="allocation_pct"),
        CheckConstraint(f"status IN ({_sql_in(ROSTER_STATUSES)})", name="status"),
        _project_fk("hrms_rosters"),
        ForeignKeyConstraint(
            ["shift_id", "organization_id"],
            ["hrms_shifts.id", "hrms_shifts.organization_id"],
            ondelete="CASCADE",
            name="fk_hrms_rosters_shift_id_hrms_shifts",
        ),
        Index("ix_hrms_rosters_organization_id", "organization_id"),
        Index("ix_hrms_rosters_project_dates", "project_id", "start_date", "end_date"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    shift_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    employee_code: Mapped[str] = mapped_column(String(40))
    employee_name: Mapped[str] = mapped_column(String(120))
    employee_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    role_title: Mapped[str | None] = mapped_column(String(120))
    supervisor_name: Mapped[str | None] = mapped_column(String(120))
    allocation_pct: Mapped[int] = mapped_column(
        SmallInteger, default=100, server_default=text("100")
    )
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    notes: Mapped[str | None] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(20), default="scheduled", server_default="scheduled")


class HrmsLeavePolicy(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Leave policy defining annual quota and paid/unpaid treatment."""

    __tablename__ = "hrms_leave_policies"
    __table_args__ = (
        CheckConstraint(
            "annual_quota_days >= 0 AND annual_quota_days <= 365", name="annual_quota_days"
        ),
        CheckConstraint(f"status IN ({_sql_in(SIMPLE_STATUSES)})", name="status"),
        UniqueConstraint("id", "organization_id", name="uq_hrms_leave_policies_id_organization_id"),
        UniqueConstraint(
            "organization_id", "name", name="uq_hrms_leave_policies_organization_id_name"
        ),
        Index("ix_hrms_leave_policies_organization_id", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    name: Mapped[str] = mapped_column(String(60))
    code: Mapped[str] = mapped_column(String(20))
    annual_quota_days: Mapped[Decimal] = mapped_column(Numeric(5, 1))
    is_paid: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    allow_half_day: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    allow_carry_forward: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    max_carry_forward_days: Mapped[Decimal | None] = mapped_column(Numeric(5, 1))
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")


class HrmsLeaveRequest(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Employee leave application and approval decision."""

    __tablename__ = "hrms_leave_requests"
    __table_args__ = (
        CheckConstraint("end_date >= start_date", name="date_order"),
        CheckConstraint("days_count > 0", name="days_count"),
        CheckConstraint("NOT is_half_day OR start_date = end_date", name="half_day_single_day"),
        CheckConstraint(
            "half_day_session IS NULL OR half_day_session IN ('first_half', 'second_half')",
            name="half_day_session",
        ),
        CheckConstraint(f"status IN ({_sql_in(LEAVE_STATUSES)})", name="status"),
        ForeignKeyConstraint(
            ["policy_id", "organization_id"],
            ["hrms_leave_policies.id", "hrms_leave_policies.organization_id"],
            ondelete="CASCADE",
            name="fk_hrms_leave_requests_policy_id_hrms_leave_policies",
        ),
        Index("ix_hrms_leave_requests_organization_id", "organization_id"),
        Index("ix_hrms_leave_requests_org_status", "organization_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    policy_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    employee_code: Mapped[str] = mapped_column(String(40))
    employee_name: Mapped[str] = mapped_column(String(120))
    employee_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    days_count: Mapped[Decimal] = mapped_column(Numeric(5, 1))
    is_half_day: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    half_day_session: Mapped[str | None] = mapped_column(String(16))
    handover_to: Mapped[str | None] = mapped_column(String(120))
    contact_during_leave: Mapped[str | None] = mapped_column(String(40))
    reason: Mapped[str | None] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(20), default="pending", server_default="pending")
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    review_note: Mapped[str | None] = mapped_column(String(300))


class HrmsTimesheet(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Daily employee work and overtime hours logged against a project site."""

    __tablename__ = "hrms_timesheets"
    __table_args__ = (
        CheckConstraint("regular_hours >= 0 AND regular_hours <= 24", name="regular_hours"),
        CheckConstraint("overtime_hours >= 0 AND overtime_hours <= 24", name="overtime_hours"),
        CheckConstraint(
            "regular_hours + overtime_hours > 0 AND regular_hours + overtime_hours <= 24",
            name="total_hours",
        ),
        CheckConstraint(f"status IN ({_sql_in(TIMESHEET_STATUSES)})", name="status"),
        UniqueConstraint(
            "organization_id",
            "project_id",
            "employee_code",
            "work_date",
            name="uq_hrms_timesheets_employee_day",
        ),
        _project_fk("hrms_timesheets"),
        ForeignKeyConstraint(
            ["activity_id", "organization_id"],
            ["construction_activities.id", "construction_activities.organization_id"],
            ondelete="SET NULL",
            name="fk_hrms_timesheets_activity_id_construction_activities",
        ),
        Index("ix_hrms_timesheets_organization_id", "organization_id"),
        Index("ix_hrms_timesheets_project_date", "project_id", "work_date"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    employee_code: Mapped[str] = mapped_column(String(40))
    employee_name: Mapped[str] = mapped_column(String(120))
    employee_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    work_date: Mapped[date] = mapped_column(Date)
    task_category: Mapped[str] = mapped_column(String(80))
    regular_hours: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    overtime_hours: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), default=Decimal("0.00"), server_default=text("0")
    )
    notes: Mapped[str | None] = mapped_column(String(300))
    activity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    rejection_note: Mapped[str | None] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(20), default="draft", server_default="draft")
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class HrmsSalaryStructure(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Per-employee compensation structure used to compute monthly payroll."""

    __tablename__ = "hrms_salary_structures"
    __table_args__ = (
        CheckConstraint("basic_pay >= 0", name="basic_pay"),
        CheckConstraint("allowances >= 0", name="allowances"),
        CheckConstraint("deductions >= 0", name="deductions"),
        CheckConstraint("epf_contribution >= 0", name="epf_contribution"),
        CheckConstraint("professional_tax >= 0", name="professional_tax"),
        CheckConstraint("overtime_hourly_rate >= 0", name="overtime_hourly_rate"),
        CheckConstraint(f"status IN ({_sql_in(SIMPLE_STATUSES)})", name="status"),
        UniqueConstraint(
            "organization_id",
            "employee_code",
            name="uq_hrms_salary_structures_organization_id_employee_code",
        ),
        Index("ix_hrms_salary_structures_organization_id", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    employee_code: Mapped[str] = mapped_column(String(40))
    employee_name: Mapped[str] = mapped_column(String(120))
    employee_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    basic_pay: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    allowances: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), server_default=text("0")
    )
    deductions: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), server_default=text("0")
    )
    epf_contribution: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), server_default=text("0")
    )
    professional_tax: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), server_default=text("0")
    )
    overtime_hourly_rate: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), server_default=text("0")
    )
    effective_from: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")


class HrmsPayRun(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Monthly organization payroll run aggregating generated payslips."""

    __tablename__ = "hrms_pay_runs"
    __table_args__ = (
        CheckConstraint("extract(day FROM pay_month) = 1", name="pay_month"),
        CheckConstraint(f"status IN ({_sql_in(PAYRUN_STATUSES)})", name="status"),
        CheckConstraint(
            "total_gross >= 0 AND total_deductions >= 0 AND total_net >= 0", name="totals"
        ),
        CheckConstraint("employee_count >= 0", name="employee_count"),
        UniqueConstraint("id", "organization_id", name="uq_hrms_pay_runs_id_organization_id"),
        UniqueConstraint(
            "organization_id", "pay_month", name="uq_hrms_pay_runs_organization_id_pay_month"
        ),
        Index("ix_hrms_pay_runs_organization_id", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    pay_month: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="draft", server_default="draft")
    employee_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    total_gross: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), server_default=text("0")
    )
    total_deductions: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), server_default=text("0")
    )
    total_net: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), server_default=text("0")
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class HrmsPayslip(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Computed employee payslip inside a pay run."""

    __tablename__ = "hrms_payslips"
    __table_args__ = (
        CheckConstraint(
            "basic_pay >= 0 AND allowances >= 0 AND overtime_pay >= 0 AND gross_pay >= 0 "
            "AND lop_deduction >= 0 AND other_deductions >= 0 AND net_pay >= 0",
            name="amounts",
        ),
        CheckConstraint("epf_contribution >= 0", name="epf_contribution"),
        CheckConstraint("professional_tax >= 0", name="professional_tax"),
        CheckConstraint("unpaid_leave_days >= 0 AND overtime_hours >= 0", name="units"),
        UniqueConstraint(
            "pay_run_id", "employee_code", name="uq_hrms_payslips_pay_run_id_employee_code"
        ),
        ForeignKeyConstraint(
            ["pay_run_id", "organization_id"],
            ["hrms_pay_runs.id", "hrms_pay_runs.organization_id"],
            ondelete="CASCADE",
            name="fk_hrms_payslips_pay_run_id_hrms_pay_runs",
        ),
        Index("ix_hrms_payslips_organization_id", "organization_id"),
        Index("ix_hrms_payslips_pay_run_id", "pay_run_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    pay_run_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    employee_code: Mapped[str] = mapped_column(String(40))
    employee_name: Mapped[str] = mapped_column(String(120))
    employee_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    basic_pay: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    allowances: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    overtime_hours: Mapped[Decimal] = mapped_column(Numeric(7, 2))
    overtime_pay: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    gross_pay: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    unpaid_leave_days: Mapped[Decimal] = mapped_column(Numeric(5, 1))
    lop_deduction: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    epf_contribution: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), server_default=text("0")
    )
    professional_tax: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), server_default=text("0")
    )
    other_deductions: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    net_pay: Mapped[Decimal] = mapped_column(Numeric(14, 2))


class HrmsAppraisal(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Performance review cycle record for staff."""

    __tablename__ = "hrms_appraisals"
    __table_args__ = (
        CheckConstraint(
            "self_rating IS NULL OR (self_rating >= 1 AND self_rating <= 5)",
            name="self_rating",
        ),
        CheckConstraint(
            "manager_rating IS NULL OR (manager_rating >= 1 AND manager_rating <= 5)",
            name="manager_rating",
        ),
        CheckConstraint(f"status IN ({_sql_in(APPRAISAL_STATUSES)})", name="status"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="SET NULL",
            name="fk_hrms_appraisals_project_id_projects",
        ),
        Index("ix_hrms_appraisals_organization_id", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    cycle_name: Mapped[str] = mapped_column(String(80))
    employee_code: Mapped[str] = mapped_column(String(40))
    employee_name: Mapped[str] = mapped_column(String(120))
    employee_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reviewer_name: Mapped[str] = mapped_column(String(120))
    goals_summary: Mapped[str | None] = mapped_column(String(500))
    self_rating: Mapped[int | None] = mapped_column(SmallInteger)
    self_assessment_notes: Mapped[str | None] = mapped_column(String(1000))
    self_submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    manager_rating: Mapped[int | None] = mapped_column(SmallInteger)
    remarks: Mapped[str | None] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(
        String(20), default="self_review", server_default="self_review"
    )


class BiometricSyncBatch(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Manual/device biometric sync batch log with error review and reconciliation state."""

    __tablename__ = "hrms_biometric_sync_batches"
    __table_args__ = (
        CheckConstraint(
            "received_count >= 0 AND processed_count >= 0 AND failed_count >= 0 "
            "AND processed_count + failed_count <= received_count",
            name="counts",
        ),
        CheckConstraint(f"status IN ({_sql_in(BATCH_STATUSES)})", name="status"),
        UniqueConstraint(
            "organization_id", "batch_code", name="uq_hrms_biometric_sync_batches_org_code"
        ),
        ForeignKeyConstraint(
            ["device_id", "organization_id"],
            ["biometric_devices.id", "biometric_devices.organization_id"],
            ondelete="CASCADE",
            name="fk_hrms_biometric_sync_batches_device_id_biometric_devices",
        ),
        Index("ix_hrms_biometric_sync_batches_organization_id", "organization_id"),
        Index("ix_hrms_biometric_sync_batches_device_id", "device_id", "synced_at"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    batch_code: Mapped[str] = mapped_column(String(60))
    received_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    processed_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    failed_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    status: Mapped[str] = mapped_column(String(20), default="success", server_default="success")
    error_summary: Mapped[str | None] = mapped_column(String(400))
    reconciled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class HrmsHoliday(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Organization-wide or project-specific public/site holiday calendar."""

    __tablename__ = "hrms_holidays"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(SIMPLE_STATUSES)})", name="status"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_hrms_holidays_project_id_projects",
        ),
        Index("ix_hrms_holidays_organization_id", "organization_id"),
        Index("ix_hrms_holidays_org_date", "organization_id", "holiday_date"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    holiday_date: Mapped[date] = mapped_column(Date, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    is_optional: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")


class HrmsLeaveAdjustment(UUIDPrimaryKeyMixin, Base):
    """Manual opening balance or mid-year leave adjustment per employee & policy."""

    __tablename__ = "hrms_leave_adjustments"
    __table_args__ = (
        CheckConstraint("year >= 2000 AND year <= 2100", name="year"),
        ForeignKeyConstraint(
            ["employee_id", "organization_id"],
            ["employees.id", "employees.organization_id"],
            ondelete="CASCADE",
            name="fk_hrms_leave_adjustments_employee_id_employees",
        ),
        ForeignKeyConstraint(
            ["policy_id", "organization_id"],
            ["hrms_leave_policies.id", "hrms_leave_policies.organization_id"],
            ondelete="CASCADE",
            name="fk_hrms_leave_adjustments_policy_id_hrms_leave_policies",
        ),
        Index("ix_hrms_leave_adjustments_organization_id", "organization_id"),
        Index(
            "ix_hrms_leave_adjustments_emp_policy_year",
            "employee_id",
            "policy_id",
            "year",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    employee_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    policy_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    year: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    opening_balance: Mapped[Decimal] = mapped_column(
        Numeric(5, 1), default=Decimal("0.0"), server_default=text("0")
    )
    adjustment_days: Mapped[Decimal] = mapped_column(
        Numeric(5, 1), default=Decimal("0.0"), server_default=text("0")
    )
    reason: Mapped[str | None] = mapped_column(String(300))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
