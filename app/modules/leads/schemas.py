"""Request and response shapes for leads. Inputs forbid unknown fields; outputs are explicit so a
new column never leaks by accident. Phone and email appear only in lead responses to people who
may see that lead, never in intake responses."""

import json
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Self, get_args

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_serializer,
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
PropertyType = Literal["1 BHK", "2 BHK", "3 BHK", "4 BHK", "5+ BHK", "Villa", "Plot", "Commercial"]
PROPERTY_TYPES: tuple[str, ...] = get_args(PropertyType)
PurchaseTimeline = Literal["immediate", "30_days", "90_days", "6_months", "later"]
SourceKind = Literal["digital", "offline", "built_in"]
Via = Literal["manual", "import", "intake"]
MAX_BULK = 1000
MAX_CITIES = 20
MAX_BUDGET = Decimal("10000000000")  # 1,000 crore
# Rupees, as a decimal (sent and returned as a string or number, never a float in storage).
Budget = Annotated[Decimal, Field(gt=0, le=MAX_BUDGET, max_digits=14, decimal_places=2)]
# A lead score (docs/LEAD_SCORING.md): a whole number from 0 to 100.
Score = Annotated[int, Field(ge=0, le=100)]
ScoreBand = Literal["High", "Medium", "Low"]


class ScorePart(BaseModel):
    """One line of why a lead has its score. ``factor`` is a weights key, or ``closed`` (a Lost
    or Junk lead scores 0), ``cap`` (the points went over 100) or ``floor`` (they went below 0)."""

    factor: str
    label: str
    points: int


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


def _property_types(values: list[str]) -> list[str]:
    """Each type once, in the usual order (1 BHK first, Commercial last)."""
    return sorted(set(values), key=PROPERTY_TYPES.index)


PropertyTypes = Annotated[
    list[PropertyType], Field(max_length=len(PROPERTY_TYPES) * 2), AfterValidator(_property_types)
]
# Where the buyer lives (not the project's city). Trimmed; empty means not known.
City = Annotated[str | None, _text(80)]
Name = Annotated[str | None, _text(50)]
Campaign = Annotated[str | None, _text(200)]
Phone = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
# A city to filter on: matched to the lead's city ignoring case.
CityName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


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


class CaptureFormCreate(Strict):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    campaign: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
        | None
    ) = None
    headline: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""
    subtitle: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] = ""


class CaptureFormUpdate(Strict):
    name: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
        | None
    ) = None
    campaign: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
        | None
    ) = None
    headline: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None = None
    subtitle: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None
    is_active: bool | None = None


class CaptureFormOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    source_id: uuid.UUID
    source_name: str
    name: str
    token: str
    campaign: str | None
    headline: str
    subtitle: str
    is_active: bool
    submissions_count: int
    last_submitted_at: datetime | None
    created_at: datetime


class PublicFormOut(BaseModel):
    token: str
    organization_name: str
    project_name: str
    project_city: str | None
    source_name: str
    campaign: str | None
    name: str
    headline: str
    subtitle: str
    is_active: bool


class PublicFormSubmit(Strict):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    phone: Annotated[str | None, StringConstraints(strip_whitespace=True, max_length=40)] = None
    email: Annotated[str | None, StringConstraints(strip_whitespace=True, max_length=254)] = None
    message: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] = ""
    consent_whatsapp: bool = True
    consent_call: bool = True

    @model_validator(mode="after")
    def _contact(self) -> Self:
        if not self.phone and not self.email:
            raise ValueError("Please enter a phone number or email address.")
        return self


