"""Request and response shapes for sales. Inputs forbid unknown fields and never carry a total: the
server builds every price. Outputs are explicit schemas. Buyer phone and email are returned only
to users who can view the booking."""

import json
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
    lead_name: str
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
    amount_paid: OutMoney  # the sum of the recorded payments
    registered_on: date | None
    # 'pending', 'approved' or 'rejected'. It only matters while ``status`` is 'booked': a
    # registered booking is past approval, and registering does not change this value.
    booking_approval_status: str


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

# The signature boxes of the printed booking form, in the order they are printed.
SIGNATORIES = ("applicant_1", "applicant_2", "sales", "customer_support", "finance", "management")
Signatory = Literal[
    "applicant_1", "applicant_2", "sales", "customer_support", "finance", "management"
]


class ApplicantIn(Strict):
    """One applicant of the booking form. The first is the primary buyer. Give ``customer_id`` to
    use an existing customer (nothing on it is changed); otherwise a customer is created."""

    full_name: Annotated[str, Field(min_length=1, max_length=200)]
    customer_id: uuid.UUID | None = None
    salutation: Annotated[str, Field(max_length=10)] | None = None
    relation_type: Literal["son_of", "daughter_of", "wife_of", "husband_of"] | None = None
    relative_name: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    occupation: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    date_of_birth: date | None = None
    pan: Annotated[str, Field(min_length=10, max_length=10)] | None = None
    # Only the last four digits of the Aadhaar number are ever sent or kept.
    aadhaar_last4: Annotated[str, Field(pattern=r"^[0-9]{4}$")] | None = None
    phone: Annotated[str, Field(max_length=25)] | None = None
    email: Annotated[str, Field(max_length=254)] | None = None
    address_line: Annotated[str, Field(max_length=300)] | None = None
    landmark: Annotated[str, Field(max_length=150)] | None = None
    city: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    state: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    postal_code: Annotated[str, Field(max_length=20)] | None = None

    @model_validator(mode="after")
    def _pan(self) -> Self:
        # The printed form marks PAN as mandatory. An existing customer is used as it is.
        if self.customer_id is None and self.pan is None:
            raise ValueError("PAN is mandatory for every applicant")
        return self


class ParkingIn(Strict):
    """A parking entitlement sold with the flat: its price is added to the agreement value. The
    bays themselves are allotted later through Inventory. The form sells it by basement level
    (``level``) and bay type; ``open`` and ``covered`` are the older types, kept for old clients."""

    type: Literal["side_by_side", "back_to_back", "open", "covered"]
    level: Literal["B1", "B2"] | None = None
    size: Annotated[str, Field(min_length=1, max_length=40)] | None = None  # e.g. "9 x 18 ft"
    slots: Annotated[int, Field(ge=1, le=20)] = 1
    amount: PositiveMoney

    @model_validator(mode="after")
    def _level(self) -> Self:
        if self.type in ("side_by_side", "back_to_back") and self.level is None:
            raise ValueError("Choose the basement level (B1 or B2) for the parking")
        return self


class CostIn(Strict):
    """The booking form's cost sheet. The server works out the totals: ``unit_cost`` becomes a
    discount on the unit's listed price (it can only be lowered), the parking amount and the GST
    become charge lines. The corpus fund and caution deposit are payable apart from the agreement
    value and go to the booking's details."""

    unit_cost: Money | None = None
    gst_rate: Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)] | None = None
    parking: ParkingIn | None = None
    # A parking package the project prices (B1, B1+B2 ...). The server takes the price from the
    # project's price list, so it is never sent; use this or ``parking``, not both.
    parking_option_id: uuid.UUID | None = None
    corpus_fund: Money | None = None
    caution_deposit: Money | None = None

    @model_validator(mode="after")
    def _one_kind_of_parking(self) -> Self:
        if self.parking is not None and self.parking_option_id is not None:
            raise ValueError("Choose a parking package or give the parking, not both")
        return self


class PaymentIn(Strict):
    """The booking amount, recorded as a receipt in the same transaction as the booking."""

    amount: PositiveMoney
    mode: Literal["cash", "cheque", "bank_transfer", "upi", "card", "demand_draft"]
    reference: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    instrument_date: date | None = None
    received_on: date
    drawee_bank: Annotated[str, Field(min_length=1, max_length=100)] | None = None

    @model_validator(mode="after")
    def _instrument(self) -> Self:
        if self.mode != "cash" and self.reference is None:
            raise ValueError("A reference (cheque number, UTR or transaction id) is required")
        if self.mode in ("cheque", "demand_draft") and self.instrument_date is None:
            raise ValueError("The date on the cheque or draft is required")
        return self


class TermsIn(Strict):
    accepted: bool = False  # the customer accepted the terms and conditions
    signed: bool = False  # the form is signed by the applicant(s)
    # The signature boxes ticked when the form is saved; the rest can be ticked later.
    signatures: Annotated[list[Signatory], Field(max_length=6)] = []
    notes: Annotated[str, Field(min_length=1, max_length=1000)] | None = None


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
    # The booking form's sections. All optional: a request without them behaves as it always did.
    applicants: Annotated[list[ApplicantIn], Field(max_length=4)] = []
    cost: CostIn | None = None
    payment: PaymentIn | None = None
    terms: TermsIn | None = None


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
    gst_rate: Decimal | None = None
    parking_type: str | None = None
    parking_slots: int | None = None
    terms_accepted_at: datetime | None = None
    form_signed: bool = False
    internal_notes: str | None = None
    aos_due_on: date | None = None
    parking_level: str | None = None
    parking_size: str | None = None
    signatures: dict[str, Any] = {}
    terms_snapshot: list[str] | None = None
    cancellation_charge: OutMoney | None = None
    events: list[BookingEventOut]


