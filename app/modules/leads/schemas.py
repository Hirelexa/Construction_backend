"""Request and response shapes for leads. Inputs forbid unknown fields; outputs are explicit so a
new column never leaks by accident. Phone and email appear only in lead responses to people who
may see that lead, never in intake responses."""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from app.modules.leads.normalise import clean_text, normalise_email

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
Qualification = Literal["Qualification Pending", "Qualified", "Unqualified"]
Rating = Literal["Cold", "Warm", "Hot", "Hold", "Booked"]
SourceKind = Literal["digital", "offline", "built_in"]
Via = Literal["manual", "import", "intake"]
MAX_BULK = 1000


def _text(max_length: int) -> Any:
    def check(value: str | None) -> str | None:
        try:
            return clean_text(value, max_length)
        except ValueError as exc:
            raise ValueError(str(exc)) from None

    return AfterValidator(check)


def _email(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    cleaned = normalise_email(value)
    if cleaned is None:
        raise ValueError("is not a valid email address")
    return cleaned


Email = Annotated[str | None, AfterValidator(_email)]
Name = Annotated[str | None, _text(100)]
Campaign = Annotated[str | None, _text(200)]
Phone = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- sources ---------------------------------------------------------------------------------


class SourceCreate(Strict):
    name: Annotated[str, Field(min_length=1, max_length=80)]
    kind: SourceKind = "digital"
    sort_order: Annotated[int, Field(ge=0, le=1000)] = 0


class SourceUpdate(Strict):
    name: Annotated[str, Field(min_length=1, max_length=80)] | None = None
    kind: SourceKind | None = None
    is_active: bool | None = None
    sort_order: Annotated[int, Field(ge=0, le=1000)] | None = None


class SubSourceCreate(Strict):
    name: Annotated[str, Field(min_length=1, max_length=80)]


class SubSourceUpdate(Strict):
    name: Annotated[str, Field(min_length=1, max_length=80)] | None = None
    is_active: bool | None = None


class SubSourceOut(Out):
    id: uuid.UUID
    name: str
    is_active: bool


class SourceOut(Out):
    id: uuid.UUID
    name: str
    kind: str
    is_active: bool
    sort_order: int
    sub_sources: list[SubSourceOut] = []


class SourceList(BaseModel):
    items: list[SourceOut]


class RuleOut(BaseModel):
    source_id: uuid.UUID
    auto_assign: bool
    user_ids: list[uuid.UUID]


class IntakeKeyStatus(BaseModel):
    id: uuid.UUID
    source_id: uuid.UUID
    name: str
    key_prefix: str
    last_used_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime
    rejected_last_7_days: int


class RulesOut(BaseModel):
    rules: list[RuleOut]
    intake_keys: list[IntakeKeyStatus]


class RulePut(Strict):
    auto_assign: bool
    user_ids: Annotated[list[uuid.UUID], Field(max_length=50)]

    @model_validator(mode="after")
    def _distinct(self) -> Self:
        if len(set(self.user_ids)) != len(self.user_ids):
            raise ValueError("user_ids must not repeat")
        if self.auto_assign and not self.user_ids:
            raise ValueError("auto_assign needs at least one user")
        return self


class IntakeKeyCreate(Strict):
    name: Annotated[str, Field(min_length=1, max_length=80)]


class IntakeKeyCreated(BaseModel):
    id: uuid.UUID
    name: str
    key_prefix: str
    key: str  # shown once; only its hash is stored


# --- leads -----------------------------------------------------------------------------------


class LeadExtras(Strict):
    """Optional fields a lead can be created with or edited to have."""

    campaign: Campaign = None
    description: Annotated[str, Field(max_length=4000)] = ""
    referral_name: Annotated[str | None, _text(150)] = None
    cp_accompanied_customer: Annotated[str | None, _text(150)] = None
    labels: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=40)]], Field(max_length=20)
    ] = []
    qualification_status: Qualification = "Qualification Pending"
    rating: Rating | None = None
    age: Annotated[int, Field(ge=0, le=130)] | None = None
    annual_income: Annotated[str | None, _text(40)] = None
    company: Annotated[str | None, _text(150)] = None
    designation: Annotated[str | None, _text(150)] = None
    next_follow_up_at: datetime | None = None
    ad_info: dict[str, Any] = {}


