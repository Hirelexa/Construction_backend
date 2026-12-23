"""Request and response shapes for Owners. Inputs forbid unknown fields and carry explicit limits.

Two response shapes exist for booking data: the *basic* one and the *extended* one. The extended
fields are **absent** from the basic shape, not empty or masked (docs/OWNERS_REQUIREMENTS.md
section 5). ``projection.py`` chooses between them from the caller's permission.
"""

import re
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

KycStatus = Literal["pending", "submitted", "verified", "rejected"]
BookingStatus = Literal["booked", "registered", "cancelled"]
PartyRole = Literal["primary", "co_owner"]
LoanStatus = Literal["not_applied", "applied", "sanctioned", "disbursed"]
DocType = Literal[
    "kyc_pan",
    "kyc_aadhaar_masked",
    "kyc_address_proof",
    "kyc_photo",
    "kyc_passport",
    "kyc_other",
    "agreement_signed",
    "sale_deed",
    "payment_proof",
    "brochure",
    "cost_sheet",
    "application_form",
    "project_plan",
    "floor_plan",
    "unit_plan",
    "municipal_agreement",
    "construction_agreement",
    "rera_document",
    "drawing",
    "site_layout",
    "parking_layout",
    "media_other",
    "other",
]
ActionName = Literal[
    "submit_kyc", "verify_kyc", "reject_kyc", "archive", "restore", "reveal_pan", "erase"
]

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Money = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]

_PHONE_NOISE = re.compile(r"[\s\-().]")


def normalize_phone(value: str) -> str:
    """E.164. A bare 10 digit number is taken as Indian (+91)."""
    raw = _PHONE_NOISE.sub("", value.strip())
    if raw.startswith("00"):
        raw = "+" + raw[2:]
    if not raw.startswith("+"):
        raw = "+91" + raw.lstrip("0") if len(raw.lstrip("0")) == 10 else "+" + raw
    if not re.fullmatch(r"\+[1-9][0-9]{7,14}", raw):
        raise ValueError("Enter a valid phone number, for example +919876543210.")
    return raw


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- customers -----------------------------------------------------------------------------