class PublicFormSubmitResult(BaseModel):
    outcome: Literal["created", "duplicate"]
    reference: str
    message: str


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
    budget: Budget | None = None
    property_types: PropertyTypes = []
    purchase_timeline: PurchaseTimeline | None = None
    city: City = None
    nri: bool = False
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
    partner_id: uuid.UUID | None = None  # the channel partner who brought the lead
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
    partner_id: uuid.UUID | None = None  # null takes the partner off the lead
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
    budget: Budget | None = None
    property_types: PropertyTypes | None = None  # null or [] clears them
    purchase_timeline: PurchaseTimeline | None = None
    city: City = None
    nri: bool | None = None  # null means no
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
    # How far the lead is towards a flat booking (stages.py). Follows the status, site visits
    # and rating, so it updates by itself.
    stage: str
    qualification_status: str
    rating: str | None
    source_id: uuid.UUID | None
    source_name: str | None
    sub_source_id: uuid.UUID | None
    sub_source_name: str | None
    partner_id: uuid.UUID | None  # the channel partner who brought the lead, if one did
    partner_name: str | None
    campaign: str | None
    owner_id: uuid.UUID | None
    owner_name: str | None
    next_follow_up_at: datetime | None
    site_visit_count: int
    labels: list[str]
    budget: Decimal | None
    lost_reason: str | None  # why a Lost lead was lost
    property_types: list[str]
    purchase_timeline: str | None
    city: str | None
    nri: bool
    duplicate_count: int
    notes_count: int  # the notes written on the lead (not calls, status changes or follow-ups)
    is_favourite: bool
    archived: bool
    created_at: datetime
    activity_at: datetime
    # Worked out from the project's scoring model when read (docs/LEAD_SCORING.md).
    score: int
    score_band: ScoreBand
    source_kind: str | None = None
    latest_note: str | None = None
    latest_note_at: datetime | None = None
    email_replied: bool = False
    latest_whatsapp_status: str | None = None
    latest_email_status: str | None = None
    latest_call_outcome: str | None = None
    latest_call_disposition: str | None = None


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
    # Why the lead has its score: the factors that gave it points (docs/LEAD_SCORING.md).
    score_breakdown: list[ScorePart] = []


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
    budget_min: Budget | None = None
    budget_max: Budget | None = None
    property_type: list[PropertyType] = []
    purchase_timeline: list[PurchaseTimeline] = []
    city: Annotated[list[CityName], Field(max_length=MAX_CITIES)] = []
    nri: bool | None = None
    score_min: Score | None = None
    score_max: Score | None = None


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
    # Only with a list: people added to it, and people (new or repeat) who were in it already.
    list_added: int = 0
    list_already: int = 0


# --- public intake ---------------------------------------------------------------------------


