"""Request and response schemas for wage registers, invoices, payments and labour cost."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Money = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]
Reference = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
InvoiceNo = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
FileKey = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]

RegisterStatus = Literal["draft", "approved", "paid"]
InvoiceStatus = Literal[
    "submitted", "manpower_verified", "records_verified", "approved", "rejected", "paid"
]
PaymentMode = Literal["bank_transfer", "cheque", "cash", "upi"]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ---- wage registers -----------------------------------------------------------------------------


class WageRegisterCreate(_In):
    contractor_id: uuid.UUID
    project_id: uuid.UUID
    period_start: date
    period_end: date

    @model_validator(mode="after")
    def _period(self) -> "WageRegisterCreate":
        if self.period_end < self.period_start:
            raise ValueError("period_end cannot be before period_start")
        return self


class WageLineUpdate(_In):
    lawful_deductions: Money
    reason: Reason


class WageLineRead(_Out):
    id: uuid.UUID
    worker_id: uuid.UUID
    worker_code: str | None = None
    worker_name: str | None = None
    approved_days: Decimal
    approved_hours: Decimal
    overtime_hours: Decimal
    daily_rate: Decimal | None
    gross_wages: Decimal
    overtime_amount: Decimal
    lawful_deductions: Decimal
    net_wages: Decimal


class WageRegisterRead(_Out):
    id: uuid.UUID
    contractor_id: uuid.UUID
    project_id: uuid.UUID
    period_start: date
    period_end: date
    status: str
    approved_at: datetime | None
    worker_count: int = 0
    gross_wages: Decimal = Decimal("0")
    overtime_amount: Decimal = Decimal("0")
    lawful_deductions: Decimal = Decimal("0")
    net_wages: Decimal = Decimal("0")
    lines: list[WageLineRead] | None = None


# ---- invoices -----------------------------------------------------------------------------------


class InvoiceCreate(_In):
    invoice_no: InvoiceNo
    work_order_id: uuid.UUID
    muster_roll_ids: Annotated[list[uuid.UUID], Field(min_length=1, max_length=200)]
    tax: Money = Decimal("0")
    retention: Money = Decimal("0")
    deductions: Money = Decimal("0")
    declared_amount: Money | None = None
    documents: Annotated[list[FileKey], Field(max_length=10)] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_rolls(self) -> "InvoiceCreate":
        if len(set(self.muster_roll_ids)) != len(self.muster_roll_ids):
            raise ValueError("a muster roll can be listed once")
        return self


class InvoiceDecision(_In):
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] | None = None


class InvoiceReject(_In):
    reason: Reason


class InvoiceRead(_Out):
    id: uuid.UUID
    invoice_no: str
    contractor_id: uuid.UUID
    work_order_id: uuid.UUID
    period_start: date
    period_end: date
    amount: Decimal
    tax: Decimal
    retention: Decimal
    deductions: Decimal
    net_amount: Decimal
    status: str
    decision_note: str | None
    documents: list[str]
    created_at: datetime
    muster_roll_ids: list[uuid.UUID] = Field(default_factory=list)
    paid_amount: Decimal = Decimal("0")
    balance: Decimal = Decimal("0")


# ---- payments -----------------------------------------------------------------------------------


class PaymentCreate(_In):
    amount: Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=2)]
    mode: PaymentMode
    reference: Reference | None = None
    paid_on: date


class PaymentRead(_Out):
    id: uuid.UUID
    invoice_id: uuid.UUID
    amount: Decimal
    paid_on: date | None
    mode: str
    reference: str | None
    status: str
    created_at: datetime


# ---- reconciliation and labour cost -------------------------------------------------------------


class UninvoicedRoll(BaseModel):
    muster_roll_id: uuid.UUID
    contractor_id: uuid.UUID | None
    work_order_id: uuid.UUID | None
    work_date: date
    total_wage: Decimal | None


class InvoiceMismatch(BaseModel):
    invoice_id: uuid.UUID
    invoice_no: str
    invoice_amount: Decimal
    rolls_total: Decimal


class Reconciliation(BaseModel):
    uninvoiced_rolls: list[UninvoicedRoll]
    uninvoiced_total: Decimal
    mismatched_invoices: list[InvoiceMismatch]


class LabourCostRead(_Out):
    id: uuid.UUID
    project_id: uuid.UUID
    work_order_id: uuid.UUID
    muster_roll_id: uuid.UUID
    period: date
    regular_wages: Decimal
    overtime_wages: Decimal
    total: Decimal
    finance_ref: str | None
    posted_at: datetime | None


class LabourCostPage(BaseModel):
    items: list[LabourCostRead]
    total: int
    limit: int
    offset: int
    sum_regular: Decimal
    sum_overtime: Decimal
    sum_total: Decimal
