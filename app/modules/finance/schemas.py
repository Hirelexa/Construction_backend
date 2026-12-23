"""Request and response models for the finance API.

Money is ``Decimal`` and serialises as a JSON string, so JavaScript never rounds it. Inputs forbid
unknown fields: a total, a status, a number or ``received_amount`` cannot be sent by a client. The
server builds every invoice from the booking, and every figure that is shown is worked out when
read.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Trigger = Literal["on_booking", "on_agreement", "on_registration", "on_date", "on_stage"]
PaymentMode = Literal["cash", "cheque", "bank_transfer", "upi", "card", "demand_draft", "home_loan"]
PaymentStatus = Literal["recorded", "bounced", "void"]
InvoiceStatus = Literal["open", "partly_paid", "paid", "overdue", "void"]
Granularity = Literal["month", "quarter"]
Name80 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Name100 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Name150 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
Name200 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Note300 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
BuyerName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]
Reference = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Money = Annotated[Decimal, Field(gt=0, le=Decimal("100000000000"), max_digits=14, decimal_places=2)]
Percent = Annotated[Decimal, Field(gt=0, le=100, max_digits=5, decimal_places=2)]
TaxPercent = Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- payment plans ----------------------------------------------------------------------------


class MilestoneIn(Strict):
    name: Name80
    percent: Percent
    trigger: Trigger
    due_in_days: Annotated[int, Field(ge=0, le=365)] = 7
    expected_on: date | None = None  # a construction stage's estimated end date


def _check_milestones(items: list[MilestoneIn]) -> None:
    if sum(m.percent for m in items) != 100:
        raise ValueError("The milestone percentages must add up to exactly 100")
    if len({m.name.lower() for m in items}) != len(items):
        raise ValueError("Milestone names must be different")


class PlanCreate(Strict):
    name: Name100
    is_default: bool = False
    tower_id: uuid.UUID | None = None  # the tower that follows this plan (its bookings pick it)
    milestones: Annotated[list[MilestoneIn], Field(min_length=1, max_length=30)]

    @model_validator(mode="after")
    def _total(self) -> Self:
        _check_milestones(self.milestones)
        return self


class PlanUpdate(Strict):
    name: Name100 | None = None
    is_default: bool | None = None
    is_active: bool | None = None
    tower_id: uuid.UUID | None = None  # null: the plan is no longer a tower's plan
    milestones: Annotated[list[MilestoneIn], Field(min_length=1, max_length=30)] | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to change")
        for name in self.model_fields_set - {"tower_id"}:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        if self.milestones is not None:
            _check_milestones(self.milestones)
        return self


class MilestoneOut(BaseModel):
    id: uuid.UUID
    seq: int
    name: str
    percent: Decimal
    trigger: Trigger
    due_in_days: int
    expected_on: date | None = None
    completed_on: date | None = None


class PlanOut(BaseModel):
    id: uuid.UUID
    name: str
    is_default: bool
    is_active: bool
    tower_id: uuid.UUID | None = None
    milestones: list[MilestoneOut]


class StageComplete(Strict):
    """A construction stage of a plan is reached: every booking on the plan is billed for it."""

    completed_on: date | None = None  # today when omitted
    tax_percent: Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)] | None = (
        None
    )


class MilestoneDate(Strict):
    seq: Annotated[int, Field(ge=1, le=30)]
    due_date: date


class ApplyPlan(Strict):
    """Apply a plan to a booking, or rewrite its schedule after a repricing."""

    # Omitted: the plan of the flat's tower, or else the project's default plan.
    plan_id: uuid.UUID | None = None
    dates: list[MilestoneDate] = Field(default_factory=list, max_length=30)


class BookingMilestoneOut(BaseModel):
    id: uuid.UUID
    seq: int
    name: str
    percent: Decimal
    amount: Decimal
    trigger: Trigger
    due_in_days: int
    due_date: date | None
    completed_at: datetime | None
    invoice_id: uuid.UUID | None = None
    expected_on: date | None = None


class MilestoneAction(Strict):
    action: Literal["complete"]
    milestone_ids: Annotated[list[uuid.UUID], Field(min_length=1, max_length=100)]
    tax_percent: TaxPercent | None = None


class ActionResult(BaseModel):
    action: str
    changed: int
    skipped: int
    skipped_items: list["Skipped"]


class Skipped(BaseModel):
    id: uuid.UUID
    reason: str


ActionResult.model_rebuild()


# --- invoices -----------------------------------------------------------------------------------


class InvoiceCreate(Strict):
    """Raise an invoice from a milestone, or an ad hoc one. The client never sends a total."""

    booking_id: uuid.UUID
    milestone_id: uuid.UUID | None = None
    amount: Money | None = None  # ad hoc only
    description: Name80 | None = None  # ad hoc only
    due_date: date | None = None
    tax_percent: TaxPercent = Decimal(0)

    @model_validator(mode="after")
    def _one_basis(self) -> Self:
        if (self.milestone_id is None) == (self.amount is None):
            raise ValueError("Give either a milestone or an amount, not both and not neither")
        if self.milestone_id is not None and self.description is not None:
            raise ValueError("A description is only for an ad hoc invoice")
        if self.amount is not None and self.due_date is None:
            raise ValueError("An ad hoc invoice needs a due date")
        return self


class InvoiceAction(Strict):
    action: Literal["void", "send_reminder"]
    invoice_ids: Annotated[list[uuid.UUID], Field(min_length=1, max_length=100)]
    reason: Reason | None = None
    channel: Literal["manual", "sms", "email", "whatsapp"] = "manual"
    note: Note300 | None = None

    @model_validator(mode="after")
    def _reason_for_void(self) -> Self:
        if self.action == "void" and self.reason is None:
            raise ValueError("A reason is required to void an invoice")
        return self


class InvoiceUpdate(Strict):
    """An Administrator's correction: only what is sent changes. A total is never sent."""

    billed_to_name: BuyerName | None = None
    billed_to_address: Annotated[
        str | None, StringConstraints(strip_whitespace=True, max_length=500)
    ] = None
    description: Name80 | None = None  # ad hoc only: else it is the milestone's name
    amount: Money | None = None  # before tax
    tax_percent: TaxPercent | None = None
    due_date: date | None = None

    @model_validator(mode="after")
    def _something(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Send at least one change")
        for field in self.model_fields_set - {"billed_to_address"}:
            if getattr(self, field) is None:
                raise ValueError(f"{field} cannot be empty")
        return self


class InvoiceRow(BaseModel):
    id: uuid.UUID
    invoice_number: str
    booking_id: uuid.UUID
    booking_number: int
    billed_to_name: str
    unit_number: str | None = None  # the flat the booking is for
    milestone_name: str | None
    issued_on: date
    due_date: date
    total_amount: Decimal
    received_amount: Decimal
    balance: Decimal
    percent_paid: Decimal
    status: InvoiceStatus


class InvoicePage(BaseModel):
    items: list[InvoiceRow]
    next_cursor: str | None


class InvoiceStats(BaseModel):
    """The four tiles. The same filters as the list, so the tiles always agree with it."""

    invoiced: Decimal
    received: Decimal
    pending: Decimal
    overdue: Decimal
    invoice_count: int
    overdue_count: int
    # Receipts (whole project, whatever the filters) not yet applied to any invoice.
    unapplied: Decimal = Decimal(0)


class TimelineEntry(BaseModel):
    allocation_id: uuid.UUID
    payment_id: uuid.UUID
    receipt_number: str
    amount: Decimal
    mode: PaymentMode
    reference: str | None
    received_on: date
    recon_state: Literal["reconciled", "match_suggested", "unmatched"]


class ReminderOut(BaseModel):
    id: uuid.UUID
    channel: str
    sent_at: datetime
    note: str | None


class InvoiceDetail(InvoiceRow):
    milestone_id: uuid.UUID | None  # None for an invoice raised by hand
    billed_to_address: str | None
    agreement_value: Decimal
    share_percent: Decimal | None
    taxable_amount: Decimal
    tax_percent: Decimal
    tax_amount: Decimal
    void_reason: str | None
    advance_available: Decimal  # paid by the buyer and not used by any invoice yet
    timeline: list[TimelineEntry]
    reminders: list[ReminderOut]


# --- payments -----------------------------------------------------------------------------------


class AllocationIn(Strict):
    invoice_id: uuid.UUID
    amount: Money


class PaymentCreate(Strict):
    booking_id: uuid.UUID
    payer_name: Name200 | None = None  # the booking's buyer when omitted
    amount: Money
    mode: PaymentMode
    reference: Reference | None = None
    instrument_date: date | None = None
    received_on: date
    drawee_bank: Name100 | None = None  # the bank a cheque or draft is drawn on
    bank_account_id: uuid.UUID | None = None
    note: Note300 | None = None
    allocations: Annotated[list[AllocationIn], Field(max_length=50)] = Field(default_factory=list)
    auto_allocate: bool = False  # apply to the oldest due invoices first

    @model_validator(mode="after")
    def _instrument(self) -> Self:
        if self.mode != "cash" and self.reference is None:
            raise ValueError("A reference (cheque number, UTR or transaction id) is required")
        if self.mode in ("cheque", "demand_draft") and self.instrument_date is None:
            raise ValueError("The date on the cheque or draft is required")
        if self.allocations and self.auto_allocate:
            raise ValueError("Give allocations or auto_allocate, not both")
        return self


class PaymentAction(Strict):
    action: Literal["allocate", "deallocate", "bounce", "void"]
    payment_id: uuid.UUID
    allocations: Annotated[list[AllocationIn], Field(max_length=50)] = Field(default_factory=list)
    auto_allocate: bool = False
    invoice_id: uuid.UUID | None = None  # deallocate: only this invoice, otherwise every one
    reason: Reason | None = None

    @model_validator(mode="after")
    def _needs(self) -> Self:
        if self.action in ("bounce", "void", "deallocate") and self.reason is None:
            raise ValueError("A reason is required")
        if self.action == "allocate" and not (self.allocations or self.auto_allocate):
            raise ValueError("Give allocations or auto_allocate")
        if self.allocations and self.auto_allocate:
            raise ValueError("Give allocations or auto_allocate, not both")
        return self


class PaymentRow(BaseModel):
    id: uuid.UUID
    receipt_number: str
    booking_id: uuid.UUID
    booking_number: int
    payer_name: str
    amount: Decimal
    allocated_amount: Decimal
    unallocated: Decimal
    mode: PaymentMode
    reference: str | None
    instrument_date: date | None
    received_on: date
    drawee_bank: str | None = None
    bank_account_id: uuid.UUID | None
    status: PaymentStatus
    status_reason: str | None
    note: str | None
    recon_state: Literal["reconciled", "match_suggested", "unmatched"]


class PaidInvoice(BaseModel):
    """What one payment paid of one invoice."""

    invoice_id: uuid.UUID
    invoice_number: str
    milestone_name: str | None
    amount: Decimal


class BookingPaymentRow(PaymentRow):
    paid: list[PaidInvoice]  # empty while the whole payment is an advance


class PaymentPage(BaseModel):
    items: list[PaymentRow]
    next_cursor: str | None


class BookingPick(BaseModel):
    """A booking in a picker: enough to choose the right buyer and flat."""

    id: uuid.UUID
    booking_number: int
    buyer_name: str
    unit_number: str
    status: str
    agreement_value: Decimal


# --- a booking's money ----------------------------------------------------------------------------


class BookingFinance(BaseModel):
    booking_id: uuid.UUID
    booking_number: int
    buyer_name: str
    status: str
    agreement_value: Decimal
    invoiced: Decimal
    received: Decimal
    pending: Decimal  # invoiced and not yet received
    overdue: Decimal
    advance: Decimal  # received and not allocated to an invoice
    milestones: list[BookingMilestoneOut]
    invoices: list[InvoiceRow]
    payments: list[BookingPaymentRow]
    settlement: "SettlementOut | None" = None


class SettlementCreate(Strict):
    forfeited_amount: Annotated[
        Decimal, Field(ge=0, le=Decimal("100000000000"), max_digits=14, decimal_places=2)
    ]
    reason: Reason


class SettlementOut(BaseModel):
    id: uuid.UUID
    booking_id: uuid.UUID
    received_amount: Decimal
    forfeited_amount: Decimal
    refund_amount: Decimal
    refunded_amount: Decimal
    reason: str
    decided_at: datetime


BookingFinance.model_rebuild()


# --- expenses, investments, heads ----------------------------------------------------------------


class HeadCreate(Strict):
    name: Name80
    kind: Literal["operating", "financing"] = "operating"


class HeadOut(BaseModel):
    id: uuid.UUID
    name: str
    kind: str
    is_system: bool
    is_active: bool


class ExpenseCreate(Strict):
    head_id: uuid.UUID | None = None  # the system refund head when settlement_id is given
    amount: Money
    expense_date: date
    payee: Name200
    reference: Reference | None = None
    note: Note300 | None = None
    bank_account_id: uuid.UUID | None = None
    settlement_id: uuid.UUID | None = None  # a refund on a cancellation settlement

    @model_validator(mode="after")
    def _head(self) -> Self:
        if (self.head_id is None) == (self.settlement_id is None):
            raise ValueError("Give a head, or a settlement for a refund")
        return self


class ExpenseRow(BaseModel):
    id: uuid.UUID
    head_id: uuid.UUID
    head_name: str
    amount: Decimal
    expense_date: date
    payee: str
    origin: str
    reference: str | None
    note: str | None
    bank_account_id: uuid.UUID | None
    voided_at: datetime | None
    void_reason: str | None
    created_by_name: str | None


class ExpensePage(BaseModel):
    items: list[ExpenseRow]
    next_cursor: str | None
    total_amount: Decimal


class InvestmentCreate(Strict):
    kind: Literal["equity", "loan"]
    source_name: Name150
    amount: Money
    invested_on: date
    interest_rate: (
        Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)] | None
    ) = None
    note: Note300 | None = None
    bank_account_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _rate(self) -> Self:
        if self.kind != "loan" and self.interest_rate is not None:
            raise ValueError("An interest rate is only for a loan")
        return self