class IntakePayload(BaseModel):
    """Strict: unknown fields are refused, except inside the size-limited ``ad`` block."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    external_id: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    name: Annotated[str, Field(max_length=200)] | None = None
    first_name: Annotated[str, Field(max_length=50)] | None = None
    last_name: Annotated[str, Field(max_length=50)] | None = None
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


# --- lists and segments ------------------------------------------------------------------------

ListCategory = Literal[
    "event", "database", "project", "partner", "sales", "vip", "import", "referral", "other"
]
AudienceName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
AudienceDescription = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
LabelText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
MAX_MEMBERS = 500


class ListCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: AudienceName
    category: ListCategory
    description: AudienceDescription = ""


class ListUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)
    name: AudienceName | None = None
    category: ListCategory | None = None
    description: AudienceDescription | None = None


class ListOut(BaseModel):
    id: uuid.UUID
    name: str
    category: str
    description: str
    member_count: int
    created_by_name: str | None
    created_at: datetime
    updated_at: datetime
    version: int


class MembersChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lead_ids: list[uuid.UUID] = Field(min_length=1, max_length=MAX_MEMBERS)


class MembersAdded(BaseModel):
    added: int
    already_in_list: int
    # Not a lead of this project, not visible to the caller, archived or merged.
    skipped: int


class MembersRemoved(BaseModel):
    removed: int


Match = Literal["all", "any"]
MAX_GROUPS = 5
SiteVisitState = Literal["done", "none", "scheduled", "missed", "cancelled"]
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
MessageChannel = Literal["whatsapp", "sms", "email", "call"]
MessageStatus = Literal["queued", "sent", "delivered", "failed", "skipped"]
StageName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
YesNo = Literal["yes", "no"]
MAX_RULES_SIZE = 8000  # bytes of stored JSON; lead_segments allows 8192


class SegmentConditions(BaseModel):
    """The conditions a segment can use. A list value matches any of its entries. Empty values
    and ``false`` mean "no condition", so the stored rules hold only what was chosen."""

    model_config = ConfigDict(extra="forbid")

    source_id: list[uuid.UUID] | None = Field(default=None, max_length=50)
    source_kind: list[SourceKind] | None = None
    status: list[LeadStatus] | None = None
    qualification: list[Qualification] | None = None
    rating: list[Rating | Literal["Unknown"]] | None = None  # Unknown: not rated
    owner_id: list[uuid.UUID] | None = Field(default=None, max_length=50)
    unassigned: bool | None = None
    labels: list[LabelText] | None = Field(default=None, max_length=20)
    campaign: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
        | None
    ) = None
    created_within_days: int | None = Field(default=None, ge=1, le=3650)
    inactive_for_days: int | None = Field(default=None, ge=1, le=3650)
    # done / none: completed visits or not; scheduled: a visit coming up; missed / cancelled:
    # the lead's latest visit was a no-show / cancelled.
    site_visit: SiteVisitState | None = None
    follow_up_due: bool | None = None
    list_id: uuid.UUID | None = None
    in_lists: list[uuid.UUID] | None = Field(default=None, max_length=20)
    budget_min: Budget | None = None  # budget at least this
    budget_max: Budget | None = None  # budget at most this
    property_types: list[PropertyType] | None = None  # looking for any of these
    # unknown: no timeline recorded.
    purchase_timeline: list[PurchaseTimeline | Literal["unknown"]] | None = None
    cities: list[CityName] | None = Field(default=None, max_length=MAX_CITIES)  # ignoring case
    nri: Literal["yes", "no"] | None = None  # absent: either
    score_min: Score | None = None  # the lead's score at least this
    score_max: Score | None = None  # the lead's score at most this
    budget_known: YesNo | None = None  # no: no budget recorded
    property_type_known: YesNo | None = None  # no: no property type recorded
    # The sales pipeline: the opportunity is in one of these stages (by name, ignoring case);
    # a live booking (yes) or none (no).
    opportunity_stage: list[StageName] | None = Field(default=None, max_length=20)
    booking: YesNo | None = None
    # Engagement: the lead replied to an email; an AI call ended with one of these outcomes or
    # dispositions; a member of one of these campaigns; a campaign or automation message on
    # ``message_channel`` (any channel when absent) has one of ``message_status``.
    email_replied: YesNo | None = None
    ai_call_outcome: list[CallOutcome] | None = None
    ai_call_disposition: list[CallDisposition] | None = None
    in_campaigns: list[uuid.UUID] | None = Field(default=None, max_length=20)
    message_channel: MessageChannel | None = None
    message_status: list[MessageStatus] | None = None

    @model_validator(mode="after")
    def _normalise(self) -> Self:
        for name in SegmentConditions.model_fields:
            value = getattr(self, name)
            if value is False or value == []:
                setattr(self, name, None)
            elif isinstance(value, list):
                setattr(self, name, list(dict.fromkeys(value)))  # a value chosen twice counts once
        if self.cities:  # "Pune" and "pune" are one city: the first spelling stays
            spellings: dict[str, str] = {}
            for city in self.cities:
                spellings.setdefault(city.casefold(), city)
            self.cities = list(spellings.values())
        if self.unassigned and self.owner_id:
            raise ValueError("Choose owners or unassigned leads, not both.")
        if self.message_channel and not self.message_status:
            raise ValueError("Choose what happened to the messages (message_status).")
        if self.opportunity_stage:
            stages: dict[str, str] = {}
            for stage in self.opportunity_stage:
                stages.setdefault(stage.casefold(), stage)
            self.opportunity_stage = list(stages.values())
        if self.budget_min and self.budget_max and self.budget_min > self.budget_max:
            raise ValueError("The lowest budget is above the highest.")
        if (
            self.score_min is not None
            and self.score_max is not None
            and self.score_min > self.score_max
        ):
            raise ValueError("The lowest score is above the highest.")
        return self

    def chosen(self) -> dict[str, Any]:
        """Only the conditions that were chosen, by name."""
        return {
            name: getattr(self, name)
            for name in SegmentConditions.model_fields
            if getattr(self, name) is not None
        }


class SegmentBlock(SegmentConditions):
    """A group of conditions, or the leads to leave out, with its own way of combining them."""

    match: Match = "all"

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.chosen():
            raise ValueError("Each group and the leave-out block need at least one condition.")
        return self


class SegmentRules(SegmentConditions):
    """Who is in a segment. ``match`` says whether all or any of the top-level conditions must
    hold; each group is one more such term, worked out with its own ``match``. Leads matching
    ``exclude`` are left out. Rules saved before groups existed read the same as before (all)."""

    match: Match = "all"
    groups: list[SegmentBlock] | None = Field(default=None, max_length=MAX_GROUPS)
    exclude: SegmentBlock | None = None

    @model_validator(mode="after")
    def _something(self) -> Self:
        if not self.groups:
            self.groups = None
        if not self.chosen() and self.groups is None and self.exclude is None:
            raise ValueError("Choose at least one condition.")
        if len(json.dumps(self.stored())) > MAX_RULES_SIZE:  # the table refuses more
            raise ValueError("These rules are too long. Use fewer values or groups.")
        return self

    def list_ids(self) -> set[uuid.UUID]:
        """Every list the rules use, at any level."""
        blocks: list[SegmentConditions] = [self, *(self.groups or ())]
        if self.exclude is not None:
            blocks.append(self.exclude)
        used = {b.list_id for b in blocks if b.list_id is not None}
        return used | {lid for b in blocks for lid in (b.in_lists or ())}

    def campaign_ids(self) -> set[uuid.UUID]:
        """Every campaign the rules use ("member of campaign"), at any level."""
        blocks: list[SegmentConditions] = [self, *(self.groups or ())]
        if self.exclude is not None:
            blocks.append(self.exclude)
        return {c for b in blocks for c in (b.in_campaigns or ())}

    def uses_score(self) -> bool:
        """Whether a condition anywhere in the rules is on the lead's score."""
        blocks: list[SegmentConditions] = [self, *(self.groups or ())]
        if self.exclude is not None:
            blocks.append(self.exclude)
        return any(b.score_min is not None or b.score_max is not None for b in blocks)

    def stored(self) -> dict[str, Any]:
        """Compact: no empty values, and no ``match`` where it is the default (all)."""
        return self.model_dump(mode="json", exclude_none=True, exclude_defaults=True)


class SegmentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: AudienceName
    description: AudienceDescription = ""
    rules: SegmentRules


class SegmentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)
    name: AudienceName | None = None
    description: AudienceDescription | None = None
    rules: SegmentRules | None = None


class SegmentOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str
    rules: SegmentRules
    member_count: int
    created_by_name: str | None
    created_at: datetime
    updated_at: datetime
    version: int

    @field_serializer("rules")
    def _chosen_rules(self, rules: SegmentRules) -> dict[str, Any]:
        return rules.stored()  # only the conditions that were chosen


class SegmentPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rules: SegmentRules


class SegmentCount(BaseModel):
    count: int
    # The current leads the viewer may see, so the screen can say "271 leads, 4.5% of leads".
    of_total: int = 0


class LabelCount(BaseModel):
    label: str
    leads: int


class SegmentOptions(BaseModel):
    """Values to choose from in the segment builder: the labels in use (most used first) and the
    project's opportunity stages."""

    labels: list[LabelCount]
    opportunity_stages: list[str]


class NamedRef(BaseModel):
    id: uuid.UUID
    name: str


class CampaignRef(NamedRef):
    status: str


class LeadAudiences(BaseModel):
    """Where one lead belongs on the Campaign page: the lists it is in, the segments it matches
    now (the project's first 100 segments by name are checked) and the campaigns it is a member
    of."""

    lists: list[NamedRef]
    segments: list[NamedRef]
    campaigns: list[CampaignRef]
    segments_checked: int


# --- campaigns (planned and tracked; outreach sends) ---------------------------------------------

CampaignKind = Literal["engagement", "acquisition"]
CampaignStatus = Literal["draft", "scheduled", "running", "completed", "cancelled"]
Channel = Literal[
    "whatsapp",
    "email",
    "sms",
    "ai_calling",
    "phone_call",
    "site_visit_event",
    "google_ads",
    "meta_ads",
    "property_portals",
    "website",
    "exhibition",
    "print",
    "other",
]
CampaignName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
]
TrackingName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]
Spend = Annotated[Decimal, Field(ge=0, le=MAX_BUDGET, max_digits=14, decimal_places=2)]
MAX_SOURCES = 20


