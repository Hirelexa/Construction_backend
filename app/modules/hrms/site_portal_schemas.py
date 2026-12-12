"""Schemas for the Site Manager portal: scope, home summary, the attendance pick-lists, and the
attendance records as the portal screens read and write them (one record per worker per day)."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

Status = Literal["present", "absent", "half_day"]
Hours = Annotated[Decimal, Field(ge=0, le=24, max_digits=5, decimal_places=2)]
Remarks = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and (value.tzinfo is None or value.utcoffset() is None):
        raise ValueError("Attendance times must include a timezone.")
    return value


class SiteScopeAssignment(_Out):
    project_id: uuid.UUID
    project_code: str
    project_name: str
    site_id: uuid.UUID | None
    site_name: str | None
    role: str
    valid_from: date
    valid_to: date | None


class SiteScopeRead(_Out):
    as_of: date
    assignments: list[SiteScopeAssignment]


class SiteHomeSummary(_Out):
    work_date: date
    deployed_workers: int
    attendance_recorded: int
    present: int
    absent: int
    half_day: int
    not_yet_marked: int
    overtime_pending_hr: int
    attendance_exceptions: int
    musters_to_submit: int
    musters_returned: int
    replacements_open: int
    invoices_to_verify: int
    planned_manpower: int = 0
    deployed_manpower: int = 0
    manpower_shortage: int = 0
    active_contractors: int = 0
    open_safety_issues: int = 0


class SiteOption(_Out):
    id: uuid.UUID
    name: str


class ShiftOption(_Out):
    id: uuid.UUID
    name: str
    start_time: str
    end_time: str
    break_minutes: int


class WorkerOption(_Out):
    allocation_id: uuid.UUID
    worker_id: uuid.UUID
    worker_code: str
    full_name: str
    trade_id: uuid.UUID
    trade_name: str
    skill_level: str
    contractor_id: uuid.UUID
    contractor_name: str
    work_order_id: uuid.UUID
    work_order_no: str
    shift_id: uuid.UUID | None
    shift_name: str | None
    default_activity_id: uuid.UUID | None = None
    default_activity_name: str | None = None
    default_location_id: uuid.UUID | None = None
    default_location_label: str | None = None


class LocationOption(_Out):
    id: uuid.UUID
    label: str


class ActivityOption(_Out):
    id: uuid.UUID
    code: str
    name: str
    uom: str | None


class AttendanceOptions(_Out):
    sites: list[SiteOption]
    workers: list[WorkerOption]
    shifts: list[ShiftOption]
    locations: list[LocationOption]
    activities: list[ActivityOption]


class PortalAttendanceCreate(_In):
    client_ref: uuid.UUID
    work_date: date
    project_id: uuid.UUID
    work_site_id: uuid.UUID
    location_id: uuid.UUID | None = None
    activity_id: uuid.UUID | None = None
    contractor_id: uuid.UUID
    work_order_id: uuid.UUID
    worker_id: uuid.UUID
    shift_id: uuid.UUID
    status: Status
    check_in_at: datetime | None = None
    check_out_at: datetime | None = None
    break_minutes: Annotated[int, Field(ge=0, le=600)] = 0
    overtime_hours: Hours = Decimal("0")
    remarks: Remarks | None = None

    @field_validator("check_in_at", "check_out_at")
    @classmethod
    def _tz(cls, value: datetime | None) -> datetime | None:
        return _aware(value)

    @model_validator(mode="after")
    def _consistent(self) -> "PortalAttendanceCreate":
        if (
            self.check_in_at is not None
            and self.check_out_at is not None
            and self.check_out_at <= self.check_in_at
        ):
            raise ValueError("check_out_at must be after check_in_at")
        if self.status == "absent" and self.overtime_hours > 0:
            raise ValueError("an absent worker cannot have overtime")
        return self


class PortalAttendanceBulk(_In):
    records: Annotated[list[PortalAttendanceCreate], Field(min_length=1, max_length=200)]


class PortalAttendanceUpdate(_In):
    status: Status | None = None
    check_in_at: datetime | None = None
    check_out_at: datetime | None = None
    break_minutes: Annotated[int, Field(ge=0, le=600)] | None = None
    overtime_hours: Hours | None = None
    remarks: Remarks | None = None
    reason: Reason

    @field_validator("check_in_at", "check_out_at")
    @classmethod
    def _tz(cls, value: datetime | None) -> datetime | None:
        return _aware(value)

    @model_validator(mode="after")
    def _has_a_change(self) -> "PortalAttendanceUpdate":
        if not (self.model_fields_set - {"reason"}):
            raise ValueError("Provide at least one field to change.")
        return self


class PortalAttendanceRead(_Out):
    id: uuid.UUID
    attendance_code: str
    work_date: date
    project_id: uuid.UUID
    work_site_id: uuid.UUID
    location_id: uuid.UUID | None
    contractor_id: uuid.UUID
    work_order_id: uuid.UUID | None
    worker_id: uuid.UUID
    trade_id: uuid.UUID
    activity_id: uuid.UUID | None
    shift_id: uuid.UUID
    status: str
    check_in_at: datetime | None
    check_out_at: datetime | None
    break_minutes: int | None
    regular_hours: Decimal
    overtime_hours: Decimal
    payable_days: Decimal
    daily_rate: Decimal | None = None
    overtime_rate: Decimal | None = None
    total_wage: Decimal | None = None
    overtime_status: str = Field(validation_alias=AliasChoices("overtime_status", "overtime_state"))
    source: str
    remarks: str | None
    state: str
    recorded_at: datetime


class AttendanceChangeRead(_Out):
    id: uuid.UUID
    field: str
    previous_value: str | None
    new_value: str | None
    reason: str
    changed_by: uuid.UUID
    changed_at: datetime
    correction_request_id: uuid.UUID | None


class BulkItemResult(_Out):
    index: int
    client_ref: uuid.UUID
    result: Literal["created", "duplicate", "rejected"]
    attendance_code: str | None = None
    message: str | None = None


class BulkResult(_Out):
    results: list[BulkItemResult]


class AttendanceException(_Out):
    kind: Literal["not_marked", "missing_check_out", "missing_check_in"]
    work_date: date
    project_id: uuid.UUID
    project_name: str
    worker_id: uuid.UUID
    worker_code: str
    worker_name: str
    contractor_name: str
    work_order_no: str
    attendance_id: uuid.UUID | None = None


class OvertimeSet(_In):
    overtime_hours: Hours
    reason: Reason


class OvertimeDecision(_In):
    approve: bool
    note: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]
        | None
    ) = None


class OvertimeRow(_Out):
    id: uuid.UUID
    attendance_code: str
    work_date: date
    project_id: uuid.UUID
    project_name: str
    worker_id: uuid.UUID
    worker_code: str
    worker_name: str
    contractor_name: str
    work_order_no: str
    overtime_hours: Decimal
    overtime_state: str
    state: str
    max_per_day: Decimal | None = None


class OvertimeRegister(_Out):
    hr_threshold_hours: Decimal
    total_hours: Decimal
    pending_hr: int
    items: list[OvertimeRow]


class MonthlyWorker(_Out):
    worker_id: uuid.UUID
    worker_code: str
    worker_name: str
    trade_name: str | None
    days: dict[str, str]
    present: int
    half_days: int
    absent: int
    payable_days: Decimal
    overtime_hours: Decimal


class MonthlyContractor(_Out):
    contractor_id: uuid.UUID
    contractor_name: str
    workers: list[MonthlyWorker]
    payable_days: Decimal
    overtime_hours: Decimal


class MonthlyMuster(_Out):
    month: str
    days_in_month: int
    recorded_days: int
    locked_days: int
    all_locked: bool
    contractors: list[MonthlyContractor]