class InvestmentRow(BaseModel):
    id: uuid.UUID
    kind: str
    source_name: str
    amount: Decimal
    invested_on: date
    interest_rate: Decimal | None
    note: str | None
    bank_account_id: uuid.UUID | None = None
    voided_at: datetime | None
    void_reason: str | None


class InvestmentPage(BaseModel):
    items: list[InvestmentRow]
    next_cursor: str | None
    total_amount: Decimal


class VoidAction(Strict):
    action: Literal["void"]
    ids: Annotated[list[uuid.UUID], Field(min_length=1, max_length=100)]
    reason: Reason


class BankAccountCreate(Strict):
    name: Name100
    bank_name: Name100
    account_last4: Annotated[str, StringConstraints(pattern=r"^[0-9]{4}$")]
    account_type: Literal["current", "escrow", "savings"]
    opening_balance: Annotated[
        Decimal,
        Field(
            ge=-Decimal("100000000000"), le=Decimal("100000000000"), max_digits=14, decimal_places=2
        ),
    ] = Decimal(0)
    opening_date: date


class BankAccountOut(BaseModel):
    id: uuid.UUID
    name: str
    bank_name: str
    account_last4: str
    account_type: str
    opening_balance: Decimal
    opening_date: date
    is_active: bool


class CompletionCreate(Strict):
    as_of: date
    percent_complete: Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)]
    note: Note300 | None = None


