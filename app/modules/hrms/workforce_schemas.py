"""Request and response schemas for trades, workers, work orders, rates and allocations."""

import re
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

Code = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
_PHONE_NOISE = re.compile(r"[\s\-().]")
# The country codes the worker forms offer. Keep in step with the frontend's COUNTRY_CODES.
COUNTRY_CODES = (
    "91",
    "977",
    "880",
    "94",
    "971",
    "966",
    "974",
    "968",
    "965",
    "973",
    "1",
    "44",
    "61",
    "65",
)
MOBILE_ERROR = "Enter a 10 digit mobile number with its country code, e.g. +91 9876543210."


def worker_mobile(value: str) -> str:
    """A country code and a 10 digit number, stored as ``+<code><number>``. A bare 10 digit
    number is taken as Indian (+91), so the same phone is always one worker."""
    raw = _PHONE_NOISE.sub("", value)
    if re.fullmatch(r"[0-9]{10}", raw):
        return "+91" + raw
    if raw.startswith("+"):
        for code in COUNTRY_CODES:
            if raw[1:].startswith(code) and re.fullmatch(r"[0-9]{10}", raw[1 + len(code) :]):
                return raw
    raise ValueError(MOBILE_ERROR)


Mobile = Annotated[str, StringConstraints(strip_whitespace=True), AfterValidator(worker_mobile)]
Money = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]

WorkerStatus = Literal["pending_verification", "active", "inactive", "blocked", "demobilised"]
WorkOrderStatus = Literal["draft", "active", "closed"]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class TradeCreate(_In):
    code: Code
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    skill_category: Short | None = None
    standard_unit: Annotated[str, StringConstraints(max_length=20)] | None = None


class TradeRead(_Out):
    id: uuid.UUID
    code: str
    name: str
    skill_category: str | None
    standard_unit: str | None
    status: str


class ContractorOptionRead(_Out):
    id: uuid.UUID
    name: str
    trade: str
    status: str


class TradeUpdate(_In):
    name: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
        | None
    ) = None
    skill_category: Short | None = None
    standard_unit: Annotated[str, StringConstraints(max_length=20)] | None = None
    status: Literal["active", "archived"] | None = None

    @model_validator(mode="after")
    def _has_changes(self) -> "TradeUpdate":
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        for field in ("name", "status"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


IdType = Literal["aadhaar", "voter_id", "driving_licence", "passport", "other"]
IdNumber = Annotated[str, StringConstraints(strip_whitespace=True, min_length=4, max_length=30)]


def checked_id_number(id_type: str | None, id_number: str | None) -> str | None:
    """An Aadhaar number is exactly 12 digits (spaces are dropped); other IDs keep their form."""
    if id_type != "aadhaar" or id_number is None:
        return id_number
    digits = id_number.replace(" ", "")
    if not re.fullmatch(r"[0-9]{12}", digits):
        raise ValueError("An Aadhaar number has exactly 12 digits.")
    return digits


class WorkerCreate(_In):
    contractor_id: uuid.UUID
    full_name: Name
    trade_id: uuid.UUID | None = None
    custom_trade_name: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
        | None
    ) = None
    mobile: Mobile | None = None
    skill_level: Short | None = None
    gender: Short | None = None
    date_of_birth: date | None = None
    experience_years: (
        Annotated[Decimal, Field(ge=0, le=70, max_digits=4, decimal_places=1)] | None
    ) = None
    id_type: IdType | None = None
    id_number: IdNumber | None = None

    @model_validator(mode="after")
    def _id_pair(self) -> "WorkerCreate":
        if (self.id_type is None) != (self.id_number is None):
            raise ValueError("id_type and id_number must be given together")
        self.id_number = checked_id_number(self.id_type, self.id_number)
        return self

    @model_validator(mode="after")
    def _trade_selection(self) -> "WorkerCreate":
        if (self.trade_id is None) == (self.custom_trade_name is None):
            raise ValueError("Select an existing trade or provide a custom trade, not both.")
        return self


class WorkerUpdate(_In):
    full_name: Name | None = None
    trade_id: uuid.UUID | None = None
    custom_trade_name: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
        | None
    ) = None
    mobile: Mobile | None = None
    skill_level: Short | None = None
    gender: Short | None = None
    date_of_birth: date | None = None
    experience_years: (
        Annotated[Decimal, Field(ge=0, le=70, max_digits=4, decimal_places=1)] | None
    ) = None

    @model_validator(mode="after")
    def _has_changes(self) -> "WorkerUpdate":
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        for field in ("full_name",):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        if self.trade_id is not None and self.custom_trade_name is not None:
            raise ValueError("Choose an existing trade or a custom trade, not both.")
        if (
            "trade_id" in self.model_fields_set
            and self.trade_id is None
            and not self.custom_trade_name
        ):
            raise ValueError("Provide a custom trade name when no trade is selected.")
        if (
            "custom_trade_name" in self.model_fields_set
            and self.custom_trade_name is None
            and self.trade_id is None
        ):
            raise ValueError("A worker must have an existing or custom trade.")
        return self


class WorkerReason(_In):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]


class WorkerRead(_Out):
    id: uuid.UUID
    worker_code: str
    contractor_id: uuid.UUID
    full_name: str
    trade_id: uuid.UUID | None
    custom_trade_name: str | None = None
    mobile: str | None
    skill_level: str | None
    gender: str | None
    date_of_birth: date | None
    experience_years: Decimal | None
    id_type: str | None = None
    id_last4: str | None = None
    status: str
    verified_at: datetime | None
    created_at: datetime
    compliance_status: str = "missing"


