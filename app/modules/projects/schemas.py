import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from app.modules.projects.models import ProjectStatus

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
City = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


def _blank_is_none(value: Any) -> Any:
    """A form field left empty arrives as ``""``: that means "no value", not an invalid one."""
    return None if isinstance(value, str) and not value.strip() else value


# Optional free text: an empty box is stored as no value.
Address = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] | None,
    BeforeValidator(_blank_is_none),
]
ReraNumber = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=60)] | None,
    BeforeValidator(_blank_is_none),
]
# One numbered term of the booking form; a project keeps at most 30 of them.
Term = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
BookingTerms = Annotated[list[Term], Field(min_length=1, max_length=30)]
Charge = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]

# The collection account printed on demand letters. Empty text clears a field.
AccountName = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None,
    BeforeValidator(_blank_is_none),
]
AccountNo = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[0-9]{6,30}$")] | None,
    BeforeValidator(_blank_is_none),
]


def _ifsc(value: Any) -> Any:
    """An IFSC is written in capitals; empty means no value."""
    value = _blank_is_none(value)
    return value.strip().upper() if isinstance(value, str) else value


Ifsc = Annotated[
    Annotated[str, StringConstraints(pattern=r"^[A-Z]{4}0[A-Z0-9]{6}$")] | None,
    BeforeValidator(_ifsc),
]
BankText = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] | None,
    BeforeValidator(_blank_is_none),
]

Code = Annotated[
    str,
    StringConstraints(
        min_length=2,
        max_length=40,
        pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$",
    ),
]


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Left out, the server makes it from the name (see ProjectService.create).
    code: Code | None = None
    name: Name
    city: City | None = None
    address: Address = None
    rera_number: ReraNumber = None
    launch_date: date | None = None
    possession_date: date | None = None
    status: ProjectStatus = ProjectStatus.PLANNING
    # Left out, the booking form uses the default terms and the default AOS cancellation charge.
    booking_terms: BookingTerms | None = None
    aos_cancellation_charge: Charge | None = None
    collection_account_name: AccountName = None
    collection_account_no: AccountNo = None
    collection_ifsc: Ifsc = None
    collection_bank: BankText = None
    collection_branch: BankText = None


class ProjectUpdate(BaseModel):
    """Partial update. The code is the project's identifier and cannot change."""

    model_config = ConfigDict(extra="forbid")

    name: Name | None = None
    city: City | None = None
    address: Address = None
    rera_number: ReraNumber = None
    launch_date: date | None = None
    possession_date: date | None = None
    status: ProjectStatus | None = None
    # The booking form's terms (null goes back to the default terms) and the charge levied when a
    # booking is cancelled for missing the Agreement of Sale (null uses the default charge).
    booking_terms: BookingTerms | None = None
    aos_cancellation_charge: Charge | None = None
    collection_account_name: AccountName = None
    collection_account_no: AccountNo = None
    collection_ifsc: Ifsc = None
    collection_bank: BankText = None
    collection_branch: BankText = None

    @model_validator(mode="after")
    def _check_fields(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        for field in ("name", "status"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class ProjectRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    city: str | None
    address: str | None
    rera_number: str | None
    launch_date: date | None
    possession_date: date | None
    status: ProjectStatus
    booking_terms: list[str] | None = None
    aos_cancellation_charge: Decimal | None = None
    collection_account_name: str | None = None
    collection_account_no: str | None = None
    collection_ifsc: str | None = None
    collection_bank: str | None = None
    collection_branch: str | None = None
    created_at: datetime
    updated_at: datetime


class SetupStep(BaseModel):
    id: str
    label: str
    required: bool
    done: bool
    detail: str | None


class SetupStatus(BaseModel):
    project_id: uuid.UUID
    complete: bool
    steps: list[SetupStep]


# --- Project foundation: general information ----------------------------------------------------

ProjectType = Literal[
    "residential_apartments",
    "residential_villas",
    "plotted_development",
    "office_buildings",
    "retail",
    "industrial",
    "infrastructure",
    "institutional",
    "mixed_use",
]
DevelopmentModel = Literal[
    "joint_development",
    "owned_development",
    "lease",
    "contract_development",
]
MeasurementSystem = Literal["metric", "imperial"]
# The page cannot archive a project: that is the Projects list's Archive button.
GeneralStatus = Literal["planning", "active", "completed"]


# Optional free text of at most N characters: an empty box means no value.
Text10 = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=10)] | None,
    BeforeValidator(_blank_is_none),
]
Text80 = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] | None,
    BeforeValidator(_blank_is_none),
]
Text120 = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None,
    BeforeValidator(_blank_is_none),
]
Text200 = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None,
    BeforeValidator(_blank_is_none),
]
Text2000 = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None,
    BeforeValidator(_blank_is_none),
]