class CompletionOut(BaseModel):
    id: uuid.UUID
    as_of: date
    percent_complete: Decimal
    note: str | None


# --- reports --------------------------------------------------------------------------------------


class CashFlowPoint(BaseModel):
    period: str  # 2026-11 or 2026-Q3
    invested: Decimal
    inflow: Decimal
    outflow: Decimal
    net: Decimal
    cash_in_hand: Decimal  # running, from the start of the range


class HeadTotal(BaseModel):
    head: str
    amount: Decimal


class ExpectedInflow(BaseModel):
    period: str
    amount: Decimal


class CashFlowOut(BaseModel):
    date_from: date
    date_to: date  # exclusive
    granularity: Granularity
    equity: Decimal
    loans: Decimal
    invested: Decimal
    inflow: Decimal
    outflow: Decimal
    cash_in_hand: Decimal
    series: list[CashFlowPoint]
    outflow_by_head: list[HeadTotal]
    # Where the money in came from, as outflow_by_head says where it went: the milestone each
    # payment paid (summed over buyers), payments not yet applied to an invoice, and bank
    # interest. Adds up to ``inflow``.
    inflow_by_source: list[HeadTotal] = Field(default_factory=list)
    expected_inflow: list[ExpectedInflow]
    # All that is still unpaid on invoices that are not voided, whatever the dates asked for.
    open_invoices_total: Decimal


