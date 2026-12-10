"""Pydantic schemas for daily physical progress, labour productivity, and shift handovers."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Qty = Annotated[Decimal, Field(ge=0, le=1_000_000, max_digits=12, decimal_places=3)]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class ProgressCreate(_In):
    project_id: uuid.UUID
    work_site_id: uuid.UUID
    location_id: uuid.UUID | None = None
    activity_id: uuid.UUID
    work_date: date
    planned_qty: Qty
    completed_qty: Qty
    delay_reason: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] | None
    ) = None
    notes: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None


class ProgressRead(_Out):
    id: uuid.UUID
    project_id: uuid.UUID
    project_name: str
    work_site_id: uuid.UUID
    work_site_name: str
    location_id: uuid.UUID | None
    location_label: str | None
    activity_id: uuid.UUID
    activity_code: str
    activity_name: str
    work_date: date
    planned_qty: Decimal
    completed_qty: Decimal
    uom: str
    labour_hours_snapshot: Decimal
    delay_reason: str | None
    notes: str | None
    photo_keys: list[str]
    recorded_by: uuid.UUID
    created_at: datetime


class ProductivityRow(_Out):
    project_id: uuid.UUID
    project_name: str
    activity_id: uuid.UUID
    activity_code: str
    activity_name: str
    uom: str
    planned_qty: Decimal
    completed_qty: Decimal
    worker_days: int
    regular_hours: Decimal
    overtime_hours: Decimal
    total_hours: Decimal
    total_wage: Decimal | None
    hours_per_unit: Decimal | None
    cost_per_unit: Decimal | None


class HandoverCreate(_In):
    project_id: uuid.UUID
    work_site_id: uuid.UUID
    shift_id: uuid.UUID
    handover_date: date
    active_activities_summary: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ]
    manpower_summary: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None
    ) = None
    open_issues: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None
    ) = None


class HandoverAck(_In):
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] | None = None


class HandoverRead(_Out):
    id: uuid.UUID
    project_id: uuid.UUID
    project_name: str
    work_site_id: uuid.UUID
    work_site_name: str
    shift_id: uuid.UUID
    shift_name: str
    handover_date: date
    outgoing_account_id: uuid.UUID
    outgoing_name: str
    incoming_account_id: uuid.UUID | None
    incoming_name: str | None
    active_activities_summary: str
    manpower_summary: str | None
    open_issues: str | None
    status: str
    acknowledged_at: datetime | None
    acknowledgement_note: str | None
    created_at: datetime
