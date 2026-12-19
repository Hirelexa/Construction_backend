"""Request and response shapes of the Project foundation registers.

Each register has one input shape (used to add a record and to replace one: the page sends the
whole form) and one output shape. Inputs forbid unknown fields; an empty optional text box means
"no value".
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, ClassVar, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    computed_field,
    model_validator,
)

from app.modules.foundation import choices as c


def _blank_is_none(value: Any) -> Any:
    return None if isinstance(value, str) and not value.strip() else value


Req40 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
Req60 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
Req120 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Req160 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Opt60 = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=60)] | None,
    BeforeValidator(_blank_is_none),
]
Opt120 = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None,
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
Opt500 = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None,
    BeforeValidator(_blank_is_none),
]
OptLong = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)] | None,
    BeforeValidator(_blank_is_none),
]
Area = Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=2)]
OptArea = Annotated[Decimal | None, Field(ge=0, max_digits=14, decimal_places=2)]
Money = Annotated[Decimal | None, Field(ge=0, max_digits=16, decimal_places=2)]
Share = Annotated[Decimal, Field(gt=0, le=100, max_digits=5, decimal_places=2)]


class RegisterIn(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RegisterOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    PREFIX: ClassVar[str] = ""
    id: uuid.UUID
    number: int
    created_at: datetime
    updated_at: datetime

    @computed_field  # type: ignore[prop-decorator]
    @property
    def code(self) -> str:
        return f"{self.PREFIX}-{self.number:03d}"


def _dates_in_order(first: date | None, second: date | None, message: str) -> None:
    if first is not None and second is not None and second < first:
        raise ValueError(message)


# --- Land & Ownership ----------------------------------------------------------------------------


class LandParcelIn(RegisterIn):
    survey_number: Req60
    village: Opt120 = None
    area_sqm: Area
    net_developable_sqm: OptArea = None
    acquisition_type: c.AcquisitionType
    acquisition_date: date | None = None
    acquisition_cost: Money = None
    registration_number: Opt60 = None
    title_status: c.ReviewStatus = c.ReviewStatus.PENDING
    encumbrance_status: c.EncumbranceStatus = c.EncumbranceStatus.CLEAR
    conversion_status: c.ConversionStatus = c.ConversionStatus.PENDING
    boundary_north: Opt200 = None
    boundary_south: Opt200 = None
    boundary_east: Opt200 = None
    boundary_west: Opt200 = None

    @model_validator(mode="after")
    def _net_within_gross(self) -> Self:
        if self.net_developable_sqm is not None and self.net_developable_sqm > self.area_sqm:
            raise ValueError("The net developable area cannot be more than the parcel's area")
        return self


class LandParcelOut(RegisterOut):
    PREFIX: ClassVar[str] = "LP"
    survey_number: str
    village: str | None
    area_sqm: Decimal
    net_developable_sqm: Decimal | None
    acquisition_type: c.AcquisitionType
    acquisition_date: date | None
    acquisition_cost: Decimal | None
    registration_number: str | None
    title_status: c.ReviewStatus
    encumbrance_status: c.EncumbranceStatus
    conversion_status: c.ConversionStatus
    boundary_north: str | None
    boundary_south: str | None
    boundary_east: str | None
    boundary_west: str | None


class LandOwnerIn(RegisterIn):
    parcel_id: uuid.UUID
    name: Req120
    ownership_type: c.OwnershipType
    share_percent: Share
    settlement_status: c.SettlementStatus = c.SettlementStatus.PENDING
    contact: Opt120 = None
    ownership_document: Opt200 = None
    development_agreement: Opt120 = None
    consideration_type: c.ConsiderationType | None = None
    allocation_note: Opt60 = None


class LandOwnerOut(RegisterOut):
    PREFIX: ClassVar[str] = "OW"
    parcel_id: uuid.UUID
    name: str
    ownership_type: c.OwnershipType
    share_percent: Decimal
    settlement_status: c.SettlementStatus
    contact: str | None
    ownership_document: str | None
    development_agreement: str | None
    consideration_type: c.ConsiderationType | None
    allocation_note: str | None


class LandDocumentIn(RegisterIn):
    parcel_id: uuid.UUID | None = None
    category: c.LandDocumentCategory
    title: Req160
    version: Req40 = "v1"
    effective_date: date | None = None
    expiry_date: date | None = None
    file_reference: Opt200 = None
    responsible_person: Opt120 = None
    status: c.ReviewStatus = c.ReviewStatus.PENDING

    @model_validator(mode="after")
    def _dates(self) -> Self:
        _dates_in_order(
            self.effective_date,
            self.expiry_date,
            "The expiry date cannot be before the effective date",
        )
        return self


class LandDocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    parcel_id: uuid.UUID | None
    category: c.LandDocumentCategory
    title: str
    version: str
    effective_date: date | None
    expiry_date: date | None
    file_reference: str | None
    responsible_person: str | None
    status: c.ReviewStatus
    created_at: datetime
    updated_at: datetime


class LandAllocationIn(RegisterIn):
    landowner_share_percent: Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)]


class LandAllocationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    landowner_share_percent: Decimal


# --- Legal Documentation -------------------------------------------------------------------------


class LegalRecordIn(RegisterIn):
    title: Req160
    category: Req60
    version: Req40 = "v1"
    owner: Opt120 = None
    status: c.ReviewStatus = c.ReviewStatus.PENDING
    effective_date: date | None = None
    expiry_date: date | None = None
    confidentiality: c.Confidentiality = c.Confidentiality.INTERNAL
    file_reference: Opt200 = None
    observations: OptLong = None
    approval_history: Opt500 = None

    @model_validator(mode="after")
    def _dates(self) -> Self:
        _dates_in_order(
            self.effective_date,
            self.expiry_date,
            "The expiry date cannot be before the effective date",
        )
        return self


class LegalRecordOut(RegisterOut):
    PREFIX: ClassVar[str] = "LEG"
    title: str
    category: str
    version: str
    owner: str | None
    status: c.ReviewStatus
    effective_date: date | None
    expiry_date: date | None
    confidentiality: c.Confidentiality
    file_reference: str | None
    observations: str | None
    approval_history: str | None


class LegalRiskIn(RegisterIn):
    reference: Opt60 = None
    title: Req160
    risk_type: c.RiskType
    parcel_id: uuid.UUID | None = None
    risk_level: c.Level = c.Level.MEDIUM
    status: c.RiskStatus = c.RiskStatus.OPEN
    case_authority: Opt120 = None
    next_review_date: date | None = None
    responsible_person: Opt120 = None
    notes: OptLong = None


class LegalRiskOut(RegisterOut):
    PREFIX: ClassVar[str] = "RISK"
    reference: str | None
    title: str
    risk_type: c.RiskType
    parcel_id: uuid.UUID | None
    risk_level: c.Level
    status: c.RiskStatus
    case_authority: str | None
    next_review_date: date | None
    responsible_person: str | None
    notes: str | None


class LegalObligationIn(RegisterIn):
    title: Req160
    related_agreement: Opt120 = None
    responsible_person: Opt120 = None
    due_date: date | None = None
    priority: c.Level = c.Level.MEDIUM
    status: c.ObligationStatus = c.ObligationStatus.OPEN
    effective_date: date | None = None
    deliverable_details: OptLong = None


class LegalObligationOut(RegisterOut):
    PREFIX: ClassVar[str] = "OBL"
    title: str
    related_agreement: str | None
    responsible_person: str | None
    due_date: date | None
    priority: c.Level
    status: c.ObligationStatus
    effective_date: date | None
    deliverable_details: str | None


# --- Liaisoning & Approvals ----------------------------------------------------------------------


class ApprovalIn(RegisterIn):
    name: Req160
    authority: Req120
    category: c.ApprovalCategory
    applicability: c.Applicability = c.Applicability.REQUIRED
    target_date: date | None = None
    status: c.ApprovalStatus = c.ApprovalStatus.NOT_STARTED
    application_number: Opt60 = None
    application_date: date | None = None
    government_fee: Money = None
    approval_date: date | None = None
    expiry_date: date | None = None
    liaison_officer: Opt120 = None
    supporting_documents: Opt300 = None
    remarks: OptLong = None

    @model_validator(mode="after")
    def _dates(self) -> Self:
        _dates_in_order(
            self.approval_date,
            self.expiry_date,
            "The expiry date cannot be before the approval date",
        )
        return self


class ApprovalOut(RegisterOut):
    PREFIX: ClassVar[str] = "APP"
    name: str
    authority: str
    category: c.ApprovalCategory
    applicability: c.Applicability
    target_date: date | None
    status: c.ApprovalStatus
    application_number: str | None
    application_date: date | None
    government_fee: Decimal | None
    approval_date: date | None
    expiry_date: date | None
    liaison_officer: str | None
    supporting_documents: str | None
    remarks: str | None


class ApprovalFollowUpIn(RegisterIn):
    title: Req160
    approval_id: uuid.UUID
    owner: Opt120 = None
    due_date: date | None = None
    status: c.FollowUpStatus = c.FollowUpStatus.OPEN
    communication_date: date | None = None
    remarks: OptLong = None


class ApprovalFollowUpOut(RegisterOut):
    PREFIX: ClassVar[str] = "FU"
    title: str
    approval_id: uuid.UUID
    owner: str | None
    due_date: date | None
    status: c.FollowUpStatus
    communication_date: date | None
    remarks: str | None


# --- Area & Building Configuration ---------------------------------------------------------------


class AreaStatementIn(RegisterIn):
    name: Req120
    basis: Opt160 = None
    approved_sqm: OptArea = None
    proposed_sqm: Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]
    status: c.AreaStatus = c.AreaStatus.DRAFT
    remarks: OptLong = None


class AreaStatementOut(RegisterOut):
    PREFIX: ClassVar[str] = "AR"
    name: str
    basis: str | None
    approved_sqm: Decimal | None
    proposed_sqm: Decimal
    status: c.AreaStatus
    remarks: str | None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def variance_sqm(self) -> Decimal | None:
        """Proposed less approved; empty until there is an approved figure."""
        return None if self.approved_sqm is None else self.proposed_sqm - self.approved_sqm


class FloorConfigurationIn(RegisterIn):
    tower_id: uuid.UUID
    name: Req60
    floor_type: c.FloorType
    area_sqm: Annotated[Decimal | None, Field(gt=0, max_digits=14, decimal_places=2)] = None
    height_m: Annotated[Decimal | None, Field(gt=0, le=30, max_digits=5, decimal_places=2)] = None
    unit_count: Annotated[int | None, Field(ge=0, le=500)] = None
    drawing_reference: Opt120 = None
    status: c.AreaStatus = c.AreaStatus.DRAFT
    remarks: OptLong = None


class FloorConfigurationOut(RegisterOut):
    PREFIX: ClassVar[str] = "FL"
    tower_id: uuid.UUID
    name: str
    floor_type: c.FloorType
    area_sqm: Decimal | None
    height_m: Decimal | None
    unit_count: int | None
    drawing_reference: str | None
    status: c.AreaStatus
    remarks: str | None


# --- Project Team -------------------------------------------------------------------------------


class TeamRoleIn(RegisterIn):
    name: Req60
    department: Opt60 = None
    required: bool = True
    description: Opt300 = None


class TeamRoleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    department: str | None
    required: bool
    description: str | None
    created_at: datetime
    updated_at: datetime
    # Filled in by the service: how many active people hold the role.
    active_members: int = 0


class TeamMemberIn(RegisterIn):
    role_id: uuid.UUID
    employee_id: uuid.UUID
    allocation_percent: Annotated[Decimal, Field(gt=0, le=100, max_digits=5, decimal_places=2)] = (
        Decimal(100)
    )
    start_date: date | None = None
    end_date: date | None = None
    reports_to_id: uuid.UUID | None = None
    access_scope: Opt120 = None
    responsibilities: OptLong = None
    status: c.TeamMemberStatus = c.TeamMemberStatus.ACTIVE

    @model_validator(mode="after")
    def _dates(self) -> Self:
        _dates_in_order(
            self.start_date, self.end_date, "The end date cannot be before the start date"
        )
        return self


class TeamMemberOut(RegisterOut):
    PREFIX: ClassVar[str] = "TM"
    role_id: uuid.UUID
    employee_id: uuid.UUID
    allocation_percent: Decimal
    start_date: date | None
    end_date: date | None
    reports_to_id: uuid.UUID | None
    access_scope: str | None
    responsibilities: str | None
    status: c.TeamMemberStatus
    # Filled in by the service from the roles and the HRMS, which keeps the employee record.
    role_name: str | None = None
    employee_code: str | None = None
    employee_name: str | None = None
    department: str | None = None
    reports_to_name: str | None = None
    # The employee's allocation over all the projects they are active on.
    total_allocation_percent: Decimal | None = None


class TeamResponsibilityIn(RegisterIn):
    process: Req160
    area: Opt120 = None
    responsible_id: uuid.UUID
    accountable_id: uuid.UUID
    consulted_id: uuid.UUID | None = None
    informed_id: uuid.UUID | None = None
    delegation_rules: OptLong = None


class TeamResponsibilityOut(RegisterOut):
    PREFIX: ClassVar[str] = "RM"
    process: str
    area: str | None
    responsible_id: uuid.UUID
    accountable_id: uuid.UUID
    consulted_id: uuid.UUID | None
    informed_id: uuid.UUID | None
    delegation_rules: str | None
    # Filled in by the service: the role names, and whether the line is covered by people.
    responsible_name: str | None = None
    accountable_name: str | None = None
    consulted_name: str | None = None
    informed_name: str | None = None
    status: Literal["assigned", "pending"] = "pending"


# --- Summary: the cards at the top of each page and the dot beside each page ---------------------

PageStatus = Literal["not_started", "in_progress", "complete"]


class GeneralSummary(BaseModel):
    status: PageStatus
    missing: list[str]


class LandSummary(BaseModel):
    status: PageStatus
    parcels: int
    total_area_sqm: Decimal
    developable_sqm: Decimal
    owners: int
    ownership_groups: int
    landowner_share_percent: Decimal | None
    total_units: int
    landowner_units: int | None
    developer_units: int | None
    # Parcels whose owners' shares do not add up to 100%.
    unreconciled_parcels: int


class LegalSummary(BaseModel):
    status: PageStatus
    records: int
    verified: int
    under_review: int
    open_observations: int
    open_risks: int


class ApprovalsSummary(BaseModel):
    status: PageStatus
    applicable: int
    approved: int
    under_review: int
    pending: int
    percent_complete: int


class AreaSummary(BaseModel):
    status: PageStatus
    towers: int
    approved_towers: int
    floors: int
    flats: int
    land_area_sqm: Decimal
    statement_rows: int
    approved_rows: int
    residential_floors: int
    built_up_sqm: Decimal  # the floor areas of the floor configuration, added up
    floor_rows: int
    approved_floor_rows: int
    gross_plot_sqm: Decimal | None  # the proposed area of the line called "Gross plot area"
    building_approvals: int  # the building approvals the project needs
    building_approvals_approved: int


class TeamSummary(BaseModel):
    status: PageStatus
    roles: int
    required_roles: int
    filled_roles: int  # required roles with an active person
    vacant_roles: list[str]  # the names of the required roles nobody holds
    members: int
    active_members: int
    responsibilities: int
    pending_responsibilities: int  # lines whose Responsible or Accountable role is vacant
    over_allocated: int  # employees allocated above 100% across their projects


class FoundationSummary(BaseModel):
    general: GeneralSummary
    land: LandSummary
    legal: LegalSummary
    approvals: ApprovalsSummary
    area: AreaSummary
    team: TeamSummary