class Audience(BaseModel):
    """An engagement campaign's audience: who is in, who is left out. A person in several included
    lists or segments is one person."""

    model_config = ConfigDict(extra="forbid")

    include_lists: list[uuid.UUID] = Field(default=[], max_length=MAX_SOURCES)
    include_segments: list[uuid.UUID] = Field(default=[], max_length=MAX_SOURCES)
    exclude_lists: list[uuid.UUID] = Field(default=[], max_length=MAX_SOURCES)
    exclude_segments: list[uuid.UUID] = Field(default=[], max_length=MAX_SOURCES)
    skip_converted: bool = True
    skip_lost: bool = True
    # Leave out customers: a live booking, or rated Booked (at the start and at every send).
    skip_booked: bool = True
    # At every send: skip a lead another campaign or automation messaged within these days.
    skip_contacted_within_days: int | None = Field(default=None, ge=1, le=30)

    @model_validator(mode="after")
    def _one_side(self) -> Self:
        for name in ("include_lists", "include_segments", "exclude_lists", "exclude_segments"):
            setattr(self, name, list(dict.fromkeys(getattr(self, name))))  # chosen twice: once
        if set(self.include_lists) & set(self.exclude_lists) or set(self.include_segments) & set(
            self.exclude_segments
        ):
            raise ValueError("A list or segment cannot be both included and left out.")
        return self

    @property
    def is_empty(self) -> bool:
        return not self.include_lists and not self.include_segments


class Recorded(BaseModel):
    """Numbers the team records by hand for a campaign run in outside tools (an agency, a
    WhatsApp tool, an event). Messages the app sends itself are counted separately
    (``outreach``: "Sent from the app")."""

    model_config = ConfigDict(extra="forbid")

    sent: Annotated[int, Field(ge=0, le=10_000_000)] | None = None
    delivered: Annotated[int, Field(ge=0, le=10_000_000)] | None = None
    responded: Annotated[int, Field(ge=0, le=10_000_000)] | None = None
    actual_spend: Spend | None = None


class CampaignFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objective: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] = ""
    channels: list[Channel] = Field(min_length=1, max_length=6)
    owner_id: uuid.UUID | None = None
    budget: Budget | None = None
    start_date: date | None = None
    end_date: date | None = None
    message: Annotated[str, Field(max_length=4000)] = ""
    tracking_name: TrackingName | None = None
    audience: Audience = Audience()
    # Recurring: a new occurrence (its own campaign) every this many days, until repeat_until.
    repeat_every_days: int | None = Field(default=None, ge=1, le=90)
    repeat_until: date | None = None

    @model_validator(mode="after")
    def _dates(self) -> Self:
        self.channels = list(dict.fromkeys(self.channels))
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError("The end date is before the start date.")
        if self.repeat_until is not None and self.repeat_every_days is None:
            raise ValueError("Choose how often it repeats.")
        if self.repeat_every_days is not None and self.start_date is None:
            raise ValueError("A recurring campaign needs a start date.")
        return self


class CampaignCreate(CampaignFields):
    name: CampaignName
    kind: CampaignKind


class CampaignUpdate(BaseModel):
    """Every field optional; only the fields sent change."""

    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)
    name: CampaignName | None = None
    kind: CampaignKind | None = None
    objective: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] | None = (
        None
    )
    channels: list[Channel] | None = Field(default=None, min_length=1, max_length=6)
    owner_id: uuid.UUID | None = None
    budget: Budget | None = None
    start_date: date | None = None
    end_date: date | None = None
    message: Annotated[str, Field(max_length=4000)] | None = None
    tracking_name: TrackingName | None = None
    audience: Audience | None = None
    recorded: Recorded | None = None
    repeat_every_days: int | None = Field(default=None, ge=1, le=90)
    repeat_until: date | None = None


class CampaignAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["schedule", "start", "complete", "cancel"]
    version: int = Field(ge=1)


class AudienceOut(BaseModel):
    include_lists: list[uuid.UUID]
    include_segments: list[uuid.UUID]
    exclude_lists: list[uuid.UUID]
    exclude_segments: list[uuid.UUID]
    skip_converted: bool
    skip_lost: bool
    skip_booked: bool = True
    skip_contacted_within_days: int | None = None


class RecordedOut(BaseModel):
    sent: int | None
    delivered: int | None
    responded: int | None
    actual_spend: Decimal | None


class CampaignOut(BaseModel):
    id: uuid.UUID
    name: str
    kind: str
    status: str
    objective: str
    channels: list[str]
    owner_id: uuid.UUID | None
    owner_name: str | None
    budget: Decimal | None
    start_date: date | None
    end_date: date | None
    message: str
    tracking_name: str | None
    audience: AudienceOut
    recorded: RecordedOut
    audience_size: int
    repeat_every_days: int | None = None
    repeat_until: date | None = None
    series_id: uuid.UUID | None = None
    started_at: datetime | None
    completed_at: datetime | None
    created_by_name: str | None
    created_at: datetime
    updated_at: datetime
    version: int


