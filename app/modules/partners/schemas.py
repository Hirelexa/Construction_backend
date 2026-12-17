"""Request and response models for the partners API.

Percentages are ``Decimal`` and serialise as JSON strings. Inputs forbid unknown fields, so
``status``, ``partner_code`` and ``organization_id`` can never be sent by a client. The PAN and the
bank account number are accepted on input but never returned: reads carry the last four characters.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, ClassVar, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

PartnerStatus = Literal["pending", "active", "suspended", "terminated"]
Basis = Literal["agreement_value", "base_price"]
Trigger = Literal["booking", "agreement", "registration", "collection_percent"]
RowsPerPage = Literal[20, 50, 100]


def _str(max_length: int, pattern: str | None = None, *, upper: bool = False) -> StringConstraints:
    """The pattern is checked before ``to_upper`` applies, so cased patterns accept both cases."""
    return StringConstraints(
        strip_whitespace=True, min_length=1, max_length=max_length, to_upper=upper, pattern=pattern
    )


Text80 = Annotated[str, _str(80)]
Text100 = Annotated[str, _str(100)]
Text150 = Annotated[str, _str(150)]
Name = Annotated[str, _str(200)]
Text300 = Annotated[str, _str(300)]
Reason = Text300
Rera = Annotated[str, _str(60)]
Phone = Annotated[str, _str(20, r"^\+[1-9][0-9]{6,14}$")]
Email = Annotated[str, _str(254, r"^[^\s@]+@[^\s@]+\.[^\s@]+$")]
Label = Annotated[str, _str(40, r"^[^,]+$")]
Pincode = Annotated[str, _str(10, r"^[1-9][0-9]{5}$")]
Pan = Annotated[str, _str(10, r"^[A-Za-z]{5}[0-9]{4}[A-Za-z]$", upper=True)]
Aadhaar = Annotated[str, _str(12, r"^[2-9][0-9]{11}$")]
CpCode = Annotated[str, _str(40)]
AlternateEmails = Annotated[list[Email], Field(max_length=3)]
AlternatePhones = Annotated[list[Phone], Field(max_length=3)]
Gst = Annotated[
    str, _str(15, r"^[0-9]{2}[A-Za-z]{5}[0-9]{4}[A-Za-z][1-9A-Za-z][Zz][0-9A-Za-z]$", upper=True)
]
Ifsc = Annotated[str, _str(11, r"^[A-Za-z]{4}0[A-Za-z0-9]{6}$", upper=True)]
AccountNumber = Annotated[str, _str(18, r"^[0-9]{6,18}$")]
Percent = Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)]
PositivePercent = Annotated[Decimal, Field(gt=0, le=100, max_digits=5, decimal_places=2)]
Labels = Annotated[list[Label], Field(max_length=20)]

MAX_LABELS = 20
MAX_BULK = 1000


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _unique[T](values: list[T], what: str) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"{what} must not repeat")


# --- partners --------------------------------------------------------------------------------


class BankDetails(Strict):
    """Set as a whole: the account, its holder and the IFSC belong together."""

    account_holder: Text150
    account_number: AccountNumber
    ifsc: Ifsc
    bank_name: Text100 | None = None


def _not_in_the_future(value: date | None) -> date | None:
    if value is not None and value > date.today():  # noqa: DTZ011  (a calendar date, no timezone)
        raise ValueError("The date of birth cannot be in the future")
    return value


class PartnerCreate(Strict):
    name: Name
    company_name: Name | None = None
    phone_e164: Phone | None = None
    email: Email | None = None
    alternate_emails: AlternateEmails = []
    alternate_phones: AlternatePhones = []
    labels: Labels = []
    source_manager_id: uuid.UUID | None = None
    commission_percent: Percent | None = None
    existing_cp_code: CpCode | None = None
    date_of_birth: date | None = None
    address_line: Text300 | None = None
    locality: Text100 | None = None
    city: Text100 | None = None
    state: Text100 | None = None
    postal_code: Pincode | None = None
    rera_number: Rera | None = None
    gst_number: Gst | None = None
    pan: Pan | None = None
    aadhaar: Aadhaar | None = None
    tds_percent: Percent = Decimal(0)
    bank: BankDetails | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.phone_e164 is None and self.email is None:
            raise ValueError("Provide a mobile number or an email")
        _unique(self.labels, "labels")
        _unique(self.alternate_emails, "alternate emails")
        _unique(self.alternate_phones, "alternate mobile numbers")
        _not_in_the_future(self.date_of_birth)
        return self


class PartnerUpdate(Strict):
    """Never changes status (that is an action). ``version`` is the one read last."""

    nullable_fields: ClassVar[frozenset[str]] = frozenset(
        {
            "company_name",
            "phone_e164",
            "email",
            "source_manager_id",
            "address_line",
            "locality",
            "city",
            "state",
            "postal_code",
            "rera_number",
            "gst_number",
            "pan",
            "aadhaar",
            "bank",
            "commission_percent",
            "existing_cp_code",
            "date_of_birth",
        }
    )
    version: Annotated[int, Field(ge=1)]
    name: Name | None = None
    company_name: Name | None = None
    phone_e164: Phone | None = None
    email: Email | None = None
    alternate_emails: AlternateEmails | None = None
    alternate_phones: AlternatePhones | None = None
    labels: Labels | None = None
    source_manager_id: uuid.UUID | None = None
    commission_percent: Percent | None = None
    existing_cp_code: CpCode | None = None
    date_of_birth: date | None = None
    address_line: Text300 | None = None
    locality: Text100 | None = None
    city: Text100 | None = None
    state: Text100 | None = None
    postal_code: Pincode | None = None
    rera_number: Rera | None = None
    gst_number: Gst | None = None
    pan: Pan | None = None
    aadhaar: Aadhaar | None = None
    tds_percent: Percent | None = None
    bank: BankDetails | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        changed = self.model_fields_set - {"version"}
        if not changed:
            raise ValueError("Provide at least one field to change")
        for name in changed:
            if getattr(self, name) is None and name not in self.nullable_fields:
                raise ValueError(f"{name} cannot be null")
        if self.labels is not None:
            _unique(self.labels, "labels")
        if self.alternate_emails is not None:
            _unique(self.alternate_emails, "alternate emails")
        if self.alternate_phones is not None:
            _unique(self.alternate_phones, "alternate mobile numbers")
        _not_in_the_future(self.date_of_birth)
        return self


class PartnerRow(BaseModel):
    """One row of the Partner List: exactly its columns, plus the id for the row actions."""

    id: uuid.UUID
    name: str
    partner_code: str
    status: PartnerStatus
    company_name: str | None
    email: str | None
    phone_e164: str | None


class PartnerAnalyticsRow(BaseModel):
    """One partner on the Partners Dashboard."""

    id: uuid.UUID
    partner_code: str
    name: str
    status: PartnerStatus
    company_name: str | None
    leads: int
    site_visit_leads: int
    booked_leads: int
    bookings: int
    booking_value: Decimal
    # An estimate from the commission rules; null when no rate applies to any booking.
    commission_estimate: Decimal | None


class PartnerAnalyticsPage(BaseModel):
    items: list[PartnerAnalyticsRow]
    total: int
    page: int
    rows: int


class PartnerPage(BaseModel):
    items: list[PartnerRow]
    total: int
    page: int
    rows: int


class PersonRef(BaseModel):
    id: uuid.UUID
    name: str


class Facets(BaseModel):
    labels: list[str]
    source_managers: list[PersonRef]
    localities: list[str]
    postal_codes: list[str]


class BankOut(BaseModel):
    bank_name: str | None
    account_holder: str
    account_last4: str
    ifsc: str


class EmpanelmentOut(BaseModel):
    project_id: uuid.UUID
    commission_rule_id: uuid.UUID | None
    is_active: bool


class PortalInvitationOut(BaseModel):
    """A portal invitation sent to the partner that has not been accepted yet."""

    email: str
    expires_at: datetime


class PartnerDetail(BaseModel):
    id: uuid.UUID
    partner_code: str
    name: str
    company_name: str | None
    phone_e164: str | None
    email: str | None
    alternate_emails: list[str]
    alternate_phones: list[str]
    labels: list[str]
    source_manager: PersonRef | None
    # The login that uses the partner portal as this partner, when staff have linked one.
    portal_user: PersonRef | None = None
    portal_invitation: PortalInvitationOut | None = None
    commission_percent: Decimal | None
    existing_cp_code: str | None
    date_of_birth: date | None
    address_line: str | None
    locality: str | None
    city: str | None
    state: str | None
    postal_code: str | None
    rera_number: str | None
    gst_number: str | None
    pan_last4: str | None
    aadhaar_last4: str | None
    tds_percent: Decimal
    bank: BankOut | None
    status: PartnerStatus
    status_reason: str | None
    approved_at: datetime | None
    version: int
    created_at: datetime
    updated_at: datetime
    projects: list[EmpanelmentOut]


PartnerActionName = Literal[
    "approve", "suspend", "reactivate", "terminate", "reveal_pan", "reveal_bank"
]
NEEDS_REASON = frozenset({"suspend", "terminate"})


class PartnerAction(Strict):
    action: PartnerActionName
    reason: Reason | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.action in NEEDS_REASON and self.reason is None:
            raise ValueError(f"{self.action} needs a reason")
        return self


class RevealOut(BaseModel):
    field: Literal["pan", "bank_account"]
    value: str


class PartnerFilterBody(Strict):
    """The Partner List filters, as a request body (bulk actions)."""

    status: list[PartnerStatus] = []
    label: list[Label] = []
    source_manager_id: list[uuid.UUID] = []
    locality: list[Text100] = []
    postal_code: list[Pincode] = []
    q: Text100 | None = None


BulkActionName = Literal[
    "add_label", "remove_label", "assign_source_manager", "suspend", "reactivate"
]


class BulkAction(Strict):
    """Either ``partner_ids`` or ``filters``. ``source_manager_id: null`` unassigns."""

    action: BulkActionName
    partner_ids: Annotated[list[uuid.UUID], Field(min_length=1, max_length=MAX_BULK)] | None = None
    filters: PartnerFilterBody | None = None
    label: Label | None = None
    source_manager_id: uuid.UUID | None = None
    reason: Reason | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if (self.partner_ids is None) == (self.filters is None):
            raise ValueError("Send either partner_ids or filters")
        if self.action in ("add_label", "remove_label") and self.label is None:
            raise ValueError(f"{self.action} needs a label")
        manager_sent = "source_manager_id" in self.model_fields_set
        if self.action == "assign_source_manager" and not manager_sent:
            raise ValueError("assign_source_manager needs source_manager_id (null to unassign)")
        if self.action == "suspend" and self.reason is None:
            raise ValueError("suspend needs a reason")
        return self


class PartnerRef(BaseModel):
    id: uuid.UUID
    partner_code: str


class SkippedPartner(BaseModel):
    id: uuid.UUID
    partner_code: str | None
    reason: str


class BulkResult(BaseModel):
    action: BulkActionName
    changed: int
    skipped: int
    changed_partners: list[PartnerRef]
    skipped_partners: list[SkippedPartner]


class EmpanelmentIn(Strict):
    project_id: uuid.UUID
    commission_rule_id: uuid.UUID | None = None  # None: the project's default rule
    is_active: bool = True


class EmpanelmentSet(Strict):
    """The full set: projects left out are removed."""

    projects: Annotated[list[EmpanelmentIn], Field(max_length=200)]

    @model_validator(mode="after")
    def _check(self) -> Self:
        _unique([p.project_id for p in self.projects], "project_id")
        return self


# --- commission rules ------------------------------------------------------------------------


class TrancheIn(Strict):
    label: Text80
    trigger: Trigger
    trigger_value: PositivePercent | None = None  # percent collected, for collection_percent
    share_percent: PositivePercent

    @model_validator(mode="after")
    def _check(self) -> Self:
        if (self.trigger == "collection_percent") != (self.trigger_value is not None):
            raise ValueError("trigger_value is needed for collection_percent, and only for it")
        return self


Tranches = Annotated[list[TrancheIn], Field(min_length=1, max_length=20)]


def _check_tranches(tranches: list[TrancheIn]) -> None:
    total = sum((t.share_percent for t in tranches), Decimal(0))
    if total != 100:
        raise ValueError(f"The tranche shares add up to {total}, not 100")
    _unique([t.label for t in tranches], "tranche labels")


def _check_period(start: date | None, end: date | None) -> None:
    if start is not None and end is not None and end <= start:
        raise ValueError("effective_to must be after effective_from")


class RuleCreate(Strict):
    name: Text100
    rate_percent: PositivePercent
    basis: Basis = "agreement_value"
    gst_percent: Percent = Decimal(0)
    is_default: bool = False
    effective_from: date
    effective_to: date | None = None  # exclusive; None is open ended
    tranches: Tranches

    @model_validator(mode="after")
    def _check(self) -> Self:
        _check_tranches(self.tranches)
        _check_period(self.effective_from, self.effective_to)
        return self


class RuleUpdate(Strict):
    """``tranches``, when sent, replaces the whole list."""

    name: Text100 | None = None
    rate_percent: PositivePercent | None = None
    basis: Basis | None = None
    gst_percent: Percent | None = None
    is_default: bool | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    tranches: Tranches | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to change")
        for name in self.model_fields_set - {"effective_to"}:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        if self.tranches is not None:
            _check_tranches(self.tranches)
        _check_period(self.effective_from, self.effective_to)
        return self


class TrancheOut(BaseModel):
    seq: int
    label: str
    trigger: Trigger
    trigger_value: Decimal | None
    share_percent: Decimal


class RuleOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    name: str
    rate_percent: Decimal
    basis: Basis
    gst_percent: Decimal
    is_default: bool
    effective_from: date
    effective_to: date | None
    tranches: list[TrancheOut]
    created_at: datetime
    updated_at: datetime