class WorkerDecision(_In):
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] | None = None


class WorkOrderCreate(_In):
    work_order_no: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)
    ]
    contractor_id: uuid.UUID
    project_id: uuid.UUID
    package: Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None = None
    scope: Annotated[str, StringConstraints(max_length=2000)] | None = None
    authorised_manpower: Annotated[int, Field(ge=0, le=100000)] = 0
    start_date: date
    end_date: date | None = None
    max_overtime_hours_per_day: Annotated[
        Decimal, Field(ge=0, le=24, max_digits=4, decimal_places=1)
    ] = Decimal("4.0")

    @model_validator(mode="after")
    def _dates(self) -> "WorkOrderCreate":
        if self.end_date is not None and self.end_date < self.start_date:
            raise ValueError("end_date cannot be before start_date")
        return self


class WorkOrderRead(_Out):
    id: uuid.UUID
    work_order_no: str
    contractor_id: uuid.UUID
    project_id: uuid.UUID
    package: str | None
    scope: str | None
    authorised_manpower: int
    start_date: date
    end_date: date | None
    max_overtime_hours_per_day: Decimal
    status: str
    allocated: int = 0
    balance: int = 0


class WorkOrderUpdate(_In):
    package: Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None = None
    scope: Annotated[str, StringConstraints(max_length=2000)] | None = None
    authorised_manpower: Annotated[int, Field(ge=0, le=100000)] | None = None
    end_date: date | None = None
    max_overtime_hours_per_day: (
        Annotated[Decimal, Field(ge=0, le=24, max_digits=4, decimal_places=1)] | None
    ) = None

    @model_validator(mode="after")
    def _has_changes(self) -> "WorkOrderUpdate":
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        if "authorised_manpower" in self.model_fields_set and self.authorised_manpower is None:
            raise ValueError("authorised_manpower cannot be null")
        return self


class RateUpdate(_In):
    daily_rate: Money | None = None
    overtime_rate: Money | None = None
    effective_to: date | None = None

    @model_validator(mode="after")
    def _has_changes(self) -> "RateUpdate":
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        for field in ("daily_rate", "overtime_rate"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class RateCreate(_In):
    trade_id: uuid.UUID
    skill_level: Annotated[str, StringConstraints(strip_whitespace=True, max_length=30)] = ""
    daily_rate: Money
    overtime_rate: Money = Decimal("0")
    effective_from: date
    effective_to: date | None = None

    @model_validator(mode="after")
    def _dates(self) -> "RateCreate":
        if self.effective_to is not None and self.effective_to < self.effective_from:
            raise ValueError("effective_to cannot be before effective_from")
        return self


class RateRead(_Out):
    id: uuid.UUID
    work_order_id: uuid.UUID
    trade_id: uuid.UUID
    skill_level: str
    daily_rate: Decimal
    overtime_rate: Decimal
    effective_from: date
    effective_to: date | None


class AllocationCreate(_In):
    worker_id: uuid.UUID
    work_order_id: uuid.UUID
    work_site_id: uuid.UUID | None = None
    shift_id: uuid.UUID | None = None
    default_activity_id: uuid.UUID | None = None
    default_location_id: uuid.UUID | None = None
    start_date: date
    end_date: date | None = None
    override_reason: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]
        | None
    ) = None

    @model_validator(mode="after")
    def _dates(self) -> "AllocationCreate":
        if self.end_date is not None and self.end_date < self.start_date:
            raise ValueError("end_date cannot be before start_date")
        return self


class AllocationUpdate(_In):
    default_activity_id: uuid.UUID | None = None
    default_location_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _has_changes(self) -> "AllocationUpdate":
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        return self


class AllocationEnd(_In):
    end_date: date


class AllocationRead(_Out):
    id: uuid.UUID
    worker_id: uuid.UUID
    project_id: uuid.UUID
    work_site_id: uuid.UUID | None
    work_order_id: uuid.UUID
    shift_id: uuid.UUID | None
    default_activity_id: uuid.UUID | None = None
    default_location_id: uuid.UUID | None = None
    start_date: date
    end_date: date | None
    status: str


# The documents a worker can hold. Keep in step with the frontend's DOCUMENT_TYPES
# (src/modules/hrms/documentTypes.ts). Documents saved before this list keep their old names.
DocumentType = Literal[
    "Identity proof",
    "Address proof",
    "Safety induction",
    "Medical fitness",
    "Skill certificate",
    "Insurance",
    "Labour licence",
]


class DocumentCreate(_In):
    document_type: DocumentType
    document_number: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=60)] | None
    ) = None
    issue_date: date | None = None
    expiry_date: date | None = None

    @model_validator(mode="after")
    def _dates(self) -> "DocumentCreate":
        if (
            self.issue_date is not None
            and self.expiry_date is not None
            and self.expiry_date < self.issue_date
        ):
            raise ValueError("expiry_date cannot be before issue_date")
        return self


class DocumentDecision(_In):
    approve: bool


class DocumentRead(_Out):
    id: uuid.UUID
    worker_id: uuid.UUID
    document_type: str
    document_number: str | None
    issue_date: date | None
    expiry_date: date | None
    file_key: str | None
    verification_status: str
    verified_at: datetime | None
    expired: bool = False


class ContractorUserRead(BaseModel):
    account_id: uuid.UUID
    name: str
    email: str
    role: str
    status: str


class InboxCounts(BaseModel):
    workers_to_verify: int
    muster_rolls_to_verify: int
    overtime_to_verify: int
    documents_expiring: int
    invoices_to_verify: int
