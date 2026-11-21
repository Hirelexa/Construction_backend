"""Request and response shapes for sales. Inputs forbid unknown fields and never carry a total: the
server builds every price. Outputs are explicit schemas. Buyer phone and email are returned only
to users who can view the booking."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, model_validator

MAX_BULK = 1000
# Money crosses the API as a string ("5000000.00"), never a float.
Money = Annotated[
    Decimal,
    Field(ge=0, max_digits=14, decimal_places=2),
    PlainSerializer(lambda v: f"{v:.2f}", return_type=str, when_used="json"),
]
PositiveMoney = Annotated[
    Decimal,
    Field(gt=0, max_digits=14, decimal_places=2),
    PlainSerializer(lambda v: f"{v:.2f}", return_type=str, when_used="json"),
]
OutMoney = Annotated[
    Decimal, PlainSerializer(lambda v: f"{v:.2f}", return_type=str, when_used="json")
]
Outcome = Literal["open", "won", "lost"]
BookingStatus = Literal["booked", "registered", "cancelled"]
VisitStatus = Literal["scheduled", "completed", "no_show", "cancelled"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ChargeLineIn(Strict):
    name: Annotated[str, Field(min_length=1, max_length=100)]
    amount: PositiveMoney


class ChargeLineOut(BaseModel):
    name: str
    amount: OutMoney


# --- opportunities ----------------------------------------------------------------------------


class ConvertRequest(Strict):
    owner_id: uuid.UUID | None = None
    unit_type_id: uuid.UUID | None = None
    unit_id: uuid.UUID | None = None
    expected_value: Money | None = None
    expected_close_date: date | None = None


class OpportunityUpdate(Strict):
    """Never changes stage or owner: those change only through actions."""

    version: Annotated[int, Field(ge=1)]
    expected_value: Money | None = None
    expected_close_date: date | None = None
    unit_type_id: uuid.UUID | None = None
    unit_id: uuid.UUID | None = None


class StageOut(BaseModel):
    id: uuid.UUID
    name: str
    kind: str
    sort_order: int


class OpportunityRow(BaseModel):
    id: uuid.UUID
    opportunity_number: str
    lead_id: uuid.UUID
    lead_number: str
    lead_name: str
    stage_id: uuid.UUID
    stage_name: str
    outcome: str
    owner_id: uuid.UUID | None
    owner_name: str | None
    unit_type_id: uuid.UUID | None
    unit_id: uuid.UUID | None
    unit_number: str | None
    expected_value: OutMoney | None
    expected_close_date: date | None
    created_at: datetime


class OpportunityPage(BaseModel):
    items: list[OpportunityRow]
    next_cursor: str | None


class BoardColumn(BaseModel):
    stage: StageOut
    count: int
    cards: list[OpportunityRow]


class BoardOut(BaseModel):
    columns: list[BoardColumn]


class StageHistoryOut(BaseModel):
    from_stage: str | None
    to_stage: str
    changed_by: str
    reason: str | None
    created_at: datetime


class CostSheetRow(BaseModel):
    id: uuid.UUID
    sheet_number: str
    lead_id: uuid.UUID
    unit_id: uuid.UUID
    unit_number: str
    total_amount: OutMoney
    valid_until: date | None
    created_at: datetime


class BookingRow(BaseModel):
    id: uuid.UUID
    booking_number: str
    status: str
    booked_on: date
    unit_id: uuid.UUID
    unit_number: str
    tower_name: str
    lead_id: uuid.UUID
    buyer_name: str
    sales_executive_id: uuid.UUID | None
    sales_executive_name: str | None
    agreement_value: OutMoney
    token_amount: OutMoney
    registered_on: date | None


class OpportunityDetail(OpportunityRow):
    version: int
    lost_reason: str | None
    closed_at: datetime | None
    lead_status: str
    lead_rating: str | None
    stage_history: list[StageHistoryOut]
    cost_sheets: list[CostSheetRow]
    booking: BookingRow | None


class OpportunityActionRequest(Strict):
    action: Literal["move_stage", "assign", "close_lost", "reopen"]
    opportunity_ids: Annotated[list[uuid.UUID], Field(min_length=1, max_length=MAX_BULK)]
    stage_id: uuid.UUID | None = None  # move_stage
    owner_id: uuid.UUID | None = None  # assign (null unassigns)
    reason: Annotated[str, Field(min_length=1, max_length=200)] | None = None  # close_lost

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if self.action == "move_stage" and self.stage_id is None:
            raise ValueError("stage_id is required for move_stage")
        if self.action == "close_lost" and self.reason is None:
            raise ValueError("reason is required for close_lost")
        return self


class Skipped(BaseModel):
    id: uuid.UUID
    reason: str


class ActionResult(BaseModel):
    changed: int
    skipped: list[Skipped]


class StatRow(BaseModel):
    key: str | None
    label: str | None
    count: int
    total_value: OutMoney


class StatsOut(BaseModel):
    group_by: str
    total: int
    total_value: OutMoney
    rows: list[StatRow]


# --- site visits ------------------------------------------------------------------------------


class SiteVisitCreate(Strict):
    lead_id: uuid.UUID
    unit_id: uuid.UUID | None = None
    host_id: uuid.UUID | None = None
    scheduled_at: datetime


class SiteVisitUpdate(Strict):
    """Reschedule a scheduled visit, or set its outcome (completed, no_show, cancelled)."""

    version: Annotated[int, Field(ge=1)]
    scheduled_at: datetime | None = None
    status: Literal["completed", "no_show", "cancelled"] | None = None
    outcome_note: Annotated[str, Field(max_length=500)] | None = None

    @model_validator(mode="after")
    def _one_change(self) -> Self:
        if self.scheduled_at is None and self.status is None:
            raise ValueError("send scheduled_at or status")
        if self.scheduled_at is not None and self.status is not None:
            raise ValueError("reschedule and set the outcome in separate calls")
        return self


class SiteVisitOut(BaseModel):
    id: uuid.UUID
    lead_id: uuid.UUID
    lead_name: str
    unit_id: uuid.UUID | None
    unit_number: str | None
    host_id: uuid.UUID | None
    host_name: str | None
    scheduled_at: datetime
    status: str
    completed_at: datetime | None
    outcome_note: str | None
    version: int


class SiteVisitPage(BaseModel):
    items: list[SiteVisitOut]
    next_cursor: str | None


# --- cost sheets ------------------------------------------------------------------------------


class CostSheetCreate(Strict):
    lead_id: uuid.UUID
    unit_id: uuid.UUID
    parking_slot_ids: Annotated[list[uuid.UUID], Field(max_length=10)] = []
    charge_lines: Annotated[list[ChargeLineIn], Field(max_length=30)] = []
    discount_amount: Money = Decimal(0)
    valid_until: date | None = None


class CostSheetDetail(BaseModel):
    id: uuid.UUID
    sheet_number: str
    lead_id: uuid.UUID
    lead_name: str
    unit_id: uuid.UUID
    unit_number: str
    tower_name: str
    base_price: OutMoney
    floor_rise_amount: OutMoney
    view_charge_amount: OutMoney
    parking_amount: OutMoney
    other_charges_amount: OutMoney
    discount_amount: OutMoney
    total_amount: OutMoney
    charge_lines: list[ChargeLineOut]
    valid_until: date | None
    created_at: datetime
    # The printable form, rendered from this stored sheet and never from the unit's current numbers.
    document: dict[str, Any]


class CostSheetPage(BaseModel):
    items: list[CostSheetRow]
    next_cursor: str | None


# --- bookings ---------------------------------------------------------------------------------


class BookingCreate(Strict):
    unit_id: uuid.UUID
    lead_id: uuid.UUID
    cost_sheet_id: uuid.UUID | None = None
    parking_slot_ids: Annotated[list[uuid.UUID], Field(max_length=10)] = []
    charge_lines: Annotated[list[ChargeLineIn], Field(max_length=30)] = []
    discount_amount: Money = Decimal(0)
    token_amount: Money = Decimal(0)
    sales_executive_id: uuid.UUID | None = None
    booked_on: date | None = None


class BookingEventOut(BaseModel):
    event: str
    actor_label: str
    detail: dict[str, Any]
    created_at: datetime


class BookingDetail(BookingRow):
    version: int
    project_id: uuid.UUID
    opportunity_id: uuid.UUID | None
    cost_sheet_id: uuid.UUID | None
    lead_number: str
    buyer_phone: str | None
    buyer_email: str | None
    base_price: OutMoney
    floor_rise_amount: OutMoney
    view_charge_amount: OutMoney
    parking_amount: OutMoney
    other_charges_amount: OutMoney
    discount_amount: OutMoney
    charge_lines: list[ChargeLineOut]
    cancelled_at: datetime | None
    cancel_reason: str | None
    events: list[BookingEventOut]


class BookingPage(BaseModel):
    items: list[BookingRow]
    next_cursor: str | None


class BookingActionRequest(Strict):
    action: Literal["register", "cancel", "reassign", "reprice"]
    booking_id: uuid.UUID
    version: Annotated[int, Field(ge=1)]
    registered_on: date | None = None  # register
    reason: Annotated[str, Field(min_length=1, max_length=300)] | None = None  # cancel
    sales_executive_id: uuid.UUID | None = None  # reassign
    discount_amount: Money | None = None  # reprice
    charge_lines: Annotated[list[ChargeLineIn], Field(max_length=30)] | None = None  # reprice

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if self.action == "register" and self.registered_on is None:
            raise ValueError("registered_on is required for register")
        if self.action == "cancel" and self.reason is None:
            raise ValueError("reason is required for cancel")
        if self.action == "reassign" and self.sales_executive_id is None:
            raise ValueError("sales_executive_id is required for reassign")
        if self.action == "reprice" and self.discount_amount is None and self.charge_lines is None:
            raise ValueError("send discount_amount or charge_lines for reprice")
        return self
