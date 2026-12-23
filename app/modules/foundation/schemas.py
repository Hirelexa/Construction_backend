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
OptUrl = Annotated[
    Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=500, pattern=r"^https?://\S+$")
    ]
    | None,
    BeforeValidator(_blank_is_none),
]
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
    document_name: str | None  # the uploaded file, if any
    document_type: str | None
    document_size: int | None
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
    document_name: str | None  # the uploaded file, if any
    document_type: str | None
    document_size: int | None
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


class FloorGenerateIn(RegisterIn):
    tower_id: uuid.UUID


class FloorGenerateOut(BaseModel):
    """The floors a building was given from its design, and how many were already there."""

    created: int
    skipped: int
    rows: list[FloorConfigurationOut]


# --- Design & Product Planning, Technical Specifications, Unit & Opening Schedules ----------------

Opt20 = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=20)] | None,
    BeforeValidator(_blank_is_none),
]
Opt40 = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)] | None,
    BeforeValidator(_blank_is_none),
]
Opt80 = Annotated[
    Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] | None,
    BeforeValidator(_blank_is_none),
]
Req80 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Metres = Annotated[Decimal | None, Field(gt=0, le=100, max_digits=6, decimal_places=2)]


class DesignDeliverableIn(RegisterIn):
    tower_id: uuid.UUID | None = None
    name: Req120
    discipline: Req60
    revision: Opt20 = None
    consultant: Opt120 = None
    target_date: date | None = None
    actual_date: date | None = None
    drawing_reference: Opt120 = None
    document_url: OptUrl = None
    freeze_baseline: Opt40 = None
    status: c.AreaStatus = c.AreaStatus.DRAFT
    remarks: OptLong = None


class DesignDeliverableOut(RegisterOut):
    PREFIX: ClassVar[str] = "DES"
    tower_id: uuid.UUID | None
    name: str
    discipline: str
    revision: str | None
    consultant: str | None
    target_date: date | None
    actual_date: date | None
    drawing_reference: str | None
    document_url: str | None
    document_name: str | None  # the uploaded file, if any
    document_type: str | None
    document_size: int | None
    freeze_baseline: str | None
    status: c.AreaStatus
    remarks: str | None


class DeliverableRevisionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    revision: str | None
    status: c.AreaStatus
    changed_by_name: str | None
    created_at: datetime


class DesignFreezeIn(RegisterIn):
    name: Req120
    scope: Opt160 = None
    approver: Opt120 = None
    target_date: date | None = None
    revision: Opt20 = None
    impact_assessment: OptLong = None
    status: c.AreaStatus = c.AreaStatus.DRAFT


class DesignFreezeOut(RegisterOut):
    PREFIX: ClassVar[str] = "DF"
    name: str
    scope: str | None
    approver: str | None
    target_date: date | None
    revision: str | None
    impact_assessment: str | None
    status: c.AreaStatus


class SpecificationGroupIn(RegisterIn):
    name: Req120
    default_uom: Opt20 = None
    description: OptLong = None


class SpecificationGroupOut(RegisterOut):
    PREFIX: ClassVar[str] = "SG"
    name: str
    default_uom: str | None
    description: str | None


class SpecificationItemIn(RegisterIn):
    name: Req120
    spec_group: Req80
    grade_material: Opt120 = None
    revision: Opt20 = None
    standard: Opt120 = None
    approved_brands: Opt200 = None
    uom: Opt20 = None
    boq_reference: Opt60 = None
    description: OptLong = None
    inspection_criteria: OptLong = None
    status: c.AreaStatus = c.AreaStatus.DRAFT


class SpecificationItemOut(RegisterOut):
    PREFIX: ClassVar[str] = "SPC"
    name: str
    spec_group: str
    grade_material: str | None
    revision: str | None
    standard: str | None
    approved_brands: str | None
    uom: str | None
    boq_reference: str | None
    description: str | None
    inspection_criteria: str | None
    status: c.AreaStatus


class BoqMappingIn(RegisterIn):
    specification_id: uuid.UUID
    boq_reference: Req60
    material_requirement: Opt160 = None
    uom: Opt20 = None
    procurement_code: Opt60 = None
    inspection_checklist: Opt200 = None
    approved_grade: Opt80 = None
    status: c.BoqLinkStatus = c.BoqLinkStatus.PENDING


class BoqMappingOut(RegisterOut):
    PREFIX: ClassVar[str] = "BOQ"
    specification_id: uuid.UUID
    boq_reference: str
    material_requirement: str | None
    uom: str | None
    procurement_code: str | None
    inspection_checklist: str | None
    approved_grade: str | None
    status: c.BoqLinkStatus


