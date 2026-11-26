"""Request and response shapes for automations. Inputs forbid unknown fields; outputs are explicit.

A trigger is ``trigger_type`` plus its settings (``trigger_config``), checked by the schema of that
trigger. Conditions are segment rules, checked by the leads module (``leads.interface``). Actions
are a list of 1 to 5, each checked by the schema of its ``type``.
"""

import json
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

TriggerType = Literal[
    "lead_created",
    "no_response",
    "call_attempts",
    "status_changed",
    "score_reached",
    "joined_segment",
    "site_visit_scheduled",
    "site_visit_upcoming",
    "site_visit_completed",
    "site_visit_missed",
    "booking_confirmed",
    "ai_call_completed",
]
# Triggers on where a lead stands (rather than on something that happened): when one is switched
# on, the leads that already match are recorded as ``baseline`` unless ``include_existing``.
STATE_TRIGGERS = frozenset({"no_response", "call_attempts", "score_reached", "joined_segment"})
LeadStatus = Literal[
    "Not Contacted",
    "Active",
    "Interested",
    "Requested Callback",
    "Junk/Invalid",
    "Lost",
    "Converted to Opportunity",
]
SettableStatus = Literal[
    "Not Contacted", "Active", "Interested", "Requested Callback", "Junk/Invalid", "Lost"
]
RunStatus = Literal["done", "partial", "failed", "skipped", "baseline"]
Result = Literal["ok", "skipped", "failed"]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
MAX_CONDITIONS_SIZE = 8000  # bytes of JSON; the table allows 8192


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# --- trigger settings ----------------------------------------------------------------------------


class NoSettings(Strict):
    pass


class NoResponse(Strict):
    hours: int = Field(ge=1, le=720)


class CallAttempts(Strict):
    count: int = Field(ge=1, le=20)


class StatusChanged(Strict):
    statuses: list[LeadStatus] = Field(min_length=1, max_length=7)

    @model_validator(mode="after")
    def _once(self) -> Self:
        self.statuses = list(dict.fromkeys(self.statuses))
        return self


class ScoreReached(Strict):
    min_score: int = Field(ge=1, le=100)


class JoinedSegment(Strict):
    segment_id: uuid.UUID


class VisitUpcoming(Strict):
    hours_before: int = Field(ge=1, le=168)


CallOutcome = Literal["connected", "no_answer", "busy", "failed"]
CallDisposition = Literal[
    "hot_lead",
    "warm_lead",
    "cold_lead",
    "not_interested",
    "callback_requested",
    "wrong_person",
    "dnc",
]


class CallCompleted(Strict):
    """An AI call's result came back. Empty lists: any outcome or disposition."""

    outcomes: list[CallOutcome] = Field(default=[], max_length=4)
    dispositions: list[CallDisposition] = Field(default=[], max_length=7)


TRIGGER_SETTINGS: dict[str, type[Strict]] = {
    "lead_created": NoSettings,
    "no_response": NoResponse,
    "call_attempts": CallAttempts,
    "status_changed": StatusChanged,
    "score_reached": ScoreReached,
    "joined_segment": JoinedSegment,
    "site_visit_scheduled": NoSettings,
    "site_visit_upcoming": VisitUpcoming,
    "site_visit_completed": NoSettings,
    "site_visit_missed": NoSettings,
    "booking_confirmed": NoSettings,
    "ai_call_completed": CallCompleted,
}


def first_error(exc: ValidationError) -> str:
    """The first problem of a validation error, in one line ("hours: Input should be ...")."""
    error = exc.errors()[0]
    where = ".".join(str(part) for part in error["loc"])
    message = str(error["msg"]).removeprefix("Value error, ")
    return f"{where}: {message}" if where else message


def trigger_settings(trigger_type: str, config: dict[str, Any]) -> Any:
    """The trigger's settings, checked by its schema (``ValueError`` with the first problem)."""
    try:
        return TRIGGER_SETTINGS[trigger_type].model_validate(config)
    except ValidationError as exc:
        raise ValueError(f"Trigger setting {first_error(exc)}") from None