class WaterfallStep(BaseModel):
    label: str
    amount: Decimal
    kind: Literal["revenue", "income", "cost", "profit"]


class ProfitLossOut(BaseModel):
    date_from: date
    date_to: date
    revenue: Decimal
    other_income: Decimal
    interest: Decimal
    forfeited: Decimal
    costs: list[HeadTotal]
    total_costs: Decimal
    profit: Decimal
    waterfall: list[WaterfallStep]
    completion_percent: Decimal | None  # the latest recorded figure on or before the end


# --- reconciliation -------------------------------------------------------------------------------


class StatementLineOut(BaseModel):
    id: uuid.UUID
    txn_date: date
    description: str
    reference: str | None
    debit: Decimal
    credit: Decimal
    balance: Decimal | None
    state: Literal["matched", "to_review"]
    match_id: uuid.UUID | None
    matched_label: str | None
    suggestion: "SuggestionOut | None" = None


class SuggestionOut(BaseModel):
    match_id: uuid.UUID
    kind: Literal["payment", "expense", "adjustment"]
    entry_id: uuid.UUID
    label: str
    confidence: int | None


class BookItemOut(BaseModel):
    kind: Literal["payment", "expense"]
    id: uuid.UUID
    date: date
    title: str
    reference: str | None
    amount: Decimal


