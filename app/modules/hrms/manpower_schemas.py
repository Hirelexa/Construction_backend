"""Request and response schemas for manpower plans, requisitions and worker transfers."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

SkillLevel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30)]
Words = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Money = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]
Headcount = Annotated[int, Field(gt=0, le=10000)]

PlanStatus = Literal["active", "closed"]
Priority = Literal["low", "medium", "high", "urgent"]
FulfillmentMode = Literal["employee", "contractor", "undecided"]
RequisitionStatus = Literal["pending", "approved", "rejected", "fulfilled", "cancelled"]
TransferStatus = Literal["requested", "approved", "rejected", "cancelled"]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ---- manpower plans -----------------------------------------------------------------------------


class PlanCreate(_In):
    project_id: uuid.UUID
    work_site_id: uuid.UUID | None = None
    activity_id: uuid.UUID | None = None
    trade_id: uuid.UUID
    skill_level: SkillLevel | None = None
    required_count: Headcount
    start_date: date
    end_date: date | None = None
    shift_id: uuid.UUID | None = None
    estimated_daily_cost: Money | None = None

    @model_validator(mode="after")
    def _dates(self) -> "PlanCreate":
        if self.end_date is not None and self.end_date < self.start_date:
            raise ValueError("The end date cannot be before the start date.")
        return self


class PlanUpdate(_In):
    """Only the fields sent change. The project and trade of a plan line stay fixed."""

    work_site_id: uuid.UUID | None = None
    activity_id: uuid.UUID | None = None
    skill_level: SkillLevel | None = None
    required_count: Headcount | None = None
    start_date: date | None = None
    end_date: date | None = None
    shift_id: uuid.UUID | None = None
    estimated_daily_cost: Money | None = None
    status: PlanStatus | None = None


class PlanRead(_Out):
    id: uuid.UUID
    project_id: uuid.UUID
    project_name: str = ""
    work_site_id: uuid.UUID | None
    work_site_name: str | None = None
    activity_id: uuid.UUID | None
    activity_name: str | None = None
    trade_id: uuid.UUID
    trade_name: str = ""
    skill_level: str | None
    required_count: int
    start_date: date
    end_date: date | None
    shift_id: uuid.UUID | None
    shift_name: str | None = None
    estimated_daily_cost: Decimal | None
    status: str
    created_at: datetime


class CoverageLine(PlanRead):
    """One plan line against the workers deployed on it and present on the day."""

    deployed: int
    present: int
    shortage: int


class TradeCoverage(BaseModel):
    """One trade across every active plan line in view. A worker who matches two overlapping
    lines (say a project-wide line and a site line) is counted once."""

    trade_id: uuid.UUID
    trade_name: str
    planned: int
    deployed: int
    present: int
    shortage: int


class CoverageRead(BaseModel):
    """``required``, ``deployed``, ``present`` and ``shortage`` are the totals of ``trades``, so
    they count each worker once. ``items`` are the plan lines of this page."""

    on: date
    required: int
    deployed: int
    present: int
    shortage: int
    trades: list[TradeCoverage]
    items: list[CoverageLine]
    total: int
    limit: int
    offset: int


# ---- manpower requisitions ----------------------------------------------------------------------


class RequisitionCreate(_In):
    project_id: uuid.UUID
    work_site_id: uuid.UUID
    activity_id: uuid.UUID | None = None
    trade_id: uuid.UUID
    skill_level: SkillLevel | None = None
    required_count: Headcount
    needed_from: date
    duration_days: Annotated[int, Field(gt=0, le=3650)]
    priority: Priority = "medium"
    fulfillment_mode: FulfillmentMode = "undecided"
    justification: Words


class RequisitionDecision(_In):
    """``approve``, ``reject`` and ``fulfil`` are HR's; ``cancel`` is the requester's or HR's."""

    decision: Literal["approve", "reject", "fulfil", "cancel"]
    note: Note | None = None

    @model_validator(mode="after")
    def _rejection_needs_a_note(self) -> "RequisitionDecision":
        if self.decision == "reject" and self.note is None:
            raise ValueError("Say why the request is being rejected.")
        return self


class RequisitionRead(_Out):
    id: uuid.UUID
    project_id: uuid.UUID
    project_name: str = ""
    work_site_id: uuid.UUID
    work_site_name: str = ""
    activity_id: uuid.UUID | None
    activity_name: str | None = None
    trade_id: uuid.UUID
    trade_name: str = ""
    skill_level: str | None
    required_count: int
    needed_from: date
    duration_days: int
    priority: str
    fulfillment_mode: str
    justification: str
    status: str
    requested_by_account: uuid.UUID
    decided_by_account: uuid.UUID | None
    decided_at: datetime | None
    decision_note: str | None
    fulfilled_by_account: uuid.UUID | None
    fulfilled_at: datetime | None
    created_at: datetime
    # Whether the person reading may cancel it (HR, or the one who asked) while it is open.
    can_cancel: bool = False


# ---- worker transfers ---------------------------------------------------------------------------


class TransferCreate(_In):
    from_allocation_id: uuid.UUID
    to_work_order_id: uuid.UUID
    to_site_id: uuid.UUID
    effective_date: date
    reason: Words


class TransferDecision(_In):
    """``approve`` and ``reject`` are HR's; ``cancel`` is the requester's or HR's."""

    decision: Literal["approve", "reject", "cancel"]
    note: Note | None = None

    @model_validator(mode="after")
    def _rejection_needs_a_note(self) -> "TransferDecision":
        if self.decision == "reject" and self.note is None:
            raise ValueError("Say why the transfer is being rejected.")
        return self


class TransferRead(_Out):
    id: uuid.UUID
    worker_id: uuid.UUID
    worker_code: str = ""
    worker_name: str = ""
    from_allocation_id: uuid.UUID
    to_allocation_id: uuid.UUID | None
    from_project_id: uuid.UUID
    from_project_name: str = ""
    to_project_id: uuid.UUID
    to_project_name: str = ""
    from_site_id: uuid.UUID
    from_site_name: str = ""
    to_site_id: uuid.UUID
    to_site_name: str = ""
    from_work_order_no: str = ""
    to_work_order_id: uuid.UUID
    to_work_order_no: str = ""
    effective_date: date
    reason: str
    status: str
    requested_by_account: uuid.UUID
    decided_by_account: uuid.UUID | None
    decided_at: datetime | None
    decision_note: str | None
    created_at: datetime
    # Whether the person reading may cancel it (HR, or the one who asked) while it is open.
    can_cancel: bool = False


class SiteOption(BaseModel):
    id: uuid.UUID
    name: str


class DeployedWorker(BaseModel):
    """A worker deployed today or later, the row a transfer starts from."""

    allocation_id: uuid.UUID
    worker_id: uuid.UUID
    worker_code: str
    worker_name: str
    contractor_id: uuid.UUID
    trade_name: str
    project_id: uuid.UUID
    project_name: str
    work_site_id: uuid.UUID | None
    work_site_name: str | None
    work_order_id: uuid.UUID
    work_order_no: str
    start_date: date
    end_date: date | None
    transfer_open: bool


class TransferTarget(BaseModel):
    """An active work order of the worker's contractor the worker could move to."""

    work_order_id: uuid.UUID
    work_order_no: str
    project_id: uuid.UUID
    project_name: str
    start_date: date
    end_date: date | None
    sites: list[SiteOption]


class ActivityOption(BaseModel):
    id: uuid.UUID
    code: str
    name: str


class PlanOptions(BaseModel):
    """What a plan line or request of one project can point at."""

    sites: list[SiteOption]
    activities: list[ActivityOption]
    shifts: list[SiteOption]
