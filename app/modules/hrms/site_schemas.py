"""Request and response schemas for daily worker attendance and generated muster rolls."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

Remarks = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]
Hours = Annotated[Decimal, Field(ge=0, le=24, max_digits=5, decimal_places=2)]

AttendanceStatus = Literal["present", "absent", "half_day"]
AttendanceState = Literal["recorded", "submitted", "hr_verified", "locked"]
MusterStatus = Literal["draft", "submitted", "hr_verified", "locked", "returned"]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class AttendanceCreate(_In):
    worker_id: uuid.UUID
    work_date: date
    shift_id: uuid.UUID
    status: AttendanceStatus
    work_site_id: uuid.UUID | None = None
    location_id: uuid.UUID | None = None
    activity_id: uuid.UUID | None = None
    check_in_at: datetime | None = None
    check_out_at: datetime | None = None
    break_minutes: Annotated[int, Field(ge=0, le=600)] | None = None
    regular_hours: Hours | None = None
    overtime_hours: Hours = Decimal("0")
    remarks: Remarks | None = None
    client_ref: uuid.UUID | None = None

    @model_validator(mode="after")
    def _times(self) -> "AttendanceCreate":
        if (
            self.check_in_at is not None
            and self.check_out_at is not None
            and self.check_out_at <= self.check_in_at
        ):
            raise ValueError("check_out_at must be after check_in_at")
        if self.status == "absent" and self.overtime_hours > 0:
            raise ValueError("an absent worker cannot have overtime")
        return self


class AttendanceBulk(_In):
    items: Annotated[list[AttendanceCreate], Field(min_length=1, max_length=200)]


class AttendanceUpdate(_In):
    """Changes allowed while the day is still ``recorded``. A reason is always required and is kept
    in the change history."""

    status: AttendanceStatus | None = None
    check_in_at: datetime | None = None
    check_out_at: datetime | None = None
    break_minutes: Annotated[int, Field(ge=0, le=600)] | None = None
    regular_hours: Hours | None = None
    overtime_hours: Hours | None = None
    remarks: Remarks | None = None
    reason: Reason

    @field_validator("check_in_at", "check_out_at")
    @classmethod
    def _timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("Attendance times must include a timezone.")
        return value

    @model_validator(mode="after")
    def _has_a_change(self) -> "AttendanceUpdate":
        if not (self.model_fields_set - {"reason"}):
            raise ValueError("Provide at least one field to change.")
        return self


class AttendanceRead(_Out):
    id: uuid.UUID
    attendance_code: str
    work_date: date
    project_id: uuid.UUID
    work_site_id: uuid.UUID
    contractor_id: uuid.UUID
    work_order_id: uuid.UUID
    worker_id: uuid.UUID
    trade_id: uuid.UUID
    shift_id: uuid.UUID
    status: str
    check_in_at: datetime | None
    check_out_at: datetime | None
    regular_hours: Decimal
    overtime_hours: Decimal
    overtime_state: str
    payable_days: Decimal
    daily_rate: Decimal | None = None
    overtime_rate: Decimal | None = None
    total_wage: Decimal | None = None
    remarks: str | None
    state: str
    muster_roll_id: uuid.UUID | None


class AttendanceBulkItem(BaseModel):
    index: int
    ok: bool
    attendance: AttendanceRead | None = None
    error: str | None = None


class AttendanceBulkResult(BaseModel):
    created: int
    failed: int
    items: list[AttendanceBulkItem]


class MusterGenerate(_In):
    work_order_id: uuid.UUID
    work_date: date
    shift_id: uuid.UUID


class MusterReturn(_In):
    reason: Reason


class MusterLineRead(_Out):
    id: uuid.UUID
    attendance_id: uuid.UUID
    worker_id: uuid.UUID
    worker_code: str
    worker_name: str
    trade_name: str | None
    status: str
    payable_days: Decimal
    regular_hours: Decimal
    overtime_hours: Decimal
    daily_rate: Decimal | None = None
    overtime_rate: Decimal | None = None
    regular_amount: Decimal | None = None
    overtime_amount: Decimal | None = None
    total_amount: Decimal | None = None


class MusterRead(_Out):
    id: uuid.UUID
    project_id: uuid.UUID
    contractor_id: uuid.UUID | None
    work_order_id: uuid.UUID | None
    shift_id: uuid.UUID | None
    work_date: date
    status: str
    source: str
    worker_count: int
    present_count: int
    absent_count: int
    half_day_count: int
    regular_hours: Decimal
    total_overtime_hours: Decimal
    regular_wages: Decimal | None = None
    overtime_wages: Decimal | None = None
    total_wage: Decimal | None = None
    return_reason: str | None
    generated_at: datetime | None
    submitted_at: datetime | None
    verified_at: datetime | None
    locked_at: datetime | None
    version: int
    lines: list[MusterLineRead] | None = None


# ---- who works where (site assignments) ----------------------------------------------------------


class AssignmentCreate(_In):
    account_id: uuid.UUID
    project_id: uuid.UUID
    work_site_id: uuid.UUID | None = None  # none means every site of the project
    role: Literal["site_manager", "site_supervisor"] = "site_manager"
    valid_from: date | None = None
    valid_to: date | None = None

    @model_validator(mode="after")
    def _window(self) -> "AssignmentCreate":
        if self.valid_from and self.valid_to and self.valid_to < self.valid_from:
            raise ValueError("valid_to must be on or after valid_from")
        return self


class AssignmentRead(_Out):
    id: uuid.UUID
    account_id: uuid.UUID
    person_name: str
    person_email: str
    project_id: uuid.UUID
    project_name: str
    work_site_id: uuid.UUID | None
    work_site_name: str | None
    role: str
    status: str
    valid_from: date
    valid_to: date | None


class AssignmentPerson(_Out):
    account_id: uuid.UUID
    name: str
    email: str


class AssignmentProject(_Out):
    id: uuid.UUID
    name: str


class AssignmentSite(_Out):
    id: uuid.UUID
    project_id: uuid.UUID
    name: str


class AssignmentOptions(_Out):
    """What the assignment form offers: people whose HRMS role records attendance, and places."""

    people: list[AssignmentPerson]
    projects: list[AssignmentProject]
    sites: list[AssignmentSite]


class SiteMusterGenerate(_In):
    project_id: uuid.UUID
    work_site_id: uuid.UUID
    work_date: date


class SiteMusterRollLineRead(_Out):
    id: uuid.UUID
    attendance_id: uuid.UUID
    worker_id: uuid.UUID
    worker_code: str
    worker_name: str
    trade_name: str
    status: str
    payable_days: Decimal
    regular_hours: Decimal
    overtime_hours: Decimal
    overtime_status: str
    daily_rate: Decimal | None = None
    total_wage: Decimal | None = None


class SiteMusterRollRead(_Out):
    id: uuid.UUID
    project_id: uuid.UUID
    work_site_id: uuid.UUID
    contractor_id: uuid.UUID
    contractor_name: str
    work_order_id: uuid.UUID
    work_order_no: str
    shift_id: uuid.UUID
    shift_name: str
    work_date: date
    attendance_count: int
    present_count: int
    absent_count: int
    half_day_count: int
    total_payable_days: Decimal
    total_regular_hours: Decimal
    total_overtime_hours: Decimal
    total_wage: Decimal | None = None
    status: str
    return_reason: str | None
    created_at: datetime
    lines: list[SiteMusterRollLineRead]