def _financial_year(value: Any) -> Any:
    value = _blank_is_none(value)
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip().replace("\u2013", "-")
        parts = value.split("-")
        if (
            len(parts) == 2
            and len(parts[0]) == 4
            and len(parts[1]) == 2
            and parts[0].isdigit()
            and parts[1].isdigit()
            and int(parts[1]) == (int(parts[0]) + 1) % 100
        ):
            return value
    raise ValueError("A financial year looks like 2026-27")


FinancialYear = Annotated[str | None, BeforeValidator(_financial_year)]
Latitude = Annotated[Decimal | None, Field(ge=-90, le=90, max_digits=9, decimal_places=6)]
Longitude = Annotated[Decimal | None, Field(ge=-180, le=180, max_digits=9, decimal_places=6)]

# What the page needs before it counts as complete (the fields marked * on it).
GENERAL_REQUIRED = (
    "name",
    "legal_name",
    "company",
    "project_type",
    "development_model",
    "country",
    "state",
    "district",
    "city",
    "locality",
    "address",
    "planned_start_date",
    "planned_completion_date",
    "measurement_system",
    "financial_year",
)


class GeneralInfoUpdate(BaseModel):
    """Partial update of the General Information page. A field sent as null or empty is cleared
    (name and status cannot be cleared)."""

    model_config = ConfigDict(extra="forbid")

    name: Name | None = None
    status: GeneralStatus | None = None
    legal_name: Text200 = None
    company: Text120 = None
    business_unit: Text120 = None
    project_type: ProjectType | None = None
    development_model: DevelopmentModel | None = None
    description: Text2000 = None
    country: Text80 = None
    state: Text80 = None
    district: Text80 = None
    city: Text80 = None
    locality: Text120 = None
    pin_code: Text10 = None
    latitude: Latitude = None
    longitude: Longitude = None
    address: Address = None
    planned_start_date: date | None = None
    planned_completion_date: date | None = None
    actual_start_date: date | None = None
    measurement_system: MeasurementSystem | None = None
    financial_year: FinancialYear = None

    @model_validator(mode="after")
    def _check_fields(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        for field in ("name", "status"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        start, end = self.planned_start_date, self.planned_completion_date
        if start is not None and end is not None and end < start:
            raise ValueError("The planned completion date cannot be before the planned start date")
        return self


class GeneralInfoRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_number: int
    code: str
    name: str
    status: ProjectStatus
    legal_name: str | None
    company: str | None
    business_unit: str | None
    project_type: str | None
    development_model: str | None
    description: str | None
    country: str | None
    state: str | None
    district: str | None
    city: str | None
    locality: str | None
    pin_code: str | None
    latitude: Decimal | None
    longitude: Decimal | None
    address: str | None
    planned_start_date: date | None
    planned_completion_date: date | None
    actual_start_date: date | None
    measurement_system: str | None
    financial_year: str | None
    # The versions of the logo and cover image, or null when there is none.
    logo_version: int | None = None
    cover_version: int | None = None
    # The fields marked * that are still empty. Empty means the page is complete.
    missing: list[str] = Field(default_factory=list)
    updated_at: datetime


class GeneralOptions(BaseModel):
    """What the organization's other projects already use, offered as suggestions."""

    companies: list[str]
    business_units: list[str]