class CustomerFields(_In):
    salutation: Annotated[str, StringConstraints(max_length=10)] | None = None
    full_name: Name | None = None
    relation_type: Literal["son_of", "daughter_of", "wife_of", "husband_of"] | None = None
    relative_name: Name | None = None
    occupation: Annotated[str, StringConstraints(max_length=100)] | None = None
    email: (
        Annotated[str, StringConstraints(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")]
        | None
    ) = None
    phone: Annotated[str, StringConstraints(max_length=25)] | None = None
    alternate_phone: Annotated[str, StringConstraints(max_length=25)] | None = None
    date_of_birth: date | None = None
    address_line: Annotated[str, StringConstraints(max_length=300)] | None = None
    landmark: Annotated[str, StringConstraints(max_length=150)] | None = None
    city: Short | None = None
    state: Short | None = None
    postal_code: Annotated[str, StringConstraints(max_length=20)] | None = None
    country_code: Annotated[str, StringConstraints(pattern=r"^[A-Za-z]{2}$")] | None = None
    is_nri: bool | None = None
    pan: Annotated[str, StringConstraints(min_length=10, max_length=10)] | None = None
    aadhaar_last4: Annotated[str, StringConstraints(pattern=r"^[0-9]{4}$")] | None = None

    @field_validator("phone", "alternate_phone")
    @classmethod
    def _phone(cls, value: str | None) -> str | None:
        return normalize_phone(value) if value else None

    @field_validator("email")
    @classmethod
    def _email(cls, value: str | None) -> str | None:
        return value.lower() if value else None

    @field_validator("date_of_birth")
    @classmethod
    def _dob(cls, value: date | None) -> date | None:
        if value is not None and not (date(1900, 1, 1) <= value <= datetime.now(UTC).date()):
            raise ValueError("Date of birth is not valid.")
        return value


class CustomerCreate(CustomerFields):
    full_name: Name
    source_lead_id: uuid.UUID | None = None
    # Phone and email are soft matches. The first call without this flag returns the possible
    # matches as a 409, and the person chooses to reuse one or send the same call with it set.
    allow_duplicates: bool = False


class CustomerUpdate(CustomerFields):
    version: int = Field(ge=1)


class CustomerActionRequest(_In):
    action: ActionName
    note: Annotated[str, StringConstraints(max_length=300)] | None = None
    version: int | None = Field(default=None, ge=1)


class CustomerOut(_Out):
    id: uuid.UUID
    salutation: str | None = None
    full_name: str
    relation_type: str | None = None
    relative_name: str | None = None
    occupation: str | None = None
    email: str | None
    phone: str | None
    alternate_phone: str | None
    date_of_birth: date | None
    address_line: str | None
    landmark: str | None = None
    city: str | None
    state: str | None
    postal_code: str | None
    country_code: str
    is_nri: bool
    has_pan: bool
    pan_last4: str | None
    aadhaar_last4: str | None
    kyc_status: KycStatus
    kyc_reviewed_by: uuid.UUID | None
    kyc_reviewed_at: datetime | None
    kyc_note: str | None
    source_lead_id: uuid.UUID | None
    archived: bool
    erased: bool = False
    units_owned: int = 0
    version: int
    created_at: datetime
    updated_at: datetime


class CustomerListItem(CustomerOut):
    document_count: int = 0
    unit_numbers: list[str] = []


class OwnedUnit(_Out):
    booking_id: uuid.UUID
    project_id: uuid.UUID
    booking_number: int
    booking_status: BookingStatus
    role: PartyRole
    share_percent: Decimal | None
    unit_number: str
    tower: str
    floor: int
    unit_type: str
    agreement_value: Decimal
    booked_on: date


class DocumentOut(_Out):
    id: uuid.UUID
    customer_id: uuid.UUID | None
    booking_id: uuid.UUID | None
    project_id: uuid.UUID | None  # set on the files a project keeps for its sales team
    tower_id: uuid.UUID | None  # the tower a drawing is of, when it is of one
    unit_id: uuid.UUID | None  # the flat a drawing is of
    description: str | None  # what an "other" picture of the Inventory page shows
    contract_id: uuid.UUID | None
    doc_type: DocType
    file_name: str
    content_type: str
    size_bytes: int
    scan_status: Literal["pending", "clean", "infected"]
    uploaded_by: uuid.UUID | None
    replaced: bool
    created_at: datetime


class DocumentLink(BaseModel):
    path: str  # relative to the API host; works without the bearer token until it expires
    expires_at: datetime


class CustomerDetail(CustomerOut):
    units: list[OwnedUnit]
    documents: list[DocumentOut]


class CustomerActionResult(BaseModel):
    customer: CustomerOut
    pan: str | None = None  # only for reveal_pan


class CustomerStats(BaseModel):
    total: int
    kyc_pending: int
    kyc_submitted: int
    kyc_verified: int
    kyc_rejected: int
    nri: int
    multi_unit: int


class KeysetPage[T](BaseModel):
    items: list[T]
    next_cursor: str | None = None


# --- booking buyers and details -------------------------------------------------------------


class PartyIn(_In):
    customer_id: uuid.UUID
    role: PartyRole
    share_percent: (
        Annotated[Decimal, Field(gt=0, le=100, max_digits=5, decimal_places=2)] | None
    ) = None


class PartiesReplace(_In):
    parties: Annotated[list[PartyIn], Field(min_length=1, max_length=10)]


class PartyOut(BaseModel):
    customer_id: uuid.UUID
    full_name: str
    phone: str | None
    email: str | None
    kyc_status: KycStatus
    pan_last4: str | None
    role: PartyRole
    share_percent: Decimal | None


class UnitRef(BaseModel):
    id: uuid.UUID
    number: str
    tower_id: uuid.UUID
    tower: str
    floor: int
    unit_type: str
    saleable_area: Decimal


class OwnerBookingBasic(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    booking_number: int
    status: BookingStatus
    booked_on: date
    registered_on: date | None
    # The Agreement of Sale is due by this date; overdue once it passes without an agreement date.
    aos_due_on: date | None = None
    aos_overdue: bool = False
    unit: UnitRef
    buyer_name: str
    buyer_phone: str | None
    primary_customer_id: uuid.UUID | None
    co_owners: list[str]
    agreement_value: Decimal
    # The money received on the booking so far (recorded payments), and who sold it.
    amount_paid: Decimal
    sales_person: str | None
    kyc_status: KycStatus


class DetailsFields(BaseModel):
    agreement_no: str | None
    agreement_date: date | None
    registration_no: str | None
    stamp_duty: Decimal | None
    loan_status: LoanStatus
    loan_bank: str | None
    loan_sanctioned_amount: Decimal | None
    corpus_fund: Decimal | None
    maintenance_deposit: Decimal | None
    caution_deposit: Decimal | None
    relationship_manager_id: uuid.UUID | None
    relationship_manager: str | None
    possession_date: date | None
    # The bays allotted to the flat, and what was sold with it (the entitlement on the booking).
    # Bays are allotted on booking for a package or picked bays, and later in Inventory otherwise,
    # so a flat can have parking sold and no bay yet.
    parking_slots: list[str]
    parking_type: str | None
    parking_level: str | None
    parking_size: str | None
    parking_bays: int | None
    parking_amount: Decimal | None
    lead_source: str | None
    lead_sub_source: str | None
    stage: str | None


class OwnerBookingExtended(OwnerBookingBasic, DetailsFields):
    pass


class DetailsUpdate(_In):
    """Partial edit. ``version`` is the details row's version, or 0 when it has never been saved."""

    version: int = Field(ge=0)
    agreement_no: Annotated[str, StringConstraints(max_length=60)] | None = None
    agreement_date: date | None = None
    registration_no: Annotated[str, StringConstraints(max_length=60)] | None = None
    stamp_duty: Money | None = None
    loan_status: LoanStatus | None = None
    loan_bank: Annotated[str, StringConstraints(max_length=100)] | None = None
    loan_sanctioned_amount: (
        Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=2)] | None
    ) = None
    corpus_fund: Money | None = None
    maintenance_deposit: Money | None = None
    caution_deposit: Money | None = None
    relationship_manager_id: uuid.UUID | None = None
    possession_date: date | None = None


class DetailsOut(DetailsFields):
    version: int


class OwnerBookingStats(BaseModel):
    total: int
    by_status: dict[str, int]
    by_tower: dict[str, int]
    by_loan_status: dict[str, int] | None = None  # extended: absent without the permission
    # How many of these bookings have a signed agreement ("agreement_signed") and a sale deed.
    by_document: dict[str, int] | None = None


class DuesRow(BaseModel):
    """One unit with demand invoices not yet paid: past due (overdue) or still to come (due)."""

    booking_id: uuid.UUID
    booking_number: int
    unit_number: str
    tower: str
    floor: int
    owner_name: str
    invoices: int
    outstanding: Decimal
    oldest_due: date
    days_overdue: int  # 0 for units that are only due


class DuesPage(BaseModel):
    items: list[DuesRow]
    total: int
    page: int
    rows: int


class ContractOut(_Out):
    id: uuid.UUID
    booking_id: uuid.UUID
    template_id: uuid.UUID
    template_name: str
    template_version: int
    generation: int
    signed: bool
    signed_document_id: uuid.UUID | None
    generated_by: uuid.UUID | None
    generated_at: datetime


class ContractDetail(ContractOut):
    rendered_body: str
    placeholder_values: dict[str, str]


class OwnerBookingDetail(BaseModel):
    booking: OwnerBookingBasic
    parties: list[PartyOut]
    contracts: list[ContractOut]
    documents: list[DocumentOut]
    details: DetailsOut | None = None  # the key is absent without owners:view_extended


# --- templates and contracts ----------------------------------------------------------------


class TemplateCreate(_In):
    project_id: uuid.UUID
    name: Short
    body: Annotated[str, StringConstraints(min_length=1, max_length=200_000)]


class TemplateUpdate(_In):
    is_active: Literal[False]  # a version can be switched off; to change the text, create a new one


class TemplateOut(_Out):
    id: uuid.UUID
    project_id: uuid.UUID
    name: str
    version: int
    is_active: bool
    created_at: datetime


class TemplateDetail(TemplateOut):
    body: str


class ContractGenerate(_In):
    template_id: uuid.UUID | None = None  # default: the project's active template


class TemplateInfo(BaseModel):
    placeholders: list[str]