class LeadCreate(LeadExtras):
    first_name: Name = None
    last_name: Name = None
    email: Email = None
    phone: Phone | None = None
    secondary_phones: Annotated[list[Phone], Field(max_length=4)] = []
    source_id: uuid.UUID
    sub_source_id: uuid.UUID | None = None
    owner_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _contact(self) -> Self:
        if not self.phone and not self.email:
            raise ValueError("a phone number or an email is required")
        return self


class LeadUpdate(Strict):
    """Never carries status, owner, archive or merge state: those change only through actions."""

    version: Annotated[int, Field(ge=1)]
    first_name: Name = None
    last_name: Name = None
    email: Email = None
    phone: Phone | None = None
    secondary_phones: Annotated[list[Phone], Field(max_length=4)] | None = None
    source_id: uuid.UUID | None = None
    sub_source_id: uuid.UUID | None = None
    campaign: Campaign = None
    description: Annotated[str, Field(max_length=4000)] | None = None
    referral_name: Annotated[str | None, _text(150)] = None
    cp_accompanied_customer: Annotated[str | None, _text(150)] = None
    labels: (
        Annotated[list[Annotated[str, Field(min_length=1, max_length=40)]], Field(max_length=20)]
        | None
    ) = None
    qualification_status: Qualification | None = None
    rating: Rating | None = None
    age: Annotated[int, Field(ge=0, le=130)] | None = None
    annual_income: Annotated[str | None, _text(40)] = None
    company: Annotated[str | None, _text(150)] = None
    designation: Annotated[str | None, _text(150)] = None
    next_follow_up_at: datetime | None = None
    profile: dict[str, Any] | None = None
    re_engaged_count: Annotated[int, Field(ge=0)] | None = None
    ivr_missed: bool | None = None
    email_replied: bool | None = None


class LeadRow(BaseModel):
    id: uuid.UUID
    lead_number: str
    first_name: str
    last_name: str
    email: str | None
    phone: str | None
    status: str
    qualification_status: str
    rating: str | None
    source_id: uuid.UUID | None
    source_name: str | None
    sub_source_id: uuid.UUID | None
    sub_source_name: str | None
    campaign: str | None
    owner_id: uuid.UUID | None
    owner_name: str | None
    next_follow_up_at: datetime | None
    site_visit_count: int
    labels: list[str]
    duplicate_count: int
    is_favourite: bool
    archived: bool
    created_at: datetime
    activity_at: datetime


class LeadPage(BaseModel):
    items: list[LeadRow]
    next_cursor: str | None


class ActivityOut(BaseModel):
    id: uuid.UUID
    lead_id: uuid.UUID
    type: str
    actor_label: str
    detail: str
    created_at: datetime
    # Only on a follow-up: when it is due. Only on a follow_up_done: the follow-up it completes.
    follow_up_at: datetime | None = None
    ref_id: uuid.UUID | None = None


class DuplicateOut(BaseModel):
    id: uuid.UUID
    source_name: str | None
    campaign: str | None
    via: str
    possible: bool
    other_lead_id: uuid.UUID | None
    arrived_at: datetime


class AlsoEnquired(BaseModel):
    project_id: uuid.UUID
    project_name: str
    lead_id: uuid.UUID


class LeadDetail(LeadRow):
    country_code: str | None
    secondary_phones: list[str]
    description: str
    referral_name: str | None
    cp_accompanied_customer: str | None
    lost_reason: str | None
    ad_info: dict[str, Any]
    profile: dict[str, Any]
    age: int | None
    annual_income: str | None
    company: str | None
    designation: str | None
    re_engaged_count: int
    ivr_missed: bool
    email_replied: bool
    version: int
    created_via: str
    anonymized: bool
    assigned_at: datetime | None
    also_enquired: list[AlsoEnquired] = []
    activities: list[ActivityOut] = []
    duplicates: list[DuplicateOut] = []


