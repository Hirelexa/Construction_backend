"""Schemas for the contractor workspace: what a labour contractor sees of their own business, and
the replacement requests they raise and HR decides."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

from app.modules.hrms.billing_schemas import WageRegisterRead
from app.modules.hrms.site_schemas import MusterRead

ReplacementReason = Literal["absconded", "unfit", "performance", "resigned", "medical", "other"]
ReplacementStatus = Literal["requested", "approved", "rejected", "cancelled"]
Words = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class WorkspaceSummary(_Out):
    contractors: int
    active_workers: int
    pending_workers: int
    deployed_workers: int
    active_work_orders: int
    documents_to_renew: int
    musters_in_review: int
    billable_musters: int
    billable_amount: Decimal
    open_invoices: int
    outstanding_amount: Decimal
    open_replacements: int
    open_disputes: int


class WorkOrderView(_Out):
    id: uuid.UUID
    work_order_no: str
    contractor_id: uuid.UUID
    project_id: uuid.UUID
    project_name: str
    package: str | None
    scope: str | None
    authorised_manpower: int
    allocated: int
    start_date: date
    end_date: date | None
    status: str


class DeploymentView(_Out):
    allocation_id: uuid.UUID
    worker_id: uuid.UUID
    worker_code: str
    worker_name: str
    trade_name: str | None
    contractor_id: uuid.UUID
    work_order_id: uuid.UUID
    work_order_no: str
    project_id: uuid.UUID
    project_name: str
    work_site_id: uuid.UUID | None
    work_site_name: str | None
    start_date: date
    end_date: date | None
    status: str
    replacement_open: bool


class SafetyTalkView(_Out):
    id: uuid.UUID
    project_id: uuid.UUID
    project_name: str
    talk_date: date
    topic: str
    conductor_name: str
    attendee_count: int
    summary: str | None


class ContactPerson(_Out):
    name: str
    email: str | None
    role: str


class ProjectContacts(_Out):
    project_id: uuid.UUID
    project_name: str
    site_managers: list[ContactPerson]


class ContactsRead(_Out):
    projects: list[ProjectContacts]
    hr: list[ContactPerson]


class ContractorMuster(MusterRead):
    work_order_no: str | None = None
    project_name: str | None = None
    invoice_id: uuid.UUID | None = None


class ContractorWageRegister(WageRegisterRead):
    project_name: str | None = None


class BillableMuster(_Out):
    id: uuid.UUID
    work_order_id: uuid.UUID
    work_order_no: str
    project_name: str
    work_date: date
    worker_count: int
    total_wage: Decimal


class ReplacementCreate(_In):
    allocation_id: uuid.UUID
    reason_code: ReplacementReason
    reason: Words
    substitute_worker_id: uuid.UUID | None = None
    needed_from: date | None = None


class ReplacementDecision(_In):
    approve: bool
    note: Note | None = None

    @model_validator(mode="after")
    def _rejection_needs_a_note(self) -> "ReplacementDecision":
        if not self.approve and self.note is None:
            raise ValueError("Say why the request is being rejected.")
        return self


class ReplacementRead(_Out):
    id: uuid.UUID
    contractor_id: uuid.UUID
    contractor_name: str
    project_id: uuid.UUID
    project_name: str
    work_order_id: uuid.UUID
    work_order_no: str
    allocation_id: uuid.UUID
    worker_id: uuid.UUID
    worker_code: str
    worker_name: str
    substitute_worker_id: uuid.UUID | None
    substitute_worker_code: str | None
    substitute_worker_name: str | None
    reason_code: str
    reason: str
    needed_from: date
    status: str
    created_at: datetime
    decided_at: datetime | None
    decision_note: str | None