class ReconciliationSummary(BaseModel):
    month: date
    status: Literal["open", "closed"]
    total_lines: int
    matched_lines: int
    to_review_lines: int
    book_balance: Decimal
    bank_balance: Decimal
    uncleared_deposits: Decimal
    unpresented_payments: Decimal
    difference: Decimal
    explained: bool
    can_close: bool


class ReconciliationOut(BaseModel):
    account: BankAccountOut
    summary: ReconciliationSummary
    lines: list[StatementLineOut]
    uncleared_deposits: list[BookItemOut]
    unpresented_payments: list[BookItemOut]


class StatementReport(BaseModel):
    dry_run: bool
    ok: bool
    total_rows: int
    new_lines: int
    duplicate_lines: int
    errors: list["RowIssue"]
    statement_id: uuid.UUID | None = None


class RowIssue(BaseModel):
    row: int
    message: str


StatementReport.model_rebuild()


class ReconAction(Strict):
    action: Literal[
        "auto_match",
        "confirm",
        "reject",
        "unmatch",
        "create_receipt",
        "apply_to_invoice",
        "record_interest",
        "record_charges",
    ]
    bank_account_id: uuid.UUID | None = None  # auto_match
    month: date | None = None  # auto_match
    match_id: uuid.UUID | None = None
    line_id: uuid.UUID | None = None
    payment_id: uuid.UUID | None = None
    expense_id: uuid.UUID | None = None
    booking_id: uuid.UUID | None = None  # create_receipt
    invoice_id: uuid.UUID | None = None  # apply_to_invoice
    payer_name: Name200 | None = None
    note: Note300 | None = None

    @model_validator(mode="after")
    def _needs(self) -> Self:
        a = self.action
        if a == "auto_match" and (self.bank_account_id is None or self.month is None):
            raise ValueError("auto_match needs bank_account_id and month")
        if a in ("unmatch",) and self.match_id is None:
            raise ValueError("unmatch needs match_id")
        if (
            a in ("confirm", "reject")
            and self.match_id is None
            and (self.line_id is None or (self.payment_id is None) == (self.expense_id is None))
        ):
            raise ValueError("Give match_id, or line_id with a payment_id or an expense_id")
        if a == "create_receipt" and (self.line_id is None or self.booking_id is None):
            raise ValueError("create_receipt needs line_id and booking_id")
        if a == "apply_to_invoice" and (self.line_id is None or self.invoice_id is None):
            raise ValueError("apply_to_invoice needs line_id and invoice_id")
        if a in ("record_interest", "record_charges") and self.line_id is None:
            raise ValueError(f"{a} needs line_id")
        return self


class ReconResult(BaseModel):
    action: str
    confirmed: int = 0
    suggested: int = 0
    rejected: int = 0
    detail: str | None = None


class PeriodAction(Strict):
    action: Literal["close", "reopen"]
    bank_account_id: uuid.UUID
    month: date
    reason: Reason | None = None

    @model_validator(mode="after")
    def _reason(self) -> Self:
        if self.action == "reopen" and self.reason is None:
            raise ValueError("A reason is required to reopen a month")
        return self


class PeriodOut(BaseModel):
    bank_account_id: uuid.UUID
    month: date
    status: Literal["open", "closed"]
    closing_book_balance: Decimal | None
    closing_bank_balance: Decimal | None
    closed_at: datetime | None
    reopen_reason: str | None
