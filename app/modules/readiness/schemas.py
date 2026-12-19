"""Request and response shapes of Readiness & Activation."""

import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, StringConstraints

from app.modules.readiness import choices as c


def _blank_is_none(value: Any) -> Any:
    return None if isinstance(value, str) and not value.strip() else value


Opt120 = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None,
    BeforeValidator(_blank_is_none),
]
Opt300 = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] | None,
    BeforeValidator(_blank_is_none),
]
OptLong = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)] | None,
    BeforeValidator(_blank_is_none),
]

PageStatus = Literal["not_started", "in_progress", "complete"]
GateStatus = Literal["complete", "under_review", "pending"]


class GateStateIn(BaseModel):
    """What a person may set for a gate. ``attested`` only applies to a manual gate."""

    model_config = ConfigDict(extra="forbid")

    mandatory: bool = True
    responsible: Opt120 = None
    due_date: date | None = None
    evidence: Opt300 = None
    notes: OptLong = None
    attested: bool = False


class GateOut(BaseModel):
    key: str
    code: str  # GATE-01
    title: str
    kind: c.GateKind
    responsible: str
    mandatory: bool
    status: GateStatus
    cleared: bool
    detail: str  # what is done, or what is still to do
    evidence: str | None
    due_date: date | None
    notes: str | None
    attested: bool
    can_attest: bool  # a manual gate someone may attest


class EventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: c.EventKind
    summary: str
    actor_name: str
    created_at: datetime


class ActivationOut(BaseModel):
    project_status: str
    # What stands between the project and activation, or None when it can go ahead.
    blocked_by: str | None
    request_code: str | None
    request_status: str | None  # of the newest activation request
    can_request: bool
    can_activate: bool
    activated: bool


class ReadinessOut(BaseModel):
    gates: list[GateOut]
    mandatory: int
    cleared: int  # mandatory gates that pass
    activation: ActivationOut


class ReadinessSummary(BaseModel):
    status: PageStatus
    gates: int
    mandatory: int
    cleared: int
    open_gates: list[str]  # the titles of the mandatory gates that do not pass yet
    activated: bool