class RoomScheduleIn(RegisterIn):
    unit_type_id: uuid.UUID
    name: Req80
    length_m: Metres = None
    width_m: Metres = None
    floor_area_sqm: Annotated[Decimal | None, Field(gt=0, max_digits=8, decimal_places=2)] = None
    wall_area_sqm: Annotated[Decimal | None, Field(gt=0, max_digits=8, decimal_places=2)] = None
    ceiling_area_sqm: Annotated[Decimal | None, Field(gt=0, max_digits=8, decimal_places=2)] = None
    floor_finish: Opt80 = None
    wall_finish: Opt80 = None
    ceiling_finish: Opt80 = None
    doors: Opt80 = None
    windows: Opt80 = None
    electrical_points: Annotated[int | None, Field(ge=0, le=200)] = None
    plumbing_fixtures: Opt120 = None
    status: c.AreaStatus = c.AreaStatus.DRAFT

    @model_validator(mode="after")
    def _area_from_size(self) -> Self:
        """A room with a length and a width but no area gets length x width."""
        if self.floor_area_sqm is None and self.length_m and self.width_m:
            self.floor_area_sqm = (self.length_m * self.width_m).quantize(Decimal("0.01"))
        return self


class RoomScheduleOut(RegisterOut):
    PREFIX: ClassVar[str] = "RM"
    unit_type_id: uuid.UUID
    name: str
    length_m: Decimal | None
    width_m: Decimal | None
    floor_area_sqm: Decimal | None
    wall_area_sqm: Decimal | None
    ceiling_area_sqm: Decimal | None
    floor_finish: str | None
    wall_finish: str | None
    ceiling_finish: str | None
    doors: str | None
    windows: str | None
    electrical_points: int | None
    plumbing_fixtures: str | None
    status: c.AreaStatus


class UnitConfigurationIn(RegisterIn):
    unit_type_id: uuid.UUID
    planned_units: Annotated[int | None, Field(ge=0, le=100000)] = None
    planned_saleable_sqft: Annotated[
        Decimal | None, Field(ge=0, max_digits=12, decimal_places=2)
    ] = None
    built_up_sqft: Annotated[Decimal | None, Field(gt=0, max_digits=10, decimal_places=2)] = None
    common_area_sqft: Annotated[Decimal | None, Field(ge=0, max_digits=10, decimal_places=2)] = None
    bathrooms: Annotated[int | None, Field(ge=0, le=20)] = None
    balconies: Annotated[int | None, Field(ge=0, le=20)] = None
    parking_entitlement: Opt60 = None
    floor_plan_reference: Opt120 = None
    specification_package: Opt60 = None
    target_segment: Opt120 = None
    accessibility: OptLong = None
    status: c.AreaStatus = c.AreaStatus.DRAFT


class UnitConfigurationOut(RegisterOut):
    PREFIX: ClassVar[str] = "UC"
    unit_type_id: uuid.UUID
    planned_units: int | None
    planned_saleable_sqft: Decimal | None
    built_up_sqft: Decimal | None
    common_area_sqft: Decimal | None
    bathrooms: int | None
    balconies: int | None
    parking_entitlement: str | None
    floor_plan_reference: str | None
    specification_package: str | None
    target_segment: str | None
    accessibility: str | None
    status: c.AreaStatus


class ProductMixRow(BaseModel):
    """One flat type: what the flats of the project hold, and what the design planned for it."""

    unit_type_id: uuid.UUID
    name: str
    bedrooms: int | None
    flats: int
    open_flats: int
    min_saleable_sqft: Decimal | None
    max_saleable_sqft: Decimal | None
    avg_saleable_sqft: Decimal | None
    total_saleable_sqft: Decimal
    avg_carpet_sqft: Decimal | None
    avg_balcony_sqft: Decimal | None
    avg_common_sqft: Decimal | None
    corner_flats: int
    ready_flats: int
    mortgaged_flats: int
    landowner_flats: int
    developer_flats: int
    planned_units: int | None
    planned_saleable_sqft: Decimal | None
    variance_units: int | None  # the flats there are, less the flats planned
    configuration_id: uuid.UUID | None
    configuration_code: str | None
    configuration_status: c.AreaStatus | None
    target_segment: str | None
    specification_package: str | None