class CampaignChoice(BaseModel):
    """A campaign a new lead can be said to come from. ``tracking_name`` is what the lead stores."""

    name: str
    tracking_name: str
    channels: list[str]


class Performance(BaseModel):
    people: int
    contacted: int
    qualified: int
    site_visits: int
    converted: int
    booked: int
    new_qualified: int | None = None
    new_site_visits: int | None = None
    new_converted: int | None = None
    tracked_spend: Decimal | None = None


class AudienceSource(BaseModel):
    kind: Literal["list", "segment"]
    id: uuid.UUID
    name: str
    include: bool


class CampaignDetail(CampaignOut):
    performance: Performance
    sources: list[AudienceSource]


class SourceCount(BaseModel):
    kind: Literal["list", "segment"]
    id: uuid.UUID
    name: str
    count: int


class AudiencePreview(BaseModel):
    total: int
    picked: int
    duplicates_removed: int
    excluded: int
    sources: list[SourceCount]


class TrackingQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tracking_name: TrackingName


class TrackingPreview(BaseModel):
    leads: int
    spend: Decimal


# --- lead scoring (docs/LEAD_SCORING.md) ----------------------------------------------------

# Points for one factor: a whole number (strictly: not "30", not 30.5) from -50 to 50.
Points = Annotated[int, Field(strict=True, ge=-50, le=50)]
BandFrom = Annotated[int, Field(strict=True, ge=1, le=100)]


class ScoringWeights(BaseModel):
    """The points each factor gives a lead. Every factor is required: a change sends the whole
    model, so what is saved is exactly what was shown."""

    model_config = ConfigDict(extra="forbid", strict=True)

    rating_hot: Points
    rating_warm: Points
    rating_cold: Points
    qualified: Points
    budget_1cr_plus: Points
    budget_50l_to_1cr: Points
    budget_below_50l: Points
    timeline_immediate: Points
    timeline_30_days: Points
    timeline_90_days: Points
    timeline_6_months: Points
    property_type_known: Points
    site_visit_done: Points
    status_interested: Points
    status_active: Points
    active_7_days: Points
    inactive_30_days: Points
    email_replied: Points


class ScoringModelIn(BaseModel):
    """A proposed model: the points and where the High and Medium bands start."""

    model_config = ConfigDict(extra="forbid")

    weights: ScoringWeights
    high_from: BandFrom
    medium_from: BandFrom

    @model_validator(mode="after")
    def _bands(self) -> Self:
        if self.medium_from >= self.high_from:
            raise ValueError("Medium has to start below High.")
        return self


class ScoringPut(ScoringModelIn):
    # The version that was read; 0 while the project uses the defaults.
    version: int = Field(strict=True, ge=0)


class ScoreDistribution(BaseModel):
    high: int
    medium: int
    low: int


class ScoringOut(BaseModel):
    weights: ScoringWeights
    high_from: int
    medium_from: int
    is_default: bool  # no model saved: the built-in defaults apply
    version: int  # 0 while the defaults apply
    updated_at: datetime | None
    updated_by_name: str | None
    distribution: ScoreDistribution


class LeadEmailCreate(Strict):
    subject: Annotated[str, Field(min_length=1, max_length=200)]
    body: Annotated[str, Field(min_length=1, max_length=800)]


class LeadDocumentOut(BaseModel):
    id: uuid.UUID
    lead_id: uuid.UUID
    file_name: str
    content_type: str
    size_bytes: int
    uploaded_by: uuid.UUID | None
    uploaded_by_name: str | None
    created_at: datetime


class LeadKeyword(BaseModel):
    word: str
    count: int


class LeadInsightsOut(BaseModel):
    professional: list[str]
    salary: str | None
    keywords: list[LeadKeyword]
    activity_counts: dict[str, int]
    bot_summary: str | None


class DraftMessageRequest(Strict):
    channel: Literal["whatsapp", "email"]


class DraftMessageOut(BaseModel):
    channel: Literal["whatsapp", "email"]
    subject: str | None
    body: str


class BotConversationItem(BaseModel):
    id: uuid.UUID
    channel: str
    status: str
    subject: str | None
    body: str
    created_at: datetime