# --- actions -------------------------------------------------------------------------------------


class SendMessage(Strict):
    type: Literal["send_message"]
    channel: Literal["whatsapp", "sms", "email"]
    template_id: uuid.UUID


class AiCall(Strict):
    type: Literal["ai_call"]


class AssignOwner(Strict):
    """One person (``user_id``) or a round robin over 2 to 20 people."""

    type: Literal["assign_owner"]
    user_id: uuid.UUID | None = None
    round_robin: list[uuid.UUID] | None = Field(default=None, min_length=2, max_length=20)

    @model_validator(mode="after")
    def _one(self) -> Self:
        if (self.user_id is None) == (self.round_robin is None):
            raise ValueError("Choose one person, or the people to take turns.")
        if self.round_robin is not None:
            self.round_robin = list(dict.fromkeys(self.round_robin))
            if len(self.round_robin) < 2:
                raise ValueError("A round robin needs at least 2 different people.")
        return self


class AddToList(Strict):
    type: Literal["add_to_list"]
    list_id: uuid.UUID


class SetStatus(Strict):
    type: Literal["set_status"]
    status: SettableStatus
    lost_reason: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None

    @model_validator(mode="after")
    def _reason(self) -> Self:
        if (self.status == "Lost") != (self.lost_reason is not None):
            raise ValueError("A lost reason is needed for Lost, and only for it.")
        return self


class SetRating(Strict):
    type: Literal["set_rating"]
    rating: Literal["Cold", "Warm", "Hot", "Hold"]


class AddLabel(Strict):
    type: Literal["add_label"]
    label: Annotated[str, StringConstraints(min_length=1, max_length=40)]


class CreateFollowUp(Strict):
    type: Literal["create_follow_up"]
    title: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    due_in_hours: int = Field(ge=0, le=720)


class RemoveFromList(Strict):
    type: Literal["remove_from_list"]
    list_id: uuid.UUID


class SetQualification(Strict):
    type: Literal["set_qualification"]
    qualification: Literal["Qualification Pending", "Qualified", "Unqualified"]


class RemoveLabel(Strict):
    type: Literal["remove_label"]
    label: Annotated[str, StringConstraints(min_length=1, max_length=40)]


class ApplyCallAnswers(Strict):
    """Fill budget, BHK and timeline from the lead's latest AI call that has answers. Off by
    default, ``overwrite`` keeps what the sales team already entered."""

    type: Literal["apply_call_answers"]
    overwrite: bool = False


class StopMessages(Strict):
    """Stop the lead's queued messages (not yet sent), e.g. after a booking."""

    type: Literal["stop_messages"]


Action = Annotated[
    SendMessage
    | AiCall
    | AssignOwner
    | AddToList
    | SetStatus
    | SetRating
    | AddLabel
    | CreateFollowUp
    | StopMessages
    | RemoveFromList
    | SetQualification
    | RemoveLabel
    | ApplyCallAnswers,
    Field(discriminator="type"),
]
Actions = Annotated[list[Action], Field(min_length=1, max_length=5)]


def _action_key(action: Any) -> tuple[Any, ...]:
    """Two actions with the same key would do the same thing twice (or contradict each other)."""
    if isinstance(action, SendMessage):
        return (action.type, action.channel)
    if isinstance(action, AddToList | RemoveFromList):
        return ("list", action.list_id)
    if isinstance(action, AddLabel | RemoveLabel):
        return ("label", action.label.casefold())
    if isinstance(action, CreateFollowUp):
        return (action.type, action.title.casefold())
    return (action.type,)


def check_actions(actions: list[Any]) -> None:
    keys = [_action_key(a) for a in actions]
    if len(keys) != len(set(keys)):
        raise ValueError(
            "Each action can be chosen once (one message per channel, each list and label once)."
        )