class ProductMixOut(BaseModel):
    rows: list[ProductMixRow]
    total_flats: int
    total_open_flats: int
    total_saleable_sqft: Decimal
    total_planned_units: int | None  # null when no flat type has a plan


class SpecPackageRow(BaseModel):
    """A flat type with the specification package its configuration names."""

    unit_type_id: uuid.UUID
    name: str
    flats: int
    specification_package: str | None
    configuration_status: c.AreaStatus | None


class SpecGap(BaseModel):
    code: str
    name: str
    spec_group: str


class SpecificationCoverageOut(BaseModel):
    """What is still missing from the specifications, worked out from what is recorded."""

    groups: int
    groups_without_items: list[str]
    items: int
    items_without_mapping: int
    unmapped_items: list[SpecGap]  # the first few of them
    mappings_without_grade: int
    packages: list[SpecPackageRow]
    flats_without_package: int


class ScheduleTypeRow(BaseModel):
    unit_type_id: uuid.UUID
    name: str
    flats: int
    planned_units: int | None
    configuration_status: c.AreaStatus | None
    rooms: int
    rooms_sqft: Decimal | None
    avg_carpet_sqft: Decimal | None
    # How the rooms add up against the carpet area of the flats: there are none, no flat gives a
    # carpet area, they fit, they exceed it, or they fall far short of it.
    room_check: Literal["no_rooms", "no_carpet", "ok", "over", "short"]
    openings: int
    ready: bool  # it has rooms and openings, so its configuration can be approved


class OpeningTotal(BaseModel):
    opening_type: c.OpeningType
    kinds: int
    quantity: int


class ScheduleCheckOut(BaseModel):
    rows: list[ScheduleTypeRow]
    openings: list[OpeningTotal]
    total_openings: int
    flats_without_configuration: int


class ReadinessCheck(BaseModel):
    key: str
    label: str
    passed: bool
    detail: str


class SalesReadinessOut(BaseModel):
    """Whether the design is settled enough for the flats to be released for sale."""

    ready: bool
    checks: list[ReadinessCheck]
    #: True when the project holds the release of flats back until it is ready.
    block_release: bool = False


class DesignSettingsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    block_release: bool


class OpeningScheduleIn(RegisterIn):
    unit_type_id: uuid.UUID | None = None
    name: Req80
    opening_type: c.OpeningType
    quantity_per_unit: Annotated[int, Field(ge=1, le=50)] = 1
    width_mm: Annotated[int, Field(gt=0, le=20000)]
    height_mm: Annotated[int, Field(gt=0, le=20000)]
    material: Opt80 = None
    fire_rating: Opt40 = None
    glazing_type: Opt60 = None
    frame_specification: Opt120 = None
    hardware: Opt120 = None
    sill_height_mm: Annotated[int | None, Field(ge=0, le=5000)] = None
    drawing_reference: Opt120 = None
    applicable_room: Opt80 = None
    status: c.AreaStatus = c.AreaStatus.DRAFT


class OpeningScheduleOut(RegisterOut):
    PREFIX: ClassVar[str] = "OP"
    unit_type_id: uuid.UUID | None
    name: str
    opening_type: c.OpeningType
    quantity_per_unit: int
    width_mm: int
    height_mm: int
    material: str | None
    fire_rating: str | None
    glazing_type: str | None
    frame_specification: str | None
    hardware: str | None
    sill_height_mm: int | None
    drawing_reference: str | None
    applicable_room: str | None
    status: c.AreaStatus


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
    # Whether they can act on the approvals of their role: they need a login, and that login
    # needs access to this project to open it.
    approval_access: Literal["ready", "no_login", "no_project_access"] | None = None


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


class DesignSummary(BaseModel):
    status: PageStatus
    deliverables: int
    approved_deliverables: int
    open_deliverables: int
    streams: int  # the disciplines the deliverables belong to
    freezes: int
    approved_freezes: int
    unit_types: int  # the flat types the product mix is made of
    flats: int


class SpecificationsSummary(BaseModel):
    status: PageStatus
    groups: int
    items: int
    approved_items: int
    items_for_review: int
    mappings: int
    linked_mappings: int


class SchedulesSummary(BaseModel):
    status: PageStatus
    unit_types: int
    unit_types_with_rooms: int
    rooms: int
    approved_rooms: int
    openings: int
    approved_openings: int
    configurations: int
    approved_configurations: int
    mapped_flats: int  # flats whose flat type has an approved configuration
    flats: int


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
    design: DesignSummary
    specifications: SpecificationsSummary
    schedules: SchedulesSummary
    team: TeamSummary
