"""Request and response schemas for safety clearances, gate passes and zone safety checklists."""

import uuid
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

InductionStatus = Literal["pending", "passed", "expired"]
MedicalFitness = Literal["pending", "fit", "unfit", "expired"]
DocumentCompliance = Literal["missing", "expired", "pending", "compliant"]
GatePassStatus = Literal["active", "suspended", "expired", "revoked"]
ChecklistStatus = Literal["pass", "action_required"]
Readiness = Literal["cleared", "warning"]

PpeItem = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
Text150 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ---- clearance ----------------------------------------------------------------------------------


class ClearanceUpdate(_In):
    """The whole clearance for one worker on one project. Fields left out keep their value."""

    project_id: uuid.UUID
    induction_status: InductionStatus | None = None
    induction_date: date | None = None
    medical_fitness: MedicalFitness | None = None
    medical_valid_to: date | None = None
    ppe_issued: bool | None = None
    ppe_items: Annotated[list[PpeItem], Field(max_length=30)] | None = None

    @model_validator(mode="after")
    def _has_changes(self) -> "ClearanceUpdate":
        if self.model_fields_set <= {"project_id"}:
            raise ValueError("Provide at least one clearance field to update.")
        return self


class GatePassBrief(_Out):
    id: uuid.UUID
    pass_number: str
    valid_from: date
    valid_to: date
    status: GatePassStatus


class ClearanceRead(BaseModel):
    """The combined readiness of a worker on a project. ``warnings`` is empty when cleared."""

    worker_id: uuid.UUID
    worker_code: str
    worker_name: str
    contractor_id: uuid.UUID
    contractor_name: str | None
    project_id: uuid.UUID
    project_name: str | None
    document_compliance: DocumentCompliance
    induction_status: InductionStatus
    induction_date: date | None
    medical_fitness: MedicalFitness
    medical_valid_to: date | None
    ppe_issued: bool
    ppe_items: list[str]
    ppe_issued_at: datetime | None
    verified_by: uuid.UUID | None
    verified_at: datetime | None
    readiness: Readiness
    warnings: list[str]
    gate_pass: GatePassBrief | None


class ClearancePage(BaseModel):
    """A page of the readiness matrix. ``total`` counts the rows the filter matches;
    ``deployed`` and ``cleared`` count every worker in view, so "N of M cleared" stays true
    whether or not only the workers with warnings are listed."""

    items: list[ClearanceRead]
    total: int
    limit: int
    offset: int
    deployed: int
    cleared: int


# ---- gate passes --------------------------------------------------------------------------------


class GatePassCreate(_In):
    worker_id: uuid.UUID
    project_id: uuid.UUID
    work_site_id: uuid.UUID | None = None
    valid_from: date | None = None
    valid_to: date

    @model_validator(mode="after")
    def _dates(self) -> "GatePassCreate":
        if self.valid_from is not None and self.valid_to < self.valid_from:
            raise ValueError("valid_to cannot be before valid_from")
        return self


class GatePassRevoke(_In):
    reason: Reason


class GatePassRead(_Out):
    id: uuid.UUID
    pass_number: str
    qr_token: str
    worker_id: uuid.UUID
    worker_code: str
    worker_name: str
    contractor_id: uuid.UUID
    contractor_name: str | None
    trade_name: str | None
    project_id: uuid.UUID
    project_name: str | None
    work_site_id: uuid.UUID | None
    work_site_name: str | None
    valid_from: date
    valid_to: date
    status: GatePassStatus
    issued_by: uuid.UUID | None
    created_at: datetime
    revoked_at: datetime | None
    revoke_reason: str | None
    readiness: Readiness
    warnings: list[str]


# ---- zone safety checklists ---------------------------------------------------------------------


class ChecklistItem(_In):
    item: Text150
    status: Literal["pass", "fail"]
    owner: Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None = None
    corrective_action: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None
    ) = None

    @model_validator(mode="after")
    def _failure_has_an_owner(self) -> "ChecklistItem":
        if self.status == "fail" and not (self.owner and self.corrective_action):
            raise ValueError("A failed item needs an owner and a corrective action.")
        return self


class ChecklistCreate(_In):
    project_id: uuid.UUID
    work_site_id: uuid.UUID
    location_id: uuid.UUID | None = None
    check_date: date
    checklist_title: Text150
    items: Annotated[list[ChecklistItem], Field(min_length=1, max_length=100)]


class ChecklistRead(_Out):
    id: uuid.UUID
    project_id: uuid.UUID
    project_name: str | None
    work_site_id: uuid.UUID
    work_site_name: str | None
    location_id: uuid.UUID | None
    location_label: str | None
    check_date: date
    checklist_title: str
    items: list[ChecklistItem]
    overall_status: ChecklistStatus
    failed_items: int
    submitted_by: uuid.UUID | None
    submitted_by_name: str | None
    created_at: datetime