def dump_actions(actions: list[Any]) -> list[dict[str, Any]]:
    return [a.model_dump(mode="json", exclude_none=True) for a in actions]


def _conditions(value: dict[str, Any] | None) -> dict[str, Any] | None:
    if not value:
        return None
    if len(json.dumps(value)) > MAX_CONDITIONS_SIZE:
        raise ValueError("These conditions are too long. Use fewer values or groups.")
    return value


# --- requests ------------------------------------------------------------------------------------


class AutomationRule(Strict):
    """When (trigger), only if (conditions) and then (actions): what an automation does. Also the
    body of a preview of an automation not saved yet."""

    trigger_type: TriggerType
    trigger_config: dict[str, Any] = {}
    conditions: dict[str, Any] | None = None
    actions: Actions
    include_existing: bool = False

    @model_validator(mode="after")
    def _check(self) -> Self:
        self.trigger_config = trigger_settings(self.trigger_type, self.trigger_config).model_dump(
            mode="json"
        )
        self.conditions = _conditions(self.conditions)
        check_actions(self.actions)
        if self.trigger_type not in STATE_TRIGGERS:
            self.include_existing = False  # only state triggers have leads that "already match"
        return self


class AutomationCreate(AutomationRule):
    name: Name
    description: Description = ""


class AutomationUpdate(Strict):
    """Only what is sent changes. ``conditions: null`` removes them. A new ``trigger_type`` needs
    its ``trigger_config``."""

    version: int = Field(ge=1)
    name: Name | None = None
    description: Description | None = None
    trigger_type: TriggerType | None = None
    trigger_config: dict[str, Any] | None = None
    conditions: dict[str, Any] | None = None
    actions: Actions | None = None
    include_existing: bool | None = None

    @model_validator(mode="after")
    def _shape(self) -> Self:
        sent = self.model_fields_set
        if "trigger_type" in sent and "trigger_config" not in sent:
            raise ValueError("Send the trigger's settings (trigger_config) with a new trigger.")
        for name in ("name", "trigger_type", "trigger_config", "actions", "include_existing"):
            if name in sent and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be empty.")
        return self


class VersionBody(Strict):
    version: int = Field(ge=1)


# --- responses -----------------------------------------------------------------------------------


class AutomationOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str
    active: bool
    activated_at: datetime | None
    trigger_type: TriggerType
    trigger_config: dict[str, Any]
    conditions: dict[str, Any] | None
    actions: list[dict[str, Any]]
    include_existing: bool
    last_run_at: datetime | None
    runs_last_7_days: int
    created_by_name: str | None
    created_at: datetime
    updated_at: datetime
    version: int


class PreviewLead(BaseModel):
    lead_id: uuid.UUID
    lead_number: str
    lead_name: str | None  # None when the viewer may not open this lead


class SkipCount(BaseModel):
    reason: str
    count: int


class PreviewAction(BaseModel):
    type: str
    will_do: int
    skipped: list[SkipCount]


class PreviewOut(BaseModel):
    """Who the next run would act on if it ran now, and what would happen. Nothing is written."""

    count: int
    more: bool
    already_matching: int
    last_7_days: int | None
    leads: list[PreviewLead]
    actions: list[PreviewAction]


class Outcome(BaseModel):
    action: str
    result: Result
    reason: str | None = None


class RunOut(BaseModel):
    id: uuid.UUID
    lead_id: uuid.UUID
    lead_number: str
    lead_name: str | None  # None when the viewer may not open this lead
    trigger_type: TriggerType | None  # from the trigger key; None for a key it cannot read
    trigger_key: str
    status: RunStatus
    outcome: list[Outcome]
    error: str | None
    ran_at: datetime


class RunReport(BaseModel):
    """What one run did: leads handled, by the status of their run."""

    handled: int = 0
    done: int = 0
    partial: int = 0
    failed: int = 0
    skipped: int = 0