class CreateResult(BaseModel):
    """``lead`` is omitted when the person is a repeat arrival on a lead the caller may not see."""

    outcome: Literal["created", "duplicate"]
    lead_id: uuid.UUID
    lead_number: str
    lead: LeadDetail | None


class LeadFilterBody(Strict):
    """The same filters as the list. Used by actions that select 'everything on this filter'."""

    source_id: list[uuid.UUID] = []
    sub_source_id: list[uuid.UUID] = []
    campaign: Annotated[str | None, Field(max_length=200)] = None
    status: list[LeadStatus] = []
    qualification: list[Qualification] = []
    rating: list[Rating] = []
    owner_id: list[uuid.UUID] = []
    unassigned: bool = False
    created_from: datetime | None = None
    created_to: datetime | None = None
    follow_up_due: bool = False
    archived: bool = False
    q: Annotated[str | None, Field(max_length=100)] = None


class ActionRequest(Strict):
    action: Literal[
        "assign", "set_status", "archive", "restore", "anonymise", "favourite", "unfavourite"
    ]
    lead_ids: Annotated[list[uuid.UUID], Field(max_length=MAX_BULK)] = []
    filters: LeadFilterBody | None = None
    owner_id: uuid.UUID | None = None  # assign: the new owner; omit or null to unassign
    status: SettableStatus | None = None
    lost_reason: Annotated[str | None, Field(min_length=1, max_length=200)] = None

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if bool(self.lead_ids) == (self.filters is not None):
            raise ValueError("send either lead_ids or filters")
        if self.action == "set_status":
            if self.status is None:
                raise ValueError("status is required for set_status")
            if (self.status == "Lost") != (self.lost_reason is not None):
                raise ValueError("lost_reason is required for Lost, and only for it")
        return self


class Skipped(BaseModel):
    lead_id: uuid.UUID
    reason: str


class ActionResult(BaseModel):
    changed: int
    skipped: list[Skipped]


class ActivityCreate(Strict):
    type: Literal["note", "call", "follow_up"]
    detail: Annotated[str, Field(min_length=1, max_length=1000)]
    follow_up_at: datetime | None = None

    @model_validator(mode="after")
    def _follow_up(self) -> Self:
        if (self.type == "follow_up") != (self.follow_up_at is not None):
            raise ValueError("follow_up_at is required for a follow_up, and only for it")
        return self


class MergeRequest(Strict):
    duplicate_id: uuid.UUID


class StatRow(BaseModel):
    key: str | None
    label: str | None
    count: int


class StatsOut(BaseModel):
    group_by: str
    total: int
    rows: list[StatRow]


# --- import ----------------------------------------------------------------------------------


class ImportIssue(BaseModel):
    row: int
    field: str | None = None
    message: str


class ImportReport(BaseModel):
    import_id: uuid.UUID | None
    dry_run: bool
    status: Literal["validated", "completed", "failed"]
    total_rows: int
    created: int
    duplicates: int
    errors: list[ImportIssue]


# --- public intake ---------------------------------------------------------------------------


class IntakePayload(BaseModel):
    """Strict: unknown fields are refused, except inside the size-limited ``ad`` block."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    external_id: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    name: Annotated[str, Field(max_length=200)] | None = None
    first_name: Annotated[str, Field(max_length=100)] | None = None
    last_name: Annotated[str, Field(max_length=100)] | None = None
    phone: Annotated[str, Field(max_length=40)] | None = None
    email: Annotated[str, Field(max_length=254)] | None = None
    sub_source: Annotated[str, Field(max_length=80)] | None = None
    campaign: Annotated[str, Field(max_length=200)] | None = None
    message: Annotated[str, Field(max_length=2000)] | None = None
    ad: dict[str, Any] = {}
    received_at: datetime | None = None


class IntakeResult(BaseModel):
    outcome: Literal["created", "duplicate"]
    reference: str  # opaque: never the lead's name, phone or email
