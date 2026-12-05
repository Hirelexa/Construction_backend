import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Self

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
