"""Request and response shapes of the HRMS API. Requests refuse unknown fields."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

EmploymentType = Literal["full_time", "part_time", "contract", "intern"]
WorkerKind = Literal["office", "site", "both"]
EmployeeStatus = Literal["active", "on_notice", "exited"]
PositionStatus = Literal["open", "on_hold", "closed"]
CandidateStage = Literal["applied", "screening", "interview", "offer", "hired", "rejected"]
AttendanceSource = Literal["qr_gps", "biometric", "manual"]
AttendanceStatus = Literal["working", "present", "absent"]
DeviceStatus = Literal["active", "disabled"]

Name = Annotated[str, Field(min_length=1, max_length=160)]
ShortText = Annotated[str, Field(min_length=1, max_length=200)]
LongText = Annotated[str, Field(max_length=2000)]
Latitude = Annotated[Decimal, Field(ge=-90, le=90, max_digits=9, decimal_places=6)]
Longitude = Annotated[Decimal, Field(ge=-180, le=180, max_digits=9, decimal_places=6)]


ProjectIds = Annotated[list[uuid.UUID], Field(max_length=50)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ProjectRef(BaseModel):
    id: uuid.UUID
    name: str


def _with_projects(data: Any) -> Any:
    """A database row carries the projects as two parallel lists; the API shows them as pairs."""
    if isinstance(data, dict) and "project_ids" in data:
        data = dict(data)
        ids = data.pop("project_ids") or []
        names = data.pop("project_names") or []
        data["projects"] = [{"id": i, "name": n} for i, n in zip(ids, names, strict=True)]
    return data


# --- departments ------------------------------------------------------------------------------


class DepartmentCreate(Strict):
    name: Annotated[str, Field(min_length=1, max_length=120)]
    code: Annotated[str, Field(min_length=1, max_length=20)] | None = None
    description: LongText | None = None
    parent_id: uuid.UUID | None = None
    head_id: uuid.UUID | None = None


class DepartmentUpdate(Strict):
    """Only the fields sent change; ``null`` clears a parent, a head, a code or a description."""

    name: Annotated[str, Field(min_length=1, max_length=120)] | None = None
    code: Annotated[str, Field(min_length=1, max_length=20)] | None = None
    description: LongText | None = None
    parent_id: uuid.UUID | None = None
    head_id: uuid.UUID | None = None
    is_active: bool | None = None


class DepartmentOut(BaseModel):
    id: uuid.UUID
    name: str
    code: str | None
    description: str | None
    parent_id: uuid.UUID | None
    parent_name: str | None
    head_id: uuid.UUID | None
    head_name: str | None
    is_active: bool
    headcount: int  # people who have not left
    open_positions: int


# --- employees --------------------------------------------------------------------------------


class EmployeeCreate(Strict):
    full_name: Name
    email: Annotated[str, Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")] | None = (
        None
    )
    phone: Annotated[str, Field(min_length=5, max_length=20, pattern=r"^[0-9+\-\s()]+$")] | None = (
        None
    )
    designation: ShortText | None = None
    department_id: uuid.UUID | None = None
    manager_id: uuid.UUID | None = None
    project_ids: ProjectIds = Field(default_factory=list)
    user_id: uuid.UUID | None = None
    employment_type: EmploymentType = "full_time"
    worker_kind: WorkerKind = "office"
    joined_on: date
    address: LongText | None = None
    emergency_contact_name: ShortText | None = None
    emergency_contact_phone: Annotated[str, Field(max_length=20)] | None = None
    notes: LongText | None = None
    date_of_birth: date | None = None
    gender: ShortText | None = None
    blood_group: Annotated[str, Field(max_length=10)] | None = None
    personal_email: (
        Annotated[str, Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")] | None
    ) = None
    alternate_phone: (
        Annotated[str, Field(min_length=5, max_length=30, pattern=r"^[0-9+\-\s()]+$")] | None
    ) = None
    permanent_address: LongText | None = None
    probation_end_date: date | None = None
    grade: Annotated[str, Field(max_length=40)] | None = None
    statutory_uan: Annotated[str, Field(max_length=20)] | None = None
    pf_no: Annotated[str, Field(max_length=30)] | None = None
    esic_no: Annotated[str, Field(max_length=30)] | None = None
    bank_name: Annotated[str, Field(max_length=120)] | None = None
    bank_ifsc: Annotated[str, Field(max_length=20)] | None = None
    pan: Annotated[str, Field(max_length=20)] | None = None
    bank_account: Annotated[str, Field(max_length=30)] | None = None
    # An HRMS role: send a sign-in invitation that opens HRMS only, with this role.
    invite_module_role_id: uuid.UUID | None = None


class EmployeeUpdate(Strict):
    """Only the fields sent change; ``null`` clears an optional field."""

    full_name: Name | None = None
    email: Annotated[str, Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")] | None = (
        None
    )
    phone: Annotated[str, Field(min_length=5, max_length=20, pattern=r"^[0-9+\-\s()]+$")] | None = (
        None
    )
    designation: ShortText | None = None
    department_id: uuid.UUID | None = None
    manager_id: uuid.UUID | None = None
    project_ids: ProjectIds | None = None  # the full list; null or [] means no project
    user_id: uuid.UUID | None = None
    employment_type: EmploymentType | None = None
    worker_kind: WorkerKind | None = None
    joined_on: date | None = None
    address: LongText | None = None
    emergency_contact_name: ShortText | None = None
    emergency_contact_phone: Annotated[str, Field(max_length=20)] | None = None
    notes: LongText | None = None
    date_of_birth: date | None = None
    gender: ShortText | None = None
    blood_group: Annotated[str, Field(max_length=10)] | None = None
    personal_email: (
        Annotated[str, Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")] | None
    ) = None
    alternate_phone: (
        Annotated[str, Field(min_length=5, max_length=30, pattern=r"^[0-9+\-\s()]+$")] | None
    ) = None
    permanent_address: LongText | None = None
    probation_end_date: date | None = None
    grade: Annotated[str, Field(max_length=40)] | None = None
    statutory_uan: Annotated[str, Field(max_length=20)] | None = None
    pf_no: Annotated[str, Field(max_length=30)] | None = None
    esic_no: Annotated[str, Field(max_length=30)] | None = None
    bank_name: Annotated[str, Field(max_length=120)] | None = None
    bank_ifsc: Annotated[str, Field(max_length=20)] | None = None
    pan: Annotated[str, Field(max_length=20)] | None = None
    bank_account: Annotated[str, Field(max_length=30)] | None = None
    # An HRMS role: send a sign-in invitation that opens HRMS only, with this role.
    invite_module_role_id: uuid.UUID | None = None


class EmployeeStatusChange(Strict):
    status: EmployeeStatus
    exited_on: date | None = None

    @model_validator(mode="after")
    def _exit_date(self) -> Self:
        if self.status != "exited" and self.exited_on is not None:
            raise ValueError("An exit date goes only with the status 'exited'.")
        return self


class EmployeeRow(BaseModel):
    id: uuid.UUID
    employee_code: str
    full_name: str
    email: str | None
    phone: str | None
    designation: str | None
    department_id: uuid.UUID | None
    department_name: str | None
    manager_id: uuid.UUID | None
    manager_name: str | None
    projects: list[ProjectRef]
    employment_type: EmploymentType
    worker_kind: WorkerKind
    status: EmployeeStatus
    joined_on: date
    exited_on: date | None
    has_login: bool

    @model_validator(mode="before")
    @classmethod
    def _projects(cls, data: Any) -> Any:
        return _with_projects(data)


class EmployeeDetail(EmployeeRow):
    user_id: uuid.UUID | None
    user_email: str | None
    user_role_id: uuid.UUID | None = None
    user_role_name: str | None = None
    address: str | None
    emergency_contact_name: str | None
    emergency_contact_phone: str | None
    notes: str | None
    date_of_birth: date | None = None
    gender: str | None = None
    blood_group: str | None = None
    personal_email: str | None = None
    alternate_phone: str | None = None
    permanent_address: str | None = None
    probation_end_date: date | None = None
    grade: str | None = None
    statutory_uan: str | None = None
    pf_no: str | None = None
    esic_no: str | None = None
    bank_name: str | None = None
    bank_ifsc: str | None = None
    pan_last4: str | None = None
    bank_account_last4: str | None = None
    created_at: datetime


class EmployeeRevealRequest(Strict):
    field: Literal["pan", "bank_account"]
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]


class EmployeeRevealResponse(BaseModel):
    field: Literal["pan", "bank_account"]
    value: str


class EmployeeHistoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    employee_id: uuid.UUID
    event_type: str
    field_name: str
    previous_value: str | None
    new_value: str | None
    effective_date: date | None
    changed_by: uuid.UUID | None
    changed_by_name: str | None = None
    created_at: datetime


class EmployeePage(BaseModel):
    items: list[EmployeeRow]
    total: int
    limit: int
    offset: int
    counts: dict[str, int]  # by status, for the filter chips (not narrowed by the status filter)


class LinkableUser(BaseModel):
    id: uuid.UUID
    name: str
    email: str
    role_id: uuid.UUID | None = None
    role_name: str | None = None


# --- recruitment ------------------------------------------------------------------------------


JobBoard = Literal["indeed", "naukri", "linkedin", "other"]
QuestionType = Literal["text", "textarea", "file"]


class ApplicationQuestion(Strict):
    id: Annotated[str, Field(min_length=1, max_length=64)]
    label: Annotated[str, Field(min_length=1, max_length=200)]
    type: QuestionType = "text"
    required: bool = False


class AttachmentRef(BaseModel):
    question_id: str
    filename: str


class PositionCreate(Strict):
    department_id: uuid.UUID
    title: Name
    openings: Annotated[int, Field(ge=1, le=500)] = 1
    employment_type: EmploymentType = "full_time"
    project_ids: ProjectIds = Field(default_factory=list)
    description: LongText | None = None
    job_boards: list[JobBoard] = Field(default_factory=list)
    application_questions: list[ApplicationQuestion] = Field(default_factory=list)


class PositionUpdate(Strict):
    title: Name | None = None
    openings: Annotated[int, Field(ge=1, le=500)] | None = None
    employment_type: EmploymentType | None = None
    project_ids: ProjectIds | None = None  # the full list; null or [] means no project
    description: LongText | None = None
    status: PositionStatus | None = None
    job_boards: list[JobBoard] | None = None
    application_questions: list[ApplicationQuestion] | None = None


class PositionPublishRequest(Strict):
    boards: list[JobBoard] = Field(min_length=1)


class PositionOut(BaseModel):
    id: uuid.UUID
    title: str
    department_id: uuid.UUID
    department_name: str
    projects: list[ProjectRef]
    openings: int
    employment_type: EmploymentType
    description: str | None
    status: PositionStatus
    opened_on: date
    closed_on: date | None
    share_token: str
    job_boards: list[str] = Field(default_factory=list)
    board_statuses: dict[str, str] = Field(default_factory=dict)
    application_questions: list[ApplicationQuestion] = Field(default_factory=list)
    hired: int
    in_pipeline: int  # candidates still in play (not hired, not rejected)
    candidates: int

    @model_validator(mode="before")
    @classmethod
    def _projects(cls, data: Any) -> Any:
        return _with_projects(data)


class PublicPositionRead(BaseModel):
    id: uuid.UUID
    title: str
    department_name: str
    organization_name: str
    employment_type: EmploymentType
    openings: int
    projects: list[ProjectRef]
    description: str | None
    opened_on: date
    status: PositionStatus
    application_questions: list[ApplicationQuestion] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _projects(cls, data: Any) -> Any:
        return _with_projects(data)


class PublicCandidateApply(Strict):
    full_name: Name
    email: Annotated[str, Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")]
    phone: Annotated[str, Field(min_length=5, max_length=20, pattern=r"^[0-9+\-\s()]+$")]
    notes: LongText | None = None


class PublicApplyResponse(BaseModel):
    candidate_id: uuid.UUID
    position_title: str
    message: str


class CandidateCreate(Strict):
    position_id: uuid.UUID
    full_name: Name
    email: Annotated[str, Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")] | None = (
        None
    )
    phone: Annotated[str, Field(min_length=5, max_length=20, pattern=r"^[0-9+\-\s()]+$")] | None = (
        None
    )
    source: Annotated[str, Field(max_length=80)] | None = None
    notes: LongText | None = None


class CandidateUpdate(Strict):
    full_name: Name | None = None
    email: Annotated[str, Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")] | None = (
        None
    )
    phone: Annotated[str, Field(min_length=5, max_length=20, pattern=r"^[0-9+\-\s()]+$")] | None = (
        None
    )
    source: Annotated[str, Field(max_length=80)] | None = None
    notes: LongText | None = None


class CandidateStageChange(Strict):
    """Move a candidate along the pipeline. ``hired`` goes through the hire action instead."""

    stage: Literal["applied", "screening", "interview", "offer", "rejected"]
    rejected_reason: Annotated[str, Field(min_length=1, max_length=500)] | None = None

    @model_validator(mode="after")
    def _reason(self) -> Self:
        if self.stage == "rejected" and not self.rejected_reason:
            raise ValueError("Say why the candidate was rejected.")
        if self.stage != "rejected" and self.rejected_reason is not None:
            raise ValueError("A reason goes only with the stage 'rejected'.")
        return self


class CandidateHire(Strict):
    """What the new employee needs; the rest is taken from the candidate and the position."""

    joined_on: date
    designation: ShortText | None = None
    worker_kind: WorkerKind = "office"
    manager_id: uuid.UUID | None = None


class CandidateOut(BaseModel):
    id: uuid.UUID
    position_id: uuid.UUID
    position_title: str
    department_name: str
    full_name: str
    email: str | None
    phone: str | None
    source: str | None
    stage: CandidateStage
    notes: str | None
    answers: dict[str, str] = Field(default_factory=dict)
    resume_filename: str | None = None
    attachment_files: list[AttachmentRef] = Field(default_factory=list)
    rejected_reason: str | None
    employee_id: uuid.UUID | None
    stage_changed_at: datetime
    created_at: datetime


class CandidatePage(BaseModel):
    items: list[CandidateOut]
    total: int
    limit: int
    offset: int
    by_stage: dict[str, int]


# --- work sites and attendance ----------------------------------------------------------------


class WorkSiteCreate(Strict):
    project_id: uuid.UUID
    name: Annotated[str, Field(min_length=1, max_length=120)]
    latitude: Latitude
    longitude: Longitude
    radius_m: Annotated[int, Field(ge=10, le=5000)] = 100


class WorkSiteUpdate(Strict):
    name: Annotated[str, Field(min_length=1, max_length=120)] | None = None
    latitude: Latitude | None = None
    longitude: Longitude | None = None
    radius_m: Annotated[int, Field(ge=10, le=5000)] | None = None
    is_active: bool | None = None


class WorkSiteOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    project_name: str
    name: str
    latitude: Decimal
    longitude: Decimal
    radius_m: int
    is_active: bool
    # The code printed on the poster; only people who manage HRMS see it.
    qr_token: str | None
    checked_in_now: int


class Punch(Strict):
    """A person scanned a site's QR code. The phone's position is checked on the server."""

    qr_token: Annotated[str, Field(min_length=10, max_length=100)]
    latitude: Latitude
    longitude: Longitude
    accuracy_m: Annotated[Decimal, Field(ge=0, le=100000)] | None = None


class AttendanceRecordOut(BaseModel):
    id: uuid.UUID
    employee_id: uuid.UUID
    employee_code: str
    employee_name: str
    work_date: date
    work_site_id: uuid.UUID | None
    work_site_name: str | None
    check_in_at: datetime
    check_out_at: datetime | None
    hours: Decimal | None
    source: AttendanceSource
    in_distance_m: int | None
    out_distance_m: int | None
    note: str | None
    corrected: bool
    corrected_reason: str | None


class PunchResult(BaseModel):
    action: Literal["check_in", "check_out"]
    distance_m: int
    site_name: str
    record: AttendanceRecordOut


class _ManualAttendanceFields(Strict):
    work_site_id: uuid.UUID | None = None
    check_in_at: datetime
    check_out_at: datetime | None = None
    reason: Annotated[str, Field(min_length=3, max_length=500)]

    @model_validator(mode="after")
    def _order(self) -> Self:
        if self.check_in_at.tzinfo is None or (
            self.check_out_at is not None and self.check_out_at.tzinfo is None
        ):
            raise ValueError("Times must carry a time zone.")
        if self.check_out_at is not None and self.check_out_at < self.check_in_at:
            raise ValueError("The check-out cannot be before the check-in.")
        return self


class ManualAttendance(_ManualAttendanceFields):
    """A supervisor records a day for someone (a site worker with no phone, a forgotten scan)."""

    employee_id: uuid.UUID


class ManualAttendanceBulk(_ManualAttendanceFields):
    """A supervisor records the same manual attendance details for several employees."""

    employee_ids: Annotated[list[uuid.UUID], Field(min_length=1, max_length=200)]


class AttendanceCorrection(Strict):
    check_in_at: datetime | None = None
    check_out_at: datetime | None = None
    reason: Annotated[str, Field(min_length=3, max_length=500)]

    @model_validator(mode="after")
    def _something(self) -> Self:
        if self.check_in_at is None and self.check_out_at is None:
            raise ValueError("Give a new check-in or check-out time.")
        for value in (self.check_in_at, self.check_out_at):
            if value is not None and value.tzinfo is None:
                raise ValueError("Times must carry a time zone.")
        return self


class DailyRow(BaseModel):
    employee_id: uuid.UUID
    employee_code: str
    full_name: str
    designation: str | None
    department_name: str | None
    status: AttendanceStatus
    record_id: uuid.UUID | None
    work_site_name: str | None
    check_in_at: datetime | None
    check_out_at: datetime | None
    hours: Decimal | None
    source: AttendanceSource | None
    corrected: bool


class DailySummary(BaseModel):
    total: int
    working: int
    present: int
    absent: int
    total_hours: Decimal


class DailyAttendance(BaseModel):
    date: date
    summary: DailySummary
    items: list[DailyRow]


class MyAttendance(BaseModel):
    employee_id: uuid.UUID | None
    employee_name: str | None
    open_record: AttendanceRecordOut | None
    recent: list[AttendanceRecordOut]
    total: int = 0
    limit: int = 20
    offset: int = 0


# --- biometrics -------------------------------------------------------------------------------


class DeviceCreate(Strict):
    work_site_id: uuid.UUID
    name: Annotated[str, Field(min_length=1, max_length=120)]
    vendor: Annotated[str, Field(max_length=80)] | None = None
    serial_number: Annotated[str, Field(min_length=3, max_length=80)]


class DeviceUpdate(Strict):
    name: Annotated[str, Field(min_length=1, max_length=120)] | None = None
    vendor: Annotated[str, Field(max_length=80)] | None = None
    work_site_id: uuid.UUID | None = None
    status: DeviceStatus | None = None


class DeviceOut(BaseModel):
    id: uuid.UUID
    work_site_id: uuid.UUID
    work_site_name: str
    name: str
    vendor: str | None
    serial_number: str
    status: DeviceStatus
    key_last4: str
    last_seen_at: datetime | None
    online: bool  # heard from in the last 24 hours
    enrolled: int


class DeviceWithKey(DeviceOut):
    """Returned once, when a device is added or its key is replaced; never shown again."""

    api_key: str


class EnrolmentCreate(Strict):
    device_id: uuid.UUID
    employee_id: uuid.UUID
    device_user_code: Annotated[str, Field(min_length=1, max_length=40)]


class EnrolmentOut(BaseModel):
    id: uuid.UUID
    device_id: uuid.UUID
    employee_id: uuid.UUID
    employee_code: str
    employee_name: str
    device_user_code: str
    enrolled_at: datetime


class DevicePunch(Strict):
    device_user_code: Annotated[str, Field(min_length=1, max_length=40)]
    punched_at: datetime

    @model_validator(mode="after")
    def _zone(self) -> Self:
        if self.punched_at.tzinfo is None:
            raise ValueError("punched_at must carry a time zone.")
        return self


class DevicePunches(Strict):
    punches: Annotated[list[DevicePunch], Field(min_length=1, max_length=200)]


PunchOutcome = Literal[
    "check_in", "check_out", "duplicate", "unknown_user", "inactive_employee", "rejected"
]


class DevicePunchResult(BaseModel):
    device_user_code: str
    outcome: PunchOutcome
    message: str | None = None


class DevicePunchesOut(BaseModel):
    results: list[DevicePunchResult]


# --- dashboard --------------------------------------------------------------------------------


class CountBy(BaseModel):
    label: str
    count: int


class DayCount(BaseModel):
    date: date
    present: int


class DayBreakdownCount(BaseModel):
    date: date
    present: int
    absent: int
    on_leave: int


class RecentHire(BaseModel):
    id: uuid.UUID
    employee_code: str
    full_name: str
    designation: str | None
    department_name: str | None
    joined_on: date


class HrmsDashboard(BaseModel):
    as_of: date
    headcount: int  # active and on notice
    active: int
    on_notice: int
    exited_this_month: int
    by_department: list[CountBy]
    by_kind: list[CountBy]
    by_type: list[CountBy]
    attendance: DailySummary
    attendance_trend: list[DayCount]  # the last seven days, oldest first
    attendance_trend_detail: list[DayBreakdownCount] = []
    open_positions: int
    open_vacancies: int
    in_pipeline: int
    pipeline: list[CountBy]  # by stage, in pipeline order
    devices_active: int
    devices_offline: int
    enrolled: int
    employees_without_login: int
    on_leave_today: int = 0
    site_workforce: int = 0
    attendance_exceptions: int = 0
    project_workforce: list[CountBy] = []
    recent_hires: list[RecentHire]
