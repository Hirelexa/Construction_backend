"""Request and response shapes of the approval workflows.

The two registers (workflows and levels) have one input shape each, used to add and to replace a
record, and one output shape, like the Project foundation registers. Inputs forbid unknown fields;
an empty optional text box means "no value".
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, ClassVar, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    computed_field,
)

from app.modules.workflows import choices as c


def _blank_is_none(value: Any) -> Any:
    return None if isinstance(value, str) and not value.strip() else value


Req80 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Req120 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Req160 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Opt60 = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=60)] | None,
    BeforeValidator(_blank_is_none),
]
Opt160 = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=160)] | None,
    BeforeValidator(_blank_is_none),
]
Opt200 = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None,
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


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- Workflows and their levels ----------------------------------------------------


class WorkflowIn(Input):
    name: Req120
    subject_type: c.SubjectType
    source_module: Opt60 = None
    trigger_event: Opt160 = None
    sla_hours: Annotated[int, Field(ge=1, le=720)] = 48
    return_for_correction: bool = True
    required_attachments: Opt300 = None
    conditions: OptLong = None
    escalation_role_id: uuid.UUID | None = None
    status: c.WorkflowStatus = c.WorkflowStatus.DRAFT


class WorkflowOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    PREFIX: ClassVar[str] = "WF"
    id: uuid.UUID
    number: int
    name: str
    subject_type: c.SubjectType
    source_module: str | None
    trigger_event: str | None
    sla_hours: int
    return_for_correction: bool
    required_attachments: str | None
    conditions: str | None
    escalation_role_id: uuid.UUID | None
    status: c.WorkflowStatus
    created_at: datetime
    updated_at: datetime
    # Filled in by the service.
    escalation_role_name: str | None = None
    levels: int = 0
    route: str = ""  # "Legal counsel → Project director"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def code(self) -> str:
        return f"{self.PREFIX}-{self.number:03d}"


class LevelIn(Input):
    workflow_id: uuid.UUID
    level_order: Annotated[int, Field(ge=1, le=20)]
    name: Req80
    approver_role_id: uuid.UUID
    alternate_role_id: uuid.UUID | None = None
    alternate_employee_id: uuid.UUID | None = None
    condition: Opt200 = None
    escalation_hours: Annotated[int, Field(ge=1, le=720)] | None = None
    comment_required: bool = False


class LevelOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workflow_id: uuid.UUID
    level_order: int
    name: str
    approver_role_id: uuid.UUID
    alternate_role_id: uuid.UUID | None
    alternate_employee_id: uuid.UUID | None
    condition: str | None
    escalation_hours: int | None
    comment_required: bool
    created_at: datetime
    updated_at: datetime
    # Filled in by the service.
    workflow_name: str | None = None
    workflow_code: str | None = None
    approver_name: str | None = None
    alternate_name: str | None = None
    status: c.WorkflowStatus | None = None  # the status of its workflow

    @computed_field  # type: ignore[prop-decorator]
    @property
    def label(self) -> str:
        return f"L{self.level_order} • {self.name}"


# --- Whether billing batches and refunds can be sent for approval ----------------------


class ReadinessItem(BaseModel):
    subject_type: c.SubjectType
    workflow_id: uuid.UUID | None
    workflow_status: c.WorkflowStatus | None
    approver_roles: list[str]  # who may decide level 1: the roles, then a named alternate
    approver_count: int  # the logins who may decide level 1 now
    ready: bool
    message: str | None  # what to do about it, in plain words
    created: bool = False  # this call has just added the workflow


class ReadinessOut(BaseModel):
    items: list[ReadinessItem]


# --- Requests ----------------------------------------------------


class RequestIn(Input):
    workflow_id: uuid.UUID
    reference: Req160
    note: OptLong = None


class DecisionIn(Input):
    comment: OptLong = None


class RequestOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    PREFIX: ClassVar[str] = "AR"
    id: uuid.UUID
    number: int
    workflow_id: uuid.UUID
    subject_type: c.SubjectType
    reference: str
    note: str | None
    status: c.RequestStatus
    current_level: int | None
    submitted_by_name: str
    submitted_at: datetime
    decided_at: datetime | None
    due_at: datetime | None
    escalated_at: datetime | None
    # Filled in by the service.
    workflow_name: str | None = None
    level_name: str | None = None
    approvers: list[str] = []  # the roles who may decide the current level
    overdue: bool = False
    can_decide: bool = False  # the caller may approve, return or reject it now
    can_resubmit: bool = False  # the caller sent it and it came back for correction
    can_cancel: bool = False  # the caller sent it and it is still open

    @computed_field  # type: ignore[prop-decorator]
    @property
    def code(self) -> str:
        return f"{self.PREFIX}-{self.number:03d}"


class ActionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: c.ActionKind
    level_order: int | None
    actor_name: str
    comment: str | None
    created_at: datetime


# --- The summary of the page ----------------------------------------------------

PageStatus = Literal["not_started", "in_progress", "complete"]


class WorkflowSummary(BaseModel):
    status: PageStatus
    workflows: int
    active_workflows: int
    draft_workflows: int
    # The shortest wait before a request is escalated, across the workflows; None with none.
    escalation_sla_hours: int | None
    required_workflows: int  # one for each kind of request
    # The kinds of request that still have no active workflow with a level.
    missing: list[str]
    pending_requests: int
    overdue_requests: int
