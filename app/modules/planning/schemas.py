"""Validated API contracts for Planning & Commercial."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, ClassVar, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    computed_field,
    model_validator,
)

Text20 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)]
Text30 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30)]
Text40 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
Text60 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
Text80 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Text120 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Text150 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
Text160 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Opt30 = Annotated[str | None, StringConstraints(strip_whitespace=True, max_length=30)]
Opt40 = Annotated[str | None, StringConstraints(strip_whitespace=True, max_length=40)]
Opt60 = Annotated[str | None, StringConstraints(strip_whitespace=True, max_length=60)]
Opt80 = Annotated[str | None, StringConstraints(strip_whitespace=True, max_length=80)]
Opt120 = Annotated[str | None, StringConstraints(strip_whitespace=True, max_length=120)]
Opt160 = Annotated[str | None, StringConstraints(strip_whitespace=True, max_length=160)]
Money = Annotated[Decimal, Field(ge=0, max_digits=16, decimal_places=2)]
Percent = Annotated[Decimal, Field(gt=0, le=100, max_digits=5, decimal_places=2)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RecordOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    created_at: datetime
    updated_at: datetime


class NumberedOut(RecordOut):
    PREFIX: ClassVar[str] = ""
    number: int

    @computed_field  # type: ignore[prop-decorator]
    @property
    def code(self) -> str:
        return f"{self.PREFIX}-{self.number:03d}"


class CostCodeIn(Strict):
    code: Text20
    name: Text120
    parent_id: uuid.UUID | None = None
    cost_type: Literal["direct", "indirect"]
    gl_account_code: Opt30 = None
    expense_head_id: uuid.UUID | None = None
    budget_category: Opt80 = None
    cost_center: Opt40 = None
    eligible_for_boq: bool = True
    eligible_for_procurement: bool = True
    description: str | None = None
    is_active: bool = True
    sort_order: Annotated[int, Field(ge=0, le=32767)] = 0


class CostCodeOut(RecordOut):
    code: str
    name: str
    parent_id: uuid.UUID | None
    parent_code: str | None = None
    cost_type: str
    gl_account_code: str | None
    expense_head_id: uuid.UUID | None
    budget_category: str | None
    cost_center: str | None
    eligible_for_boq: bool
    eligible_for_procurement: bool
    description: str | None
    is_active: bool
    sort_order: int
    mapping_status: Literal["mapped", "pending"]


class FinanceConfigurationIn(Strict):
    key: Literal[
        "currency", "financial_year", "project_cost_center", "accounting_integration", "other"
    ]
    label: Text120
    value: Text120
    scope: Literal["project", "company"]
    owner: Opt120 = None
    effective_date: date | None = None
    remarks: str | None = None
    status: Literal["draft", "under_review", "approved"] = "draft"

    @model_validator(mode="after")
    def _currency(self) -> Self:
        if self.key == "currency" and (
            len(self.value) != 3 or not self.value.isascii() or not self.value.isalpha()
        ):
            raise ValueError("Currency must be a three-letter ISO code")
        return self


class FinanceConfigurationOut(NumberedOut):
    PREFIX: ClassVar[str] = "FC"
    key: str
    label: str
    value: str
    scope: str
    owner: str | None
    effective_date: date | None
    remarks: str | None
    status: str


class WbsPackageIn(Strict):
    wbs_code: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=20, pattern=r"^[0-9]+(\.[0-9]+)*$"
        ),
    ]
    name: Text120
    parent_id: uuid.UUID | None = None
    cost_code_id: uuid.UUID | None = None
    owner: Opt120 = None
    phase: Opt40 = None
    planned_start: date | None = None
    planned_finish: date | None = None
    description: str | None = None
    sort_order: Annotated[int, Field(ge=0, le=32767)] = 0
    status: Literal["draft", "under_review", "approved"] = "draft"

    @model_validator(mode="after")
    def _dates(self) -> Self:
        if self.planned_start and self.planned_finish and self.planned_finish < self.planned_start:
            raise ValueError("Planned finish cannot be before planned start")
        return self


class WbsPackageOut(NumberedOut):
    PREFIX: ClassVar[str] = "WBS"
    wbs_code: str
    name: str
    parent_id: uuid.UUID | None
    parent_code: str | None = None
    cost_code_id: uuid.UUID | None
    cost_code: str | None = None
    owner: str | None
    phase: str | None
    planned_start: date | None
    planned_finish: date | None
    description: str | None
    sort_order: int
    status: str


class ActivityPredecessorIn(Strict):
    activity_id: uuid.UUID
    dependency_type: Literal["FS", "SS", "FF", "SF"] = "FS"
    lag_days: Annotated[int, Field(ge=-365, le=365)] = 0


class ActivityPredecessorOut(ActivityPredecessorIn):
    code: str
    name: str


class ScheduleActivityIn(Strict):
    name: Text150
    wbs_package_id: uuid.UUID
    planned_start: date
    planned_finish: date
    duration_days: Annotated[int, Field(gt=0, le=100000)]
    responsible_person: Opt120 = None
    is_milestone: bool = False
    external_predecessor: Opt120 = None
    predecessors: Annotated[list[ActivityPredecessorIn], Field(max_length=100)] = []
    sort_order: Annotated[int, Field(ge=0, le=32767)] = 0
    status: Literal["planned", "in_progress", "complete", "on_hold"] = "planned"

    @model_validator(mode="after")
    def _dates(self) -> Self:
        if self.planned_finish < self.planned_start:
            raise ValueError("Finish cannot be before start")
        if self.duration_days != (self.planned_finish - self.planned_start).days + 1:
            raise ValueError("Duration must match the inclusive calendar days between the dates")
        if len({p.activity_id for p in self.predecessors}) != len(self.predecessors):
            raise ValueError("A predecessor may only be specified once")
        return self


class ScheduleActivityOut(NumberedOut):
    PREFIX: ClassVar[str] = "ACT"
    name: str
    wbs_package_id: uuid.UUID
    wbs_code: str | None = None
    planned_start: date
    planned_finish: date
    duration_days: int
    responsible_person: str | None
    is_milestone: bool
    external_predecessor: str | None
    predecessors: list[ActivityPredecessorOut] = []
    sort_order: int
    status: str


class ScheduleMilestoneIn(Strict):
    name: Text120
    phase: Opt40 = None
    target_date: date
    owner: Opt120 = None
    acceptance_criteria: str | None = None
    linked_activity_id: uuid.UUID | None = None
    construction_milestone_id: uuid.UUID | None = None
    sort_order: Annotated[int, Field(ge=0, le=32767)] = 0
    achieved_on: date | None = None
    status: Literal["planned", "achieved", "delayed", "cancelled"] = "planned"

    @model_validator(mode="after")
    def _achieved_date(self) -> Self:
        if (self.status == "achieved") != (self.achieved_on is not None):
            raise ValueError("An achieved milestone must have an achieved date and vice versa")
        return self


class ScheduleMilestoneOut(NumberedOut):
    PREFIX: ClassVar[str] = "MS"
    name: str
    phase: str | None
    target_date: date
    owner: str | None
    acceptance_criteria: str | None
    linked_activity_id: uuid.UUID | None
    linked_activity: str | None = None
    construction_milestone_id: uuid.UUID | None
    sort_order: int
    achieved_on: date | None
    status: str


class ScheduleBaselineCreate(Strict):
    version: Text20
    status: Literal["draft"] = "draft"
    notes: str | None = None


class ScheduleBaselineOut(RecordOut):
    version: str
    status: str
    submitted_at: datetime | None
    approved_at: datetime | None
    approved_by: uuid.UUID | None
    snapshot: dict[str, Any] | None
    notes: str | None


class BudgetVersionIn(Strict):
    code: Text20
    name: Text80
    kind: Literal[
        "concept",
        "preliminary",
        "detailed",
        "approved_baseline",
        "revised",
        "forecast_at_completion",
    ]
    purpose: Opt160 = None
    declared_amount: Money | None = None
    owner: Opt120 = None
    effective_date: date | None = None
    revision_reason: str | None = None
    approver: Opt120 = None
    status: Literal["not_started", "draft", "pending", "under_review", "approved", "superseded"] = (
        "draft"
    )


class BudgetVersionOut(RecordOut):
    code: str
    name: str
    kind: str
    purpose: str | None
    declared_amount: Decimal | None
    amount: Decimal | None = None
    line_count: int = 0
    owner: str | None
    effective_date: date | None
    revision_reason: str | None
    approver: str | None
    status: str


class BudgetLineIn(Strict):
    budget_version_id: uuid.UUID
    cost_code_id: uuid.UUID
    category: Text120
    amount: Money
    basis_of_estimate: Opt160 = None
    assumptions: str | None = None
    responsible_person: Opt120 = None
    remarks: str | None = None
    sort_order: Annotated[int, Field(ge=0, le=32767)] = 0
    status: Literal["not_started", "draft", "pending", "under_review", "approved", "superseded"] = (
        "draft"
    )


class BudgetLineOut(RecordOut):
    budget_version_id: uuid.UUID
    version_code: str | None = None
    cost_code_id: uuid.UUID
    cost_code: str | None = None
    category: str
    amount: Decimal
    basis_of_estimate: str | None
    assumptions: str | None
    responsible_person: str | None
    remarks: str | None
    sort_order: int
    status: str


class FeasibilityScenarioIn(Strict):
    name: Text80
    saleable_area_sqft: Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]
    expected_rate: Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]
    estimated_cost: Money
    budget_version_id: uuid.UUID | None = None
    is_primary: bool = False
    notes: str | None = None


class FeasibilityScenarioOut(RecordOut):
    name: str
    saleable_area_sqft: Decimal
    expected_rate: Decimal
    estimated_cost: Decimal
    budget_version_id: uuid.UUID | None
    is_primary: bool
    notes: str | None
    revenue: Decimal
    profit: Decimal
    margin_percent: Decimal | None

    @model_validator(mode="before")
    @classmethod
    def _derived(cls, value: Any) -> Any:
        if isinstance(value, dict):
            area = Decimal(value.get("saleable_area_sqft", 0))
            rate = Decimal(value.get("expected_rate", 0))
            cost = Decimal(value.get("estimated_cost", 0))
        else:
            area = Decimal(value.saleable_area_sqft)
            rate = Decimal(value.expected_rate)
            cost = Decimal(value.estimated_cost)
        revenue = area * rate
        profit = revenue - cost
        margin = profit / revenue * 100 if revenue else None
        return {
            **(value if isinstance(value, dict) else {}),
            **(
                {}
                if isinstance(value, dict)
                else {
                    name: getattr(value, name)
                    for name in (
                        "id",
                        "created_at",
                        "updated_at",
                        "name",
                        "saleable_area_sqft",
                        "expected_rate",
                        "estimated_cost",
                        "budget_version_id",
                        "is_primary",
                        "notes",
                    )
                }
            ),
            "revenue": revenue,
            "profit": profit,
            "margin_percent": margin,
        }


class OwnershipAllocationIn(Strict):
    name: Text120
    owner_type: Literal["developer", "landowner", "other"]
    share_percent: Percent
    agreement_reference: Opt60 = None
    eligible_for_developer_sales: bool = False
    allocation_method: Literal["area_share", "unit_count", "revenue_share"] = "area_share"
    status: Literal["draft", "under_review", "approved"] = "draft"


class OwnershipAllocationOut(NumberedOut):
    PREFIX: ClassVar[str] = "ALLOC"
    name: str
    owner_type: str
    share_percent: Decimal
    agreement_reference: str | None
    eligible_for_developer_sales: bool
    allocation_method: str
    status: str
    unit_count: int = 0


class InventoryBatchIn(Strict):
    scope_label: Text120
    tower_ids: Annotated[list[uuid.UUID], Field(max_length=50)] = []
    floor_from: Annotated[int, Field(gt=0, le=200)] | None = None
    floor_to: Annotated[int, Field(gt=0, le=200)] | None = None
    source_baseline: Text80
    configuration_version: Opt40 = None
    baseline_version: Text20 = "V1.0"
    validation_notes: str | None = None
    status: Literal["draft", "under_review", "approved", "superseded"] = "draft"

    @model_validator(mode="after")
    def _range(self) -> Self:
        if self.floor_from and self.floor_to and self.floor_from > self.floor_to:
            raise ValueError("floor_from cannot be greater than floor_to")
        if len(set(self.tower_ids)) != len(self.tower_ids):
            raise ValueError("tower_ids must not repeat")
        return self


class InventoryBatchOut(NumberedOut):
    PREFIX: ClassVar[str] = "GEN"
    scope_label: str
    tower_ids: list[uuid.UUID]
    floor_from: int | None
    floor_to: int | None
    source_baseline: str
    configuration_version: str | None
    baseline_version: str
    unit_count: int
    pending_checks: int
    validation_result: list[dict[str, Any]]
    validated_at: datetime | None
    validation_notes: str | None
    status: str


class MortgageIn(Strict):
    purpose: Text120
    lender: Text120
    unit_ids: Annotated[list[uuid.UUID], Field(min_length=1, max_length=1000)]
    agreement_number: Opt60 = None
    mortgaged_value: Money | None = None
    mortgage_date: date | None = None
    release_date: date | None = None
    release_condition: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
    ]
    release_document: Annotated[str | None, StringConstraints(max_length=200)] = None
    approver: Opt120 = None
    investment_id: uuid.UUID | None = None
    legal_risk_id: uuid.UUID | None = None
    status: Literal["draft", "active", "release_pending", "released"] = "draft"

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.mortgage_date and self.release_date and self.release_date < self.mortgage_date:
            raise ValueError("Release date cannot be before mortgage date")
        if len(set(self.unit_ids)) != len(self.unit_ids):
            raise ValueError("unit_ids must not repeat")
        return self


class MortgageOut(NumberedOut):
    PREFIX: ClassVar[str] = "MORT"
    purpose: str
    lender: str
    agreement_number: str | None
    mortgaged_value: Decimal | None
    mortgage_date: date | None
    release_date: date | None
    release_condition: str
    release_document: str | None
    approver: str | None
    investment_id: uuid.UUID | None
    legal_risk_id: uuid.UUID | None
    status: str
    unit_ids: list[uuid.UUID] = []
    unit_count: int = 0
    unit_scope: str = ""


class MortgageReleaseIn(Strict):
    release_date: date
    release_document: Annotated[str | None, StringConstraints(max_length=200)] = None
    unit_ids: Annotated[list[uuid.UUID] | None, Field(min_length=1, max_length=1000)] = None


PageStatus = Literal["not_started", "in_progress", "complete"]


class PlanningPageSummary(BaseModel):
    status: PageStatus
    records: int
    # Integer KPI counts for the page cards; keys are documented in PLANNING_COMMERCIAL.md.
    kpis: dict[str, int] = {}


class PlanningSummary(BaseModel):
    property_inventory: PlanningPageSummary
    construction_planning: PlanningPageSummary
    feasibility_budget: PlanningPageSummary
    cost_codes_finance: PlanningPageSummary
    commercial_mortgage: PlanningPageSummary


class FeasibilityDefaults(BaseModel):
    saleable_area_sqft: Decimal
    expected_rate: Decimal
    estimated_cost: Decimal
    budget_version_id: uuid.UUID | None


class SeedResult(BaseModel):
    created: int
    skipped: int = 0
