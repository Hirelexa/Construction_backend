"""Pydantic schemas for HRMS shifts, rosters, leave, timesheets, payroll & performance."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.modules.hrms.labour_safety_schemas import (
    Money,
    Name,
    OptNote,
    OptRemarks,
    OvertimeHours,
)

EmpCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
ShortCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
TimeHM = Annotated[str, StringConstraints(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")]

SimpleStatus = Literal["active", "inactive"]
RosterStatus = Literal["scheduled", "active", "completed", "cancelled"]
LeaveStatus = Literal["pending", "approved", "rejected", "cancelled"]
TimesheetStatus = Literal["draft", "submitted", "approved", "rejected"]
PayRunStatus = Literal["draft", "approved", "paid"]
AppraisalStatus = Literal["self_review", "manager_review", "completed"]


class ShiftCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Label
    start_time: TimeHM
    end_time: TimeHM
    break_minutes: int = Field(default=30, ge=0, le=240)
    overtime_threshold_hours: Decimal = Field(default=Decimal("8.00"), gt=0, le=24)
    is_night_shift: bool = False


class ShiftUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Label | None = None
    start_time: TimeHM | None = None
    end_time: TimeHM | None = None
    break_minutes: int | None = Field(default=None, ge=0, le=240)
    overtime_threshold_hours: Decimal | None = Field(default=None, gt=0, le=24)
    is_night_shift: bool | None = None
    status: SimpleStatus | None = None

    @model_validator(mode="after")
    def _has_changes(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        return self


class ShiftRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    start_time: str
    end_time: str
    break_minutes: int
    overtime_threshold_hours: Decimal
    is_night_shift: bool
    status: str
    created_at: datetime


class RosterCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: uuid.UUID
    shift_id: uuid.UUID
    employee_code: EmpCode
    employee_name: Name
    employee_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    role_title: Name | None = None
    supervisor_name: Name | None = None
    allocation_pct: int = Field(default=100, ge=1, le=100)
    start_date: date
    end_date: date
    notes: OptNote = None

    @model_validator(mode="after")
    def _check_dates(self) -> Self:
        if self.end_date < self.start_date:
            raise ValueError("end_date must be on or after start_date")
        return self


class RosterUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: uuid.UUID | None = None
    shift_id: uuid.UUID | None = None
    role_title: Name | None = None
    supervisor_name: Name | None = None
    allocation_pct: int | None = Field(default=None, ge=1, le=100)
    start_date: date | None = None
    end_date: date | None = None
    notes: OptNote = None
    status: RosterStatus | None = None

    @model_validator(mode="after")
    def _has_changes(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        if (
            self.start_date is not None
            and self.end_date is not None
            and self.end_date < self.start_date
        ):
            raise ValueError("end_date must be on or after start_date")
        return self


class RosterRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    shift_id: uuid.UUID
    employee_code: str
    employee_name: str
    employee_id: uuid.UUID | None
    user_id: uuid.UUID | None
    role_title: str | None
    supervisor_name: str | None
    allocation_pct: int
    start_date: date
    end_date: date
    notes: str | None
    status: str
    created_at: datetime


class LeavePolicyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
    code: ShortCode
    annual_quota_days: Decimal = Field(ge=0, le=365, max_digits=5, decimal_places=1)
    is_paid: bool = True
    allow_half_day: bool = True
    allow_carry_forward: bool = False
    max_carry_forward_days: Decimal | None = Field(
        default=None, ge=0, le=365, max_digits=5, decimal_places=1
    )


class LeavePolicyRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    code: str
    annual_quota_days: Decimal
    is_paid: bool
    allow_half_day: bool = True
    allow_carry_forward: bool = False
    max_carry_forward_days: Decimal | None = None
    status: str
    created_at: datetime


class LeaveRequestCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy_id: uuid.UUID
    employee_code: EmpCode
    employee_name: Name
    employee_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    start_date: date
    end_date: date
    days_count: Decimal | None = Field(default=None, gt=0, le=365, max_digits=5, decimal_places=1)
    is_half_day: bool = False
    half_day_session: Literal["first_half", "second_half"] | None = None
    handover_to: Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None = (
        None
    )
    contact_during_leave: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)] | None
    ) = None
    reason: OptNote = None

    @model_validator(mode="after")
    def _check_dates(self) -> Self:
        if self.end_date < self.start_date:
            raise ValueError("end_date must be on or after start_date")
        if self.is_half_day and self.start_date != self.end_date:
            raise ValueError("Half-day leave requires start_date and end_date to be the same day")
        span = Decimal((self.end_date - self.start_date).days + 1)
        if self.days_count is not None and self.days_count > span:
            raise ValueError("days_count cannot exceed calendar day span")
        return self


class MyLeaveRequestCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy_id: uuid.UUID
    start_date: date
    end_date: date
    days_count: Decimal | None = Field(default=None, gt=0, le=365, max_digits=5, decimal_places=1)
    is_half_day: bool = False
    half_day_session: Literal["first_half", "second_half"] | None = None
    handover_to: Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None = (
        None
    )
    contact_during_leave: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)] | None
    ) = None
    reason: OptNote = None

    @model_validator(mode="after")
    def _check_dates(self) -> Self:
        if self.end_date < self.start_date:
            raise ValueError("end_date must be on or after start_date")
        if self.is_half_day and self.start_date != self.end_date:
            raise ValueError("Half-day leave requires start_date and end_date to be the same day")
        span = Decimal((self.end_date - self.start_date).days + 1)
        if self.days_count is not None and self.days_count > span:
            raise ValueError("days_count cannot exceed calendar day span")
        return self


class LeaveReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["approved", "rejected", "cancelled"]
    review_note: OptNote = None


class LeaveRequestRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    policy_id: uuid.UUID
    employee_code: str
    employee_name: str
    start_date: date
    end_date: date
    days_count: Decimal
    is_half_day: bool = False
    half_day_session: str | None = None
    handover_to: str | None = None
    contact_during_leave: str | None = None
    reason: str | None
    status: str
    review_note: str | None
    reviewed_at: datetime | None
    created_at: datetime


class TimesheetCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: uuid.UUID
    employee_code: EmpCode
    employee_name: Name
    employee_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    work_date: date
    task_category: Label
    regular_hours: Decimal = Field(ge=0, le=24, max_digits=5, decimal_places=2)
    overtime_hours: Decimal = Field(
        default=Decimal("0.00"), ge=0, le=24, max_digits=5, decimal_places=2
    )
    notes: OptNote = None
    activity_id: uuid.UUID | None = None
    submit: bool = True

    @model_validator(mode="after")
    def _check_hours(self) -> Self:
        total = self.regular_hours + self.overtime_hours
        if total <= 0 or total > 24:
            raise ValueError("Total hours must be greater than 0 and at most 24")
        return self


class MyTimesheetCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: uuid.UUID
    work_date: date
    task_category: Label
    regular_hours: Decimal = Field(ge=0, le=24, max_digits=5, decimal_places=2)
    overtime_hours: Decimal = Field(
        default=Decimal("0.00"), ge=0, le=24, max_digits=5, decimal_places=2
    )
    activity_id: uuid.UUID | None = None
    notes: OptNote = None
    submit: bool = True

    @model_validator(mode="after")
    def _check_hours(self) -> Self:
        total = self.regular_hours + self.overtime_hours
        if total <= 0 or total > 24:
            raise ValueError("Total hours must be greater than 0 and at most 24")
        return self


class TimesheetStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["submitted", "approved", "rejected"]
    rejection_note: OptNote = None


class TimesheetRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    employee_code: str
    employee_name: str
    work_date: date
    task_category: str
    regular_hours: Decimal
    overtime_hours: Decimal
    notes: str | None
    activity_id: uuid.UUID | None = None
    rejection_note: str | None = None
    attendance_hours: Decimal | None = None
    status: str
    approved_at: datetime | None
    created_at: datetime


class SalaryStructureCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_code: EmpCode
    employee_name: Name
    employee_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    basic_pay: Money
    allowances: Money = Decimal("0.00")
    deductions: Money = Decimal("0.00")
    epf_contribution: Money = Decimal("0.00")
    professional_tax: Money = Decimal("0.00")
    overtime_hourly_rate: Money = Decimal("0.00")
    effective_from: date


class SalaryStructureRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    employee_code: str
    employee_name: str
    basic_pay: Decimal
    allowances: Decimal
    deductions: Decimal
    epf_contribution: Decimal
    professional_tax: Decimal
    overtime_hourly_rate: Decimal
    effective_from: date
    status: str
    created_at: datetime


class PayRunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pay_month: date

    @model_validator(mode="after")
    def _first_of_month(self) -> Self:
        if self.pay_month.day != 1:
            raise ValueError("pay_month must be the first day of the month (YYYY-MM-01)")
        return self


class PayRunStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["approved", "paid"]


class PayRunRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    pay_month: date
    status: str
    employee_count: int
    total_gross: Decimal
    total_deductions: Decimal
    total_net: Decimal
    approved_at: datetime | None
    paid_at: datetime | None
    created_at: datetime


class PayslipSignatoryRead(BaseModel):
    """Who the payslips are signed by. The signature itself is only printed on the PDF."""

    model_config = ConfigDict(from_attributes=True)

    name: str
    title: str | None


class PayslipRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    pay_run_id: uuid.UUID
    employee_id: uuid.UUID | None = None
    employee_code: str
    employee_name: str
    pay_month: date | None = None
    pay_run_status: str | None = None
    paid_at: datetime | None = None
    designation: str | None = None
    department_name: str | None = None
    employment_type: str | None = None
    joined_on: date | None = None
    statutory_uan: str | None = None
    pf_no: str | None = None
    esic_no: str | None = None
    pan_last4: str | None = None
    bank_name: str | None = None
    bank_ifsc: str | None = None
    bank_account_last4: str | None = None
    basic_pay: Decimal
    allowances: Decimal
    overtime_hours: OvertimeHours
    overtime_pay: Decimal
    gross_pay: Decimal
    unpaid_leave_days: Decimal
    lop_deduction: Decimal
    epf_contribution: Decimal = Decimal("0.00")
    professional_tax: Decimal = Decimal("0.00")
    other_deductions: Decimal
    total_deductions: Decimal | None = None
    net_pay: Decimal

    @model_validator(mode="after")
    def _fill_total_deductions(self) -> Self:
        if self.total_deductions is None:
            self.total_deductions = (
                self.lop_deduction
                + self.epf_contribution
                + self.professional_tax
                + self.other_deductions
            ).quantize(Decimal("0.01"))
        return self


class AppraisalCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: uuid.UUID | None = None
    cycle_name: Label
    employee_code: EmpCode
    employee_name: Name
    employee_id: uuid.UUID | None = None
    reviewer_name: Name
    goals_summary: OptRemarks = None
    self_rating: int | None = Field(default=None, ge=1, le=5)


class AppraisalUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    self_rating: int | None = Field(default=None, ge=1, le=5)
    manager_rating: int | None = Field(default=None, ge=1, le=5)
    remarks: OptRemarks = None
    status: AppraisalStatus | None = None

    @model_validator(mode="after")
    def _has_changes(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        return self


class AppraisalRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID | None
    cycle_name: str
    employee_code: str
    employee_name: str
    reviewer_name: str
    goals_summary: str | None
    self_rating: int | None
    self_assessment_notes: str | None = None
    self_submitted_at: datetime | None = None
    manager_rating: int | None
    remarks: str | None
    status: str
    created_at: datetime


class MyAppraisalSelfReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    self_rating: int = Field(ge=1, le=5)
    self_assessment_notes: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)
    ]


class HolidayCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: uuid.UUID | None = None
    holiday_date: date
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    is_optional: bool = False


class HolidayRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID | None
    holiday_date: date
    name: str
    is_optional: bool
    status: str
    created_at: datetime


class LeaveAdjustmentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_id: uuid.UUID
    policy_id: uuid.UUID
    year: int = Field(ge=2000, le=2100)
    opening_balance: Decimal = Field(
        default=Decimal("0.0"), ge=0, le=365, max_digits=5, decimal_places=1
    )
    adjustment_days: Decimal = Field(
        default=Decimal("0.0"), ge=-365, le=365, max_digits=5, decimal_places=1
    )
    reason: OptNote = None


class LeaveAdjustmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    employee_id: uuid.UUID
    policy_id: uuid.UUID
    year: int
    opening_balance: Decimal
    adjustment_days: Decimal
    reason: str | None
    created_at: datetime


class LeaveBalanceRow(BaseModel):
    employee_id: uuid.UUID
    employee_code: str
    employee_name: str
    policy_id: uuid.UUID
    policy_code: str
    policy_name: str
    year: int
    opening_balance: Decimal
    adjusted_days: Decimal
    used_days: Decimal
    pending_days: Decimal
    available_days: Decimal


class BiometricSyncBatchCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: uuid.UUID
    batch_code: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)
    ]
    received_count: int = Field(ge=0, le=100000)
    processed_count: int = Field(ge=0, le=100000)
    failed_count: int = Field(default=0, ge=0, le=100000)
    error_summary: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=400)] | None
    ) = None

    @model_validator(mode="after")
    def _check_counts(self) -> Self:
        if self.processed_count + self.failed_count > self.received_count:
            raise ValueError("processed_count + failed_count cannot exceed received_count")
        return self


class BiometricSyncBatchRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    device_id: uuid.UUID
    batch_code: str
    received_count: int
    processed_count: int
    failed_count: int
    status: str
    error_summary: str | None
    reconciled: bool
    reconciled_at: datetime | None
    synced_at: datetime


class GhostSignalRead(BaseModel):
    employee_code: str
    employee_name: str
    project_id: uuid.UUID | None
    signal_type: str
    severity: str
    detail: str
    advisory: bool = True


class GhostSignalsOut(BaseModel):
    items: list[GhostSignalRead]
    advisory_note: str
