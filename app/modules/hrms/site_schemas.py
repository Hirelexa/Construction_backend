"""Site portal request and response contracts."""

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

SiteLocationPart = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)
]


class SiteLocationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    work_site_id: uuid.UUID
    tower: SiteLocationPart | None = None
    floor: SiteLocationPart | None = None
    zone: SiteLocationPart | None = None

    @model_validator(mode="after")
    def _has_a_location_component(self) -> "SiteLocationCreate":
        if not any((self.tower, self.floor, self.zone)):
            raise ValueError("Provide a tower, floor, or zone.")
        return self


class SiteLocationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    work_site_id: uuid.UUID
    tower: str | None
    floor: str | None
    zone: str | None


class SiteActivityCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: uuid.UUID
    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    wbs_ref: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] | None = None
    uom: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30)]
    parent_id: uuid.UUID | None = None


class SiteActivityRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    code: str
    name: str
    wbs_ref: str | None
    uom: str
    parent_id: uuid.UUID | None
    status: str


class SiteAttendanceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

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
    status: Literal["present", "absent", "half_day"]
    check_in_at: datetime | None = None
    check_out_at: datetime | None = None
    break_minutes: Annotated[int, Field(ge=0, le=240)] = 0
    overtime_hours: Annotated[Decimal, Field(ge=0, le=24, max_digits=4, decimal_places=2)] = (
        Decimal("0")
    )
    remarks: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None
    evidence_key: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None
    ) = None

    @model_validator(mode="after")
    def _attendance_times(self) -> "SiteAttendanceCreate":
        if self.status == "absent":
            if self.check_in_at is not None or self.check_out_at is not None:
                raise ValueError("Absent attendance cannot include punch times.")
            if self.overtime_hours:
                raise ValueError("Absent attendance cannot include overtime.")
            return self
        if self.check_in_at is None or self.check_out_at is None:
            raise ValueError("Present attendance requires check-in and check-out timestamps.")
        if (
            self.check_in_at.tzinfo is None
            or self.check_in_at.utcoffset() is None
            or self.check_out_at.tzinfo is None
            or self.check_out_at.utcoffset() is None
        ):
            raise ValueError("Attendance timestamps must include a timezone.")
        if self.check_out_at <= self.check_in_at:
            raise ValueError("Check-out must be later than check-in.")
        return self


class SiteAttendanceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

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
    overtime_status: str
    source: str
    remarks: str | None
    state: str
    recorded_at: datetime


class SiteAttendanceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["present", "absent", "half_day"] | None = None
    check_in_at: datetime | None = None
    check_out_at: datetime | None = None
    break_minutes: Annotated[int, Field(ge=0, le=240)] | None = None
    overtime_hours: (
        Annotated[Decimal, Field(ge=0, le=24, max_digits=4, decimal_places=2)] | None
    ) = None
    remarks: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]

    @field_validator("check_in_at", "check_out_at")
    @classmethod
    def _require_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("Attendance timestamps must include a timezone.")
        return value

    @model_validator(mode="after")
    def _has_changes(self) -> "SiteAttendanceUpdate":
        if not (self.model_fields_set - {"reason"}):
            raise ValueError("At least one attendance field must be provided.")
        return self


class SiteAttendanceChangeRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    field: str
    previous_value: str | None
    new_value: str | None
    reason: str
    changed_by: uuid.UUID
    changed_at: datetime
    correction_request_id: uuid.UUID | None


class SiteMusterPreviewLine(BaseModel):
    attendance_id: uuid.UUID
    attendance_code: str
    worker_id: uuid.UUID
    worker_code: str
    worker_name: str
    contractor_id: uuid.UUID
    contractor_name: str
    work_order_id: uuid.UUID
    work_order_no: str
    shift_id: uuid.UUID
    shift_name: str
    status: str
    payable_days: Decimal
    regular_hours: Decimal
    overtime_hours: Decimal
    overtime_status: str
    daily_rate: Decimal | None = None
    total_wage: Decimal | None = None


class SiteMusterPreviewRead(BaseModel):
    work_date: date
    project_id: uuid.UUID
    work_site_id: uuid.UUID
    total_attendance: int
    present: int
    absent: int
    half_day: int
    total_payable_days: Decimal
    total_regular_hours: Decimal
    total_overtime_hours: Decimal
    total_wage: Decimal | None = None
    lines: list[SiteMusterPreviewLine]


class SiteMusterGenerate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: uuid.UUID
    work_site_id: uuid.UUID
    work_date: date


class SiteMusterRollLineRead(BaseModel):
    id: uuid.UUID
    attendance_id: uuid.UUID
    attendance_code: str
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


class SiteMusterRollRead(BaseModel):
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


class SiteMusterReturn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class SiteAttendanceExceptionRead(BaseModel):
    id: uuid.UUID
    attendance_code: str
    work_date: date
    worker_id: uuid.UUID
    worker_code: str
    worker_name: str
    contractor_id: uuid.UUID
    contractor_name: str
    status: str
    state: str
    overtime_status: str
    issues: list[str]


class SiteAttendanceCorrectionChanges(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["present", "absent", "half_day"] | None = None
    check_in_at: datetime | None = None
    check_out_at: datetime | None = None
    break_minutes: Annotated[int, Field(ge=0, le=240)] | None = None
    overtime_hours: (
        Annotated[Decimal, Field(ge=0, le=24, max_digits=4, decimal_places=2)] | None
    ) = None
    remarks: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None

    @field_validator("check_in_at", "check_out_at")
    @classmethod
    def _require_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("Attendance timestamps must include a timezone.")
        return value

    @model_validator(mode="after")
    def _has_changes(self) -> "SiteAttendanceCorrectionChanges":
        if not self.model_fields_set:
            raise ValueError("At least one proposed attendance field is required.")
        return self


class SiteAttendanceCorrectionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposed_changes: SiteAttendanceCorrectionChanges
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class SiteAttendanceCorrectionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    target_attendance_id: uuid.UUID
    proposed_changes: dict[str, object]
    reason: str
    status: str
    decision_note: str | None
    created_at: datetime


class SiteAttendanceBulkCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    records: Annotated[list[SiteAttendanceCreate], Field(min_length=1, max_length=200)]


class SiteAttendanceBulkResult(BaseModel):
    index: int
    client_ref: uuid.UUID
    result: Literal["created", "duplicate", "rejected"]
    attendance_code: str | None = None
    message: str | None = None


class SiteAttendanceBulkRead(BaseModel):
    results: list[SiteAttendanceBulkResult]