class BookingTermsOut(BaseModel):
    """The terms the booking form shows for a project, with the AOS rules they describe."""

    terms: list[str]
    custom: bool  # the project's own terms (false: the default terms)
    aos_days: int
    aos_share_percent: int
    cancellation_charge: OutMoney


class BookingPage(BaseModel):
    items: list[BookingRow]
    next_cursor: str | None


# --- booking drafts ----------------------------------------------------------------------------

DRAFT_MAX_BYTES = 20_000


class DraftIn(Strict):
    """An unfinished booking form. ``form`` is whatever the screen keeps (the server only stores
    it); PAN and Aadhaar numbers are removed before it is stored. Naming a unit holds it."""

    lead_id: uuid.UUID | None = None
    unit_id: uuid.UUID | None = None
    form: dict[str, Any] = {}

    @model_validator(mode="after")
    def _small(self) -> Self:
        if len(json.dumps(self.form, default=str)) > DRAFT_MAX_BYTES:
            raise ValueError("The draft is too large")
        return self


class DraftOut(BaseModel):
    lead_id: uuid.UUID | None
    unit_id: uuid.UUID | None
    form: dict[str, Any]
    # Whether the unit is still held for the person: a hold expires, and then the unit may be taken.
    unit_held: bool
    hold_expires_at: datetime | None
    updated_at: datetime


class BookingActionRequest(Strict):
    action: Literal["register", "cancel", "reassign", "reprice", "sign"]
    booking_id: uuid.UUID
    version: Annotated[int, Field(ge=1)]
    registered_on: date | None = None  # register
    reason: Annotated[str, Field(min_length=1, max_length=300)] | None = None  # cancel
    cancellation_charge: Money | None = None  # cancel: levied on the buyer, e.g. a missed AOS
    role: Signatory | None = None  # sign: the signature box
    signed: bool | None = None  # sign: tick (true) or clear (false) the box
    sales_executive_id: uuid.UUID | None = None  # reassign
    discount_amount: Money | None = None  # reprice
    charge_lines: Annotated[list[ChargeLineIn], Field(max_length=30)] | None = None  # reprice

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if self.action == "register" and self.registered_on is None:
            raise ValueError("registered_on is required for register")
        if self.action == "cancel" and self.reason is None:
            raise ValueError("reason is required for cancel")
        if self.action != "cancel" and self.cancellation_charge is not None:
            raise ValueError("cancellation_charge is only for cancel")
        if self.action == "sign" and (self.role is None or self.signed is None):
            raise ValueError("role and signed are required for sign")
        if self.action == "reassign" and self.sales_executive_id is None:
            raise ValueError("sales_executive_id is required for reassign")
        if self.action == "reprice" and self.discount_amount is None and self.charge_lines is None:
            raise ValueError("send discount_amount or charge_lines for reprice")
        return self


# --- sales targets and receivables -------------------------------------------------------------

MonthText = Annotated[str, Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")]


class TargetIn(Strict):
    """One tower's target for one month. Zero units and no price clears it."""

    tower_id: uuid.UUID
    month: MonthText
    target_units: Annotated[int, Field(ge=0, le=9999)]
    avg_price: Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)] | None = None


class TargetsSave(Strict):
    items: Annotated[list[TargetIn], Field(min_length=1, max_length=600)]


class TargetTower(BaseModel):
    id: uuid.UUID
    name: str
    flats: int


class TargetCell(BaseModel):
    tower_id: uuid.UUID
    month: str
    target_units: int
    avg_price: OutMoney | None


class TargetsOut(BaseModel):
    months: list[str]
    towers: list[TargetTower]
    cells: list[TargetCell]


class TargetReportRow(BaseModel):
    """A tower's month (or, with no tower, all towers together)."""

    tower_id: uuid.UUID | None
    month: str
    target: int  # set for the month
    target_avg_price: OutMoney | None
    carried_in: int  # not sold the month before, added to this month
    effective_target: int
    sold: int
    shortfall: int  # carried to the next month
    sale_value: OutMoney  # the agreement values of the month's bookings
    avg_price: OutMoney | None  # the flats' price per sq ft sold (before parking and GST)
    available: int  # flats not yet sold when the month starts
    not_achievable: bool  # the target is more than the flats left
    cumulative_sold: int
    cumulative_value: OutMoney


class ReceivableRow(BaseModel):
    month: str
    expected_booking: OutMoney  # booking and AOS instalments (due on booking)
    expected_work: OutMoney  # construction stages, by their (expected) completion
    expected_other: OutMoney  # agreement, registration, dates and invoices raised by hand
    expected_total: OutMoney
    received: OutMoney
    cumulative_expected: OutMoney  # everything due up to the month's end, since the start
    cumulative_received: OutMoney
    outstanding: OutMoney  # the receivable check: due so far less received so far


class TargetReport(BaseModel):
    months: list[str]
    towers: list[TargetTower]
    rows: list[TargetReportRow]
    totals: list[TargetReportRow]
    receivables: list[ReceivableRow]
    unscheduled_work: OutMoney  # stages with no expected date yet
