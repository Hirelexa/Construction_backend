"""Pydantic schemas for HRMS contract labour and safety compliance."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)


def _blank_is_none(value: Any) -> Any:
    return None if isinstance(value, str) and not value.strip() else value


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Trade = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
OptContact = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None,
    BeforeValidator(_blank_is_none),
]
OptPhone = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=30)] | None,
    BeforeValidator(_blank_is_none),
]
OptReg = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=60)] | None,
    BeforeValidator(_blank_is_none),
]
OptNote = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] | None,
    BeforeValidator(_blank_is_none),
]
OptRemarks = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None,
    BeforeValidator(_blank_is_none),
]
Money = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]
OvertimeHours = Annotated[Decimal, Field(ge=0, le=50000, max_digits=7, decimal_places=2)]

ContractorStatus = Literal["active", "inactive", "blocked"]
DeploymentStatus = Literal["active", "completed"]
PermitType = Literal["hot_work", "height", "excavation", "electrical", "confined_space", "general"]
PermitStatus = Literal["draft", "active", "closed", "revoked"]
IncidentType = Literal["inspection", "incident", "near_miss"]
IncidentSeverity = Literal["low", "medium", "high", "critical"]
IncidentStatus = Literal["open", "investigating", "resolved"]


class ContractorCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name
    trade: Trade
    contact_person: OptContact = None
    phone: OptPhone = None
    registration_no: OptReg = None
    status: ContractorStatus = "active"


class ContractorUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name | None = None
    trade: Trade | None = None
    contact_person: OptContact = None
    phone: OptPhone = None
    registration_no: OptReg = None
    status: ContractorStatus | None = None

    @model_validator(mode="after")
    def _has_changes(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        for field in ("name", "trade", "status"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class ContractorRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    trade: str
    contact_person: str | None
    phone: str | None
    registration_no: str | None
    status: str
    created_at: datetime


class DeploymentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: uuid.UUID
    contractor_id: uuid.UUID
    trade: Trade
    daily_wage_rate: Money
    overtime_hourly_rate: Money = Decimal("0.00")
    start_date: date
    end_date: date | None = None

    @model_validator(mode="after")
    def _check_dates(self) -> Self:
        if self.end_date is not None and self.end_date < self.start_date:
            raise ValueError("end_date must be on or after start_date")
        return self


class DeploymentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trade: Trade | None = None
    daily_wage_rate: Money | None = None
    overtime_hourly_rate: Money | None = None
    end_date: date | None = None
    status: DeploymentStatus | None = None

    @model_validator(mode="after")
    def _has_changes(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        for field in ("trade", "daily_wage_rate", "overtime_hourly_rate", "status"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class DeploymentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    contractor_id: uuid.UUID
    trade: str
    daily_wage_rate: Decimal
    overtime_hourly_rate: Decimal
    start_date: date
    end_date: date | None
    status: str
    created_at: datetime


class MusterRollCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deployment_id: uuid.UUID
    work_date: date
    headcount: int = Field(ge=1, le=5000)
    overtime_hours: OvertimeHours = Decimal("0.00")
    notes: OptNote = None


class MusterRollRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    deployment_id: uuid.UUID
    work_date: date
    headcount: int
    overtime_hours: Decimal
    total_wage: Decimal
    notes: str | None
    created_at: datetime


class PermitCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: uuid.UUID
    title: Title
    permit_type: PermitType
    location: Name
    valid_from: datetime
    valid_to: datetime
    status: Literal["draft", "active"] = "active"
    issuer_name: OptContact = None
    remarks: OptRemarks = None

    @model_validator(mode="after")
    def _check_window(self) -> Self:
        if self.valid_to < self.valid_from:
            raise ValueError("valid_to must be on or after valid_from")
        return self


class PermitUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: PermitStatus | None = None
    remarks: OptRemarks = None

    @model_validator(mode="after")
    def _has_changes(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        if "status" in self.model_fields_set and self.status is None:
            raise ValueError("status cannot be null")
        return self


class PermitRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    title: str
    permit_type: str
    location: str
    valid_from: datetime
    valid_to: datetime
    status: str
    issuer_name: str | None
    remarks: str | None
    created_at: datetime


class ToolboxTalkCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: uuid.UUID
    talk_date: date
    topic: Title
    conductor_name: Name
    attendee_count: int = Field(ge=1, le=5000)
    summary: OptRemarks = None


class ToolboxTalkRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    talk_date: date
    topic: str
    conductor_name: str
    attendee_count: int
    summary: str | None
    created_at: datetime


class SafetyIncidentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: uuid.UUID
    record_type: IncidentType
    title: Title
    severity: IncidentSeverity
    location: Name
    reported_date: date
    corrective_action: OptRemarks = None


class SafetyIncidentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: IncidentStatus | None = None
    corrective_action: OptRemarks = None

    @model_validator(mode="after")
    def _has_changes(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        if "status" in self.model_fields_set and self.status is None:
            raise ValueError("status cannot be null")
        return self


class SafetyIncidentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    record_type: str
    title: str
    severity: str
    location: str
    reported_date: date
    status: str
    corrective_action: str | None
    resolved_at: datetime | None
    created_at: datetime


class HrmsSummary(BaseModel):
    contractors: int
    active_deployments: int
    muster_headcount_today: int
    active_permits: int
    toolbox_talks: int
    open_incidents: int
    scheduled_rosters: int = 0
    pending_leave_requests: int = 0
    pending_timesheets: int = 0
    pay_runs: int = 0
    open_appraisals: int = 0
