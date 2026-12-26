# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""RC5 wire models, generated offline from ``Bonsai_RC5_OpenAPI.json`` version 1.0.0-rc.5.1.

Do not edit by hand: field names, constraints, nullability and enums are the contract. Every model
refuses unknown fields. A field the contract marks optional (not required, not nullable) is left out
of a response when it is ``None``, so absent, null and zero stay distinct on the wire.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, ClassVar, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_serializer
from pydantic_core.core_schema import SerializerFunctionWrapHandler


class Rc5Model(BaseModel):
    model_config = ConfigDict(extra="forbid")
    _absent: ClassVar[frozenset[str]] = frozenset()

    @model_serializer(mode="wrap")
    def _omit_absent(self, handler: SerializerFunctionWrapHandler) -> Any:
        data = handler(self)
        if isinstance(data, dict):
            for name in self._absent:
                if data.get(name, 0) is None:
                    del data[name]
        return data


class Rc5Error(Rc5Model):
    error: Rc5Failure


class Rc5Failure(Rc5Model):
    code: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    message: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    details: list[Rc5Detail] | None
    request_id: Annotated[str, StringConstraints(min_length=1, max_length=500)]


Rc5Detail = dict[str, Any]


class Rc5Ref(Rc5Model):
    "Parent document ID and expected immutable source version. Line references require line_key."

    kind: Literal[
        "policy",
        "vendor",
        "item",
        "store",
        "requisition",
        "rfq",
        "quote",
        "award",
        "order",
        "receipt",
        "inspection",
        "return",
        "stock",
        "invoice",
        "adjustment",
        "advance",
        "payment",
        "settlement",
        "beneficiary",
    ]
    id: UUID
    version: Annotated[int, Field(ge=1)]
    line_key: UUID | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["line_key"])


class Rc5Option(Rc5Model):
    id: UUID
    label: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    code: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    version: Annotated[int, Field(ge=1)]
    active: bool


class Rc5Context(Rc5Model):
    project_id: UUID
    currency: Literal["INR"]
    timezone: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    permissions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    locked_through: date | None
    policy_id: UUID | None
    feeds: list[Rc5Feed]
    department_scope: Literal["none", "limited", "all"]
    departments: list[Rc5Department]
    can_view_automation: bool
    can_run_automation: bool


class Rc5Feed(Rc5Model):
    name: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    state: Literal["complete", "partial", "unavailable", "stale"]
    reason: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None
    updated_at: datetime | None


class Rc5Policy(Rc5Model):
    "Workflow IDs refer to existing typed workflow policies. No relaxation of maker-checker."

    effective_on: date
    quote_minimum: Annotated[int, Field(ge=1)]
    require_qc: bool
    allow_direct: bool
    allow_non_po: bool
    price_tolerance: Annotated[str, StringConstraints(pattern="^(0|1|0\\.[0-9]{1,8}|1\\.0{1,8})$")]
    quantity_tolerance: Annotated[
        str, StringConstraints(pattern="^(0|1|0\\.[0-9]{1,8}|1\\.0{1,8})$")
    ]
    min_approval: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    reminder_days: Annotated[int, Field(ge=0)]
    workflow_ids: Annotated[list[UUID], Field(min_length=1)]
    currency: Literal["INR"]


class Rc5Vendor(Rc5Model):
    "Beneficiary is an opaque approved reference, never raw banking data. Sensitive fields masked or omitted on read."

    legal_name: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    code: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    classification: Literal["manufacturer", "dealer", "service", "other"]
    contact: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    email: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    phone: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    address: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    tax_registration: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = None
    payment_days: Annotated[int, Field(ge=0)]
    beneficiary_token: UUID | None = None
    evidence: list[UUID]
    _absent: ClassVar[frozenset[str]] = frozenset(["beneficiary_token", "tax_registration"])


class Rc5Item(Rc5Model):
    code: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    name: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    kind: Literal["material", "service"]
    category_id: UUID
    unit: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    specification: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    reorder_level: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]
    inspection_required: bool
    tax_code: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["tax_code"])


class Rc5Store(Rc5Model):
    code: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    name: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    location: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    custodian_id: UUID


class Rc5Dim(Rc5Model):
    department_id: UUID
    cost_code_id: UUID
    cost_center_id: UUID
    budget_plan_id: UUID
    budget_line_key: UUID
    budget_month: Annotated[str, StringConstraints(pattern="^[0-9]{4}-(0[1-9]|1[0-2])$")]
    wbs_id: UUID | None = None
    boq_line_id: UUID | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["boq_line_id", "wbs_id"])


class Rc5Need(Rc5Model):
    key: UUID
    item_id: UUID
    quantity: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]
    estimated_rate: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,13})\\.[0-9]{4}$")]
    needed_on: date
    store_id: UUID | None = None
    dimensions: Rc5Dim
    specification: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    _absent: ClassVar[frozenset[str]] = frozenset(["store_id"])


class Rc5Requisition(Rc5Model):
    requested_on: date
    priority: Literal["normal", "urgent"]
    justification: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    lines: Annotated[list[Rc5Need], Field(min_length=1)]
    documents: list[UUID]


class Rc5Invite(Rc5Model):
    key: UUID
    need: Rc5Ref
    quantity: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]


class Rc5Rfq(Rc5Model):
    issued_on: date
    closes_at: datetime
    suppliers: Annotated[list[UUID], Field(min_length=1)]
    terms: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    lines: Annotated[list[Rc5Invite], Field(min_length=1)]
    documents: list[UUID]


class Rc5Cost(Rc5Model):
    "Net base = quantity \u00d7 unit_rate less absolute discount. Rates, basis and rounding are policy inputs."

    quantity: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]
    unit_rate: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,13})\\.[0-9]{4}$")]
    discount: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    tax_code: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = None
    tax_rate: Annotated[str, StringConstraints(pattern="^(0|1|0\\.[0-9]{1,8}|1\\.0{1,8})$")]
    freight: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    other: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    _absent: ClassVar[frozenset[str]] = frozenset(["tax_code"])


class Rc5Offer(Rc5Model):
    key: UUID
    invitation: Rc5Ref
    cost: Rc5Cost
    delivery_on: date
    warranty: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["warranty"])


class Rc5Quote(Rc5Model):
    rfq: Rc5Ref
    vendor_id: UUID
    vendor_reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    quoted_on: date
    valid_until: date
    payment_terms: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    lines: Annotated[list[Rc5Offer], Field(min_length=1)]
    documents: list[UUID]


class Rc5Comparison(Rc5Model):
    need: Rc5Ref
    quote_line: Rc5Ref
    vendor_id: UUID
    offered: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]
    landed: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    comparable_unit: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,13})\\.[0-9]{4}$")]
    delivery_on: date
    eligible: bool
    flags: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]


class Rc5Winner(Rc5Model):
    key: UUID
    offer: Rc5Ref
    quantity: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]


class Rc5Award(Rc5Model):
    rfq: Rc5Ref
    selection_reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    lines: Annotated[list[Rc5Winner], Field(min_length=1)]
    waiver_reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)] | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["waiver_reason"])


class Rc5OrderLine(Rc5Model):
    key: UUID
    need: Rc5Ref
    award_line: Rc5Ref | None = None
    item_id: UUID
    cost: Rc5Cost
    delivery_on: date
    store_id: UUID | None = None
    dimensions: Rc5Dim
    _absent: ClassVar[frozenset[str]] = frozenset(["award_line", "store_id"])


class Rc5Term(Rc5Model):
    key: UUID
    kind: Literal["advance", "delivery", "milestone", "balance"]
    due_on: date
    amount: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]


class Rc5Order(Rc5Model):
    vendor_id: UUID
    ordered_on: date
    mode: Literal["competitive", "direct"]
    justification: Annotated[str, StringConstraints(min_length=3, max_length=1000)] | None = None
    terms: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    lines: Annotated[list[Rc5OrderLine], Field(min_length=1)]
    schedule: Annotated[list[Rc5Term], Field(min_length=1)]
    documents: list[UUID]
    replaces: Rc5Ref | None = None
    amendment_reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)] | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["amendment_reason", "justification", "replaces"])


class Rc5Received(Rc5Model):
    key: UUID
    order_line: Rc5Ref
    delivered: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]
    damaged: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]
    batch: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = None
    expires_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["batch", "expires_on"])


class Rc5Receipt(Rc5Model):
    order: Rc5Ref
    kind: Literal["goods", "service"]
    store_id: UUID | None = None
    received_on: date
    delivery_reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    gate_entry: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = None
    lines: Annotated[list[Rc5Received], Field(min_length=1)]
    documents: list[UUID]
    _absent: ClassVar[frozenset[str]] = frozenset(["gate_entry", "store_id"])


class Rc5Quality(Rc5Model):
    key: UUID
    receipt_line: Rc5Ref
    accepted: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]
    rejected: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]
    reason: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["reason"])


class Rc5Inspection(Rc5Model):
    receipt: Rc5Ref
    inspected_on: date
    lines: Annotated[list[Rc5Quality], Field(min_length=1)]
    documents: list[UUID]


class Rc5SentBack(Rc5Model):
    key: UUID
    receipt_line: Rc5Ref
    from_bucket: Literal["accepted", "rejected"]
    quantity: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]
    invoice_line: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["invoice_line"])


class Rc5Return(Rc5Model):
    vendor_id: UUID
    on: date
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    resolution: Literal["replace", "credit"]
    lines: Annotated[list[Rc5SentBack], Field(min_length=1)]
    documents: list[UUID]


class Rc5StockLine(Rc5Model):
    key: UUID
    item_id: UUID
    quantity: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]
    receipt_line: Rc5Ref | None = None
    unit_cost: (
        Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,13})\\.[0-9]{4}$")] | None
    ) = None
    dimensions: Rc5Dim | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["dimensions", "receipt_line", "unit_cost"])


class Rc5Stock(Rc5Model):
    kind: Literal["opening", "issue", "transfer", "site_return", "adjust_in", "adjust_out"]
    on: date
    store_id: UUID
    destination_id: UUID | None = None
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    lines: Annotated[list[Rc5StockLine], Field(min_length=1)]
    documents: list[UUID]
    _absent: ClassVar[frozenset[str]] = frozenset(["destination_id"])


class Rc5Balance(Rc5Model):
    store_id: UUID
    item_id: UUID
    unit: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    accepted: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]
    quarantine: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]
    rejected: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]
    reserved: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]
    available: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]
    reorder_level: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]


class Rc5Movement(Rc5Model):
    id: UUID
    on: date
    item_id: UUID
    store_id: UUID
    source: Rc5Ref
    direction: Literal["in", "out"]
    bucket: Literal["accepted", "quarantine", "rejected"]
    quantity: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]


class Rc5BillLine(Rc5Model):
    key: UUID
    item_id: UUID
    order_line: Rc5Ref | None = None
    accepted_lines: list[Rc5Ref]
    cost: Rc5Cost
    dimensions: Rc5Dim
    _absent: ClassVar[frozenset[str]] = frozenset(["order_line"])


class Rc5Invoice(Rc5Model):
    vendor_id: UUID
    invoice_no: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    invoice_on: date
    received_on: date
    due_on: date
    mode: Literal["po", "non_po"]
    exception_reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)] | None = None
    lines: Annotated[list[Rc5BillLine], Field(min_length=1)]
    retention: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    retention_due: date | None = None
    withholding: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    withholding_code: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = None
    advance_offsets: list[Rc5Offset]
    declared_gross: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    documents: Annotated[list[UUID], Field(min_length=1)]
    _absent: ClassVar[frozenset[str]] = frozenset(
        ["exception_reason", "retention_due", "withholding_code"]
    )


class Rc5Offset(Rc5Model):
    advance: Rc5Ref
    amount: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]


class Rc5Variance(Rc5Model):
    code: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    severity: Literal["block", "review"]
    line_key: UUID | None = None
    expected: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = None
    observed: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = None
    message: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    _absent: ClassVar[frozenset[str]] = frozenset(["expected", "line_key", "observed"])


class Rc5MatchLine(Rc5Model):
    invoice_line: UUID
    ordered: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")] | None
    accepted: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")] | None
    already_billed: (
        Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")] | None
    )
    requested: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,11})\\.[0-9]{3}$")]
    allowed_rate: (
        Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,13})\\.[0-9]{4}$")] | None
    )
    requested_rate: Annotated[str, StringConstraints(pattern="^(0|[1-9][0-9]{0,13})\\.[0-9]{4}$")]
    flags: list[Rc5Variance]


class Rc5Match(Rc5Model):
    invoice: Rc5Ref
    result: Literal["pass", "review", "blocked"]
    lines: list[Rc5MatchLine]
    issues: list[Rc5Variance]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]
    expires_at: datetime


class Rc5Adjustment(Rc5Model):
    "Supplier credit reduces AP, debit increases. Remittance records external evidence only."

    kind: Literal["credit", "debit", "retention_release", "withholding_remittance"]
    invoice: Rc5Ref
    invoice_line: Rc5Ref | None = None
    return_ref: Rc5Ref | None = None
    external_ref: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    on: date
    amount: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    documents: list[UUID]
    _absent: ClassVar[frozenset[str]] = frozenset(["invoice_line", "return_ref"])


class Rc5Advance(Rc5Model):
    order: Rc5Ref
    term_key: UUID
    amount: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    due_on: date
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    documents: list[UUID]


class Rc5PayLine(Rc5Model):
    "Target a posted invoice, approved advance or release/debit adjustment."

    key: UUID
    payable: Rc5Ref
    amount: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    expected_open: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]


class Rc5Payment(Rc5Model):
    vendor_id: UUID
    account_id: UUID
    beneficiary_token: UUID
    scheduled_on: date
    mode: Literal["transfer", "cheque", "other"]
    lines: Annotated[list[Rc5PayLine], Field(min_length=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]


class Rc5Paid(Rc5Model):
    payment_line_id: UUID
    amount: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]


class Rc5Settlement(Rc5Model):
    "Records an existing external payment. Bank match owns clearance."

    payment: Rc5Ref
    paid_on: date
    bank_reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    lines: Annotated[list[Rc5Paid], Field(min_length=1)]
    documents: Annotated[list[UUID], Field(min_length=1)]


class Rc5Amounts(Rc5Model):
    base: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    tax: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    charges: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    gross: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    retention: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    withheld: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    advance_used: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    net: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    committed: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    consumed: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    cleared: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    open: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]


class Rc5Impact(Rc5Model):
    line_key: UUID
    budget_available: (
        Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")] | None
    )
    proposed: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    resulting_available: (
        Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")] | None
    )
    warnings: list[Rc5Variance]


class Rc5Preview(Rc5Model):
    "Server calculates amounts and binds normalized input, current source versions, grants and policy to a short-lived digest."

    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]
    expires_at: datetime
    amounts: Rc5Amounts | None
    impact: list[Rc5Impact]
    issues: list[Rc5Variance]
    authority_changes: list[Rc5BudgetSlice]


class Rc5Summary(Rc5Model):
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    kind: Literal[
        "policy",
        "vendor",
        "item",
        "store",
        "requisition",
        "rfq",
        "quote",
        "award",
        "order",
        "receipt",
        "inspection",
        "return",
        "stock",
        "invoice",
        "adjustment",
        "advance",
        "payment",
        "settlement",
        "beneficiary",
    ]
    id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    label: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    event_on: date
    vendor_id: UUID | None
    amount: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")] | None
    open: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")] | None
    due_on: date | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]


class Rc5Dashboard(Rc5Model):
    as_of: date
    requested: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    committed: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    received_unbilled: Annotated[
        str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")
    ]
    overdue: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    outstanding: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    advances: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    retention: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    pending_approvals: Annotated[int, Field(ge=0)]
    exceptions: Annotated[int, Field(ge=0)]
    feeds: list[Rc5Feed]


class Rc5OpenItem(Rc5Model):
    source: Rc5Ref
    vendor_id: UUID
    due_on: date
    bucket: Literal["current", "d1_30", "d31_60", "d61_90", "d91_plus"]
    gross: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    adjusted: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    reserved: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    recorded: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    cleared: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    payable_now: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    outstanding: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    disputed: bool


class Rc5StatementLine(Rc5Model):
    source: Rc5Ref
    on: date
    memo: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    increase: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    decrease: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    running: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]


class Rc5Statement(Rc5Model):
    vendor_id: UUID
    opening: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    closing: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    unused_advance: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    retained: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    entries: list[Rc5StatementLine]


class Rc5Metric(Rc5Model):
    vendor_id: UUID
    orders: Annotated[int, Field(ge=0)]
    on_time_rate: (
        Annotated[str, StringConstraints(pattern="^(0|1|0\\.[0-9]{1,8}|1\\.0{1,8})$")] | None
    )
    rejection_rate: (
        Annotated[str, StringConstraints(pattern="^(0|1|0\\.[0-9]{1,8}|1\\.0{1,8})$")] | None
    )
    ordered: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    overdue: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    sample_size: Annotated[int, Field(ge=0)]


class Rc5Approval(Rc5Model):
    id: UUID
    subject: Rc5Ref
    requested_by: UUID
    assigned_to: UUID | None
    level: Annotated[int, Field(ge=1)]
    due_at: datetime | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    subject_version: Annotated[int, Field(ge=1)]


class Rc5Issue(Rc5Model):
    id: UUID
    version: Annotated[int, Field(ge=1)]
    subject: Rc5Ref
    code: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    blocking: bool
    detail: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    owner_id: UUID | None
    status: Literal["open", "assigned", "resolved"]
    reason: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None


class Rc5Fix(Rc5Model):
    expected_version: Annotated[int, Field(ge=1)]
    action: Literal["assign", "resolve", "reopen"]
    owner_id: UUID | None = None
    correction: Rc5Ref | None = None
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    _absent: ClassVar[frozenset[str]] = frozenset(["correction", "owner_id"])


class Rc5Audit(Rc5Model):
    id: UUID
    subject: Rc5Ref
    actor_id: UUID
    action: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    at: datetime
    reason: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    request_id: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    changes: list[Rc5Diff]


class Rc5Diff(Rc5Model):
    field: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    before: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None
    after: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None


class Rc5Trace(Rc5Model):
    source: Rc5Ref
    obligation_key: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    budget_line_key: UUID | None
    planned: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    committed: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    consumed: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    unbilled: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    payable: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    recorded: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    cleared: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    cash_id: UUID | None
    match_id: UUID | None
    expected_on: date | None
    links: list[Rc5Ref]
    department_id: UUID | None
    forecast_id: UUID | None
    forecast_stale: bool | None
    future_cash: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    bank_history_available: bool
    matches: list[Rc5BankLink]


class Rc5Evidence(Rc5Model):
    id: UUID
    name: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    purpose: Literal[
        "vendor", "quote", "order", "receipt", "inspection", "invoice", "payment", "other"
    ]
    scan: Literal["pending", "clean", "rejected", "failed"]
    uploaded_at: datetime


class Rc5Report(Rc5Model):
    kind: Literal[
        "orders",
        "receipts",
        "stock",
        "invoices",
        "ageing",
        "statement",
        "retention",
        "withholding",
        "payments",
        "exceptions",
        "audit",
        "commitments",
        "supplier_performance",
        "order_pdf",
        "rfq_pdf",
    ]
    start: date
    end: date
    vendor_id: UUID | None = None
    subject: Rc5Ref | None = None
    format: Literal["csv", "xlsx", "pdf"]
    _absent: ClassVar[frozenset[str]] = frozenset(["subject", "vendor_id"])


class Rc5Task(Rc5Model):
    id: UUID
    state: Literal["queued", "running", "failed", "completed"]
    document_id: UUID | None
    failure: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None
    scope_recorded: bool
    departments: list[Rc5Department]
    all_departments: bool
    generated_at: datetime | None
    expires_at: datetime | None
    download_allowed: bool
    denial_reason: str | None


class Rc5OptionPage(Rc5Model):
    items: list[Rc5Option]
    next_cursor: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None


class Rc5SummaryPage(Rc5Model):
    items: list[Rc5Summary]
    next_cursor: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None


class Rc5PolicyRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Policy
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None


class Rc5PolicyCheck(Rc5Model):
    data: Rc5Policy
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5PolicyCreate(Rc5Model):
    data: Rc5Policy
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5PolicyEdit(Rc5Model):
    data: Rc5Policy
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5PolicyAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal["submit", "return", "reject", "approve", "cancel", "activate", "suspend"]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5VendorRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Vendor
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None


class Rc5VendorCheck(Rc5Model):
    data: Rc5Vendor
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5VendorCreate(Rc5Model):
    data: Rc5Vendor
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5VendorEdit(Rc5Model):
    data: Rc5Vendor
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5VendorAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal["submit", "return", "reject", "approve", "cancel", "activate", "suspend"]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5ItemRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Item
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None


class Rc5ItemCheck(Rc5Model):
    data: Rc5Item
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5ItemCreate(Rc5Model):
    data: Rc5Item
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5ItemEdit(Rc5Model):
    data: Rc5Item
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5ItemAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal["submit", "return", "reject", "approve", "cancel", "activate", "suspend"]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5StoreRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Store
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None


class Rc5StoreCheck(Rc5Model):
    data: Rc5Store
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5StoreCreate(Rc5Model):
    data: Rc5Store
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5StoreEdit(Rc5Model):
    data: Rc5Store
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5StoreAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal["submit", "return", "reject", "approve", "cancel", "activate", "suspend"]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5RequisitionRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Requisition
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None


class Rc5RequisitionCheck(Rc5Model):
    data: Rc5Requisition
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5RequisitionCreate(Rc5Model):
    data: Rc5Requisition
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5RequisitionEdit(Rc5Model):
    data: Rc5Requisition
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5RequisitionAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal["submit", "return", "reject", "approve", "cancel", "close"]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5RfqRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Rfq
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None


class Rc5RfqCheck(Rc5Model):
    data: Rc5Rfq
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5RfqCreate(Rc5Model):
    data: Rc5Rfq
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5RfqEdit(Rc5Model):
    data: Rc5Rfq
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5RfqAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal["submit", "return", "reject", "approve", "cancel", "issue", "close"]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5QuoteRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Quote
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None


class Rc5QuoteCheck(Rc5Model):
    data: Rc5Quote
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5QuoteCreate(Rc5Model):
    data: Rc5Quote
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5QuoteEdit(Rc5Model):
    data: Rc5Quote
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5QuoteAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal["submit", "return", "reject", "approve", "cancel", "withdraw"]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5AwardRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Award
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None


class Rc5AwardCheck(Rc5Model):
    data: Rc5Award
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5AwardCreate(Rc5Model):
    data: Rc5Award
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5AwardEdit(Rc5Model):
    data: Rc5Award
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5AwardAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal["submit", "return", "reject", "approve", "cancel"]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5OrderRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Order
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None


class Rc5OrderCheck(Rc5Model):
    data: Rc5Order
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5OrderCreate(Rc5Model):
    data: Rc5Order
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5OrderEdit(Rc5Model):
    data: Rc5Order
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5OrderAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal[
        "submit", "return", "reject", "approve", "cancel", "issue", "close", "request_cancel"
    ]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5ReceiptRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Receipt
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None


class Rc5ReceiptCheck(Rc5Model):
    data: Rc5Receipt
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5ReceiptCreate(Rc5Model):
    data: Rc5Receipt
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5ReceiptEdit(Rc5Model):
    data: Rc5Receipt
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5ReceiptAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal[
        "submit", "return", "reject", "approve", "cancel", "post", "reverse", "request_reversal"
    ]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5InspectionRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Inspection
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None


class Rc5InspectionCheck(Rc5Model):
    data: Rc5Inspection
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5InspectionCreate(Rc5Model):
    data: Rc5Inspection
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5InspectionEdit(Rc5Model):
    data: Rc5Inspection
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5InspectionAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal[
        "submit", "return", "reject", "approve", "cancel", "post", "reverse", "request_reversal"
    ]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5ReturnRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Return
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None


class Rc5ReturnCheck(Rc5Model):
    data: Rc5Return
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5ReturnCreate(Rc5Model):
    data: Rc5Return
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5ReturnEdit(Rc5Model):
    data: Rc5Return
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5ReturnAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal[
        "submit", "return", "reject", "approve", "cancel", "post", "reverse", "request_reversal"
    ]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5StockRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Stock
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None


class Rc5StockCheck(Rc5Model):
    data: Rc5Stock
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5StockCreate(Rc5Model):
    data: Rc5Stock
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5StockEdit(Rc5Model):
    data: Rc5Stock
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5StockAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal[
        "submit", "return", "reject", "approve", "cancel", "post", "reverse", "request_reversal"
    ]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5InvoiceRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Invoice
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None


class Rc5InvoiceCheck(Rc5Model):
    data: Rc5Invoice
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5InvoiceCreate(Rc5Model):
    data: Rc5Invoice
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5InvoiceEdit(Rc5Model):
    data: Rc5Invoice
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5InvoiceAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal[
        "submit",
        "return",
        "reject",
        "approve",
        "cancel",
        "post",
        "reverse",
        "dispute",
        "resolve",
        "request_reversal",
    ]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5AdjustmentRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Adjustment
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None


class Rc5AdjustmentCheck(Rc5Model):
    data: Rc5Adjustment
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5AdjustmentCreate(Rc5Model):
    data: Rc5Adjustment
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5AdjustmentEdit(Rc5Model):
    data: Rc5Adjustment
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5AdjustmentAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal[
        "submit", "return", "reject", "approve", "cancel", "post", "reverse", "request_reversal"
    ]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5AdvanceRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Advance
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None


class Rc5AdvanceCheck(Rc5Model):
    data: Rc5Advance
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5AdvanceCreate(Rc5Model):
    data: Rc5Advance
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5AdvanceEdit(Rc5Model):
    data: Rc5Advance
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5AdvanceAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal["submit", "return", "reject", "approve", "cancel", "request_cancel"]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5PaymentRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Payment
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None


class Rc5PaymentCheck(Rc5Model):
    data: Rc5Payment
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5PaymentCreate(Rc5Model):
    data: Rc5Payment
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5PaymentEdit(Rc5Model):
    data: Rc5Payment
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5PaymentAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal["submit", "return", "reject", "approve", "cancel", "schedule", "request_cancel"]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5SettlementRecord(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    reference: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    data: Rc5Settlement
    created_by: UUID
    updated_at: datetime
    amounts: Rc5Amounts | None
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]
    issues: list[Rc5Variance]
    previous_id: UUID | None
    cash_ids: list[UUID]
    bank_history_available: bool
    matches: list[Rc5BankLink]


class Rc5SettlementCheck(Rc5Model):
    data: Rc5Settlement
    existing: Rc5Ref | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["existing"])


class Rc5SettlementCreate(Rc5Model):
    data: Rc5Settlement
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5SettlementEdit(Rc5Model):
    data: Rc5Settlement
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Rc5SettlementAction(Rc5Model):
    "For reviewer decisions require approval_id. Invoice posting requires current match_digest. Reversals require effective_on and compensating review."

    expected_version: Annotated[int, Field(ge=1)]
    action: Literal[
        "submit", "return", "reject", "approve", "cancel", "post", "reverse", "request_reversal"
    ]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    match_digest: Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")] | None = None
    effective_on: date | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "effective_on", "match_digest"])


class Rc5ComparisonPage(Rc5Model):
    items: list[Rc5Comparison]
    next_cursor: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None


class Rc5BalancePage(Rc5Model):
    items: list[Rc5Balance]
    next_cursor: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None


class Rc5MovementPage(Rc5Model):
    items: list[Rc5Movement]
    next_cursor: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None


class Rc5OpenItemPage(Rc5Model):
    items: list[Rc5OpenItem]
    next_cursor: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None


class Rc5MetricPage(Rc5Model):
    items: list[Rc5Metric]
    next_cursor: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None


class Rc5ApprovalPage(Rc5Model):
    items: list[Rc5Approval]
    next_cursor: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None


class Rc5IssuePage(Rc5Model):
    items: list[Rc5Issue]
    next_cursor: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None


class Rc5AuditPage(Rc5Model):
    items: list[Rc5Audit]
    next_cursor: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None


class Rc5TracePage(Rc5Model):
    items: list[Rc5Trace]
    next_cursor: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None


class Rc5Upload(Rc5Model):
    purpose: Literal[
        "vendor", "quote", "order", "receipt", "inspection", "invoice", "payment", "other"
    ]
    file: bytes


class Rc5BeneficiaryInput(Rc5Model):
    vendor_id: UUID
    holder: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    bank_name: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    routing_code: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    account_number: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    proof_id: UUID
    replaces_id: UUID | None = None
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    _absent: ClassVar[frozenset[str]] = frozenset(["replaces_id"])


class Rc5Beneficiary(Rc5Model):
    id: UUID
    project_id: UUID
    version: Annotated[int, Field(ge=1)]
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "rejected",
        "approved",
        "active",
        "suspended",
        "issued",
        "partial",
        "fulfilled",
        "expired",
        "closed",
        "held",
        "posted",
        "disputed",
        "scheduled",
        "recorded",
        "cleared",
        "cancelled",
        "reversed",
        "superseded",
    ]
    approval_id: UUID | None
    vendor_id: UUID
    masked_account: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    bank_name: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    holder: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    proof_id: UUID
    verified: bool
    actions: list[Annotated[str, StringConstraints(min_length=1, max_length=500)]]


class Rc5BeneficiaryAction(Rc5Model):
    expected_version: Annotated[int, Field(ge=1)]
    action: Literal["submit", "verify", "approve", "reject", "suspend"]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    approval_id: UUID | None = None
    verification_evidence_id: UUID | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["approval_id", "verification_evidence_id"])


class Rc5Hold(Rc5Model):
    expected_version: Annotated[int, Field(ge=1)]
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]
    action: Literal["hold", "release"]
    evidence_id: UUID | None = None
    _absent: ClassVar[frozenset[str]] = frozenset(["evidence_id"])


class Rc5Register(Rc5Model):
    kind: Literal["category", "unit", "tax_code"]
    code: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    label: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    external_reference: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = (
        None
    )
    rate: Annotated[str, StringConstraints(pattern="^(0|1|0\\.[0-9]{1,8}|1\\.0{1,8})$")] | None = (
        None
    )
    _absent: ClassVar[frozenset[str]] = frozenset(["external_reference", "rate"])


class Rc5RegisterRow(Rc5Model):
    id: UUID
    version: Annotated[int, Field(ge=1)]
    data: Rc5Register
    active: bool


class Rc5RegisterUpdate(Rc5Model):
    expected_version: Annotated[int, Field(ge=1)]
    data: Rc5Register
    active: bool
    reason: Annotated[str, StringConstraints(min_length=3, max_length=1000)]


class Rc5RegisterRowPage(Rc5Model):
    items: list[Rc5RegisterRow]
    next_cursor: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None


class Rc5Department(Rc5Model):
    id: UUID
    label: str


class Rc5BankLink(Rc5Model):
    id: UUID
    cash_id: UUID
    amount: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    state: Literal["pending", "active", "reversed", "reversal", "rejected"]
    bank_reference: str | None
    bank_date: date | None
    approval_id: UUID | None
    reverses_id: UUID | None
    created_at: datetime
    created_by: UUID | None
    submitted_by: UUID | None


class Rc5BudgetSlice(Rc5Model):
    department_id: UUID
    budget_line_key: UUID
    available_before: Annotated[
        str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")
    ]
    earmark_delta: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]
    commitment_delta: Annotated[
        str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")
    ]
    consumption_delta: Annotated[
        str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")
    ]
    available_after: Annotated[
        str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")
    ]
    cash_delta: Annotated[str, StringConstraints(pattern="^-?(0|[1-9][0-9]{0,15})\\.[0-9]{2}$")]


Rc5Error.model_rebuild()
Rc5Failure.model_rebuild()
Rc5Ref.model_rebuild()
Rc5Option.model_rebuild()
Rc5Context.model_rebuild()
Rc5Feed.model_rebuild()
Rc5Policy.model_rebuild()
Rc5Vendor.model_rebuild()
Rc5Item.model_rebuild()
Rc5Store.model_rebuild()
Rc5Dim.model_rebuild()
Rc5Need.model_rebuild()
Rc5Requisition.model_rebuild()
Rc5Invite.model_rebuild()
Rc5Rfq.model_rebuild()
Rc5Cost.model_rebuild()
Rc5Offer.model_rebuild()
Rc5Quote.model_rebuild()
Rc5Comparison.model_rebuild()
Rc5Winner.model_rebuild()
Rc5Award.model_rebuild()
Rc5OrderLine.model_rebuild()
Rc5Term.model_rebuild()
Rc5Order.model_rebuild()
Rc5Received.model_rebuild()
Rc5Receipt.model_rebuild()
Rc5Quality.model_rebuild()
Rc5Inspection.model_rebuild()
Rc5SentBack.model_rebuild()
Rc5Return.model_rebuild()
Rc5StockLine.model_rebuild()
Rc5Stock.model_rebuild()
Rc5Balance.model_rebuild()
Rc5Movement.model_rebuild()
Rc5BillLine.model_rebuild()
Rc5Invoice.model_rebuild()
Rc5Offset.model_rebuild()
Rc5Variance.model_rebuild()
Rc5MatchLine.model_rebuild()
Rc5Match.model_rebuild()
Rc5Adjustment.model_rebuild()
Rc5Advance.model_rebuild()
Rc5PayLine.model_rebuild()
Rc5Payment.model_rebuild()
Rc5Paid.model_rebuild()
Rc5Settlement.model_rebuild()
Rc5Amounts.model_rebuild()
Rc5Impact.model_rebuild()
Rc5Preview.model_rebuild()
Rc5Summary.model_rebuild()
Rc5Dashboard.model_rebuild()
Rc5OpenItem.model_rebuild()
Rc5StatementLine.model_rebuild()
Rc5Statement.model_rebuild()
Rc5Metric.model_rebuild()
Rc5Approval.model_rebuild()
Rc5Issue.model_rebuild()
Rc5Fix.model_rebuild()
Rc5Audit.model_rebuild()
Rc5Diff.model_rebuild()
Rc5Trace.model_rebuild()
Rc5Evidence.model_rebuild()
Rc5Report.model_rebuild()
Rc5Task.model_rebuild()
Rc5OptionPage.model_rebuild()
Rc5SummaryPage.model_rebuild()
Rc5PolicyRecord.model_rebuild()
Rc5PolicyCheck.model_rebuild()
Rc5PolicyCreate.model_rebuild()
Rc5PolicyEdit.model_rebuild()
Rc5PolicyAction.model_rebuild()
Rc5VendorRecord.model_rebuild()
Rc5VendorCheck.model_rebuild()
Rc5VendorCreate.model_rebuild()
Rc5VendorEdit.model_rebuild()
Rc5VendorAction.model_rebuild()
Rc5ItemRecord.model_rebuild()
Rc5ItemCheck.model_rebuild()
Rc5ItemCreate.model_rebuild()
Rc5ItemEdit.model_rebuild()
Rc5ItemAction.model_rebuild()
Rc5StoreRecord.model_rebuild()
Rc5StoreCheck.model_rebuild()
Rc5StoreCreate.model_rebuild()
Rc5StoreEdit.model_rebuild()
Rc5StoreAction.model_rebuild()
Rc5RequisitionRecord.model_rebuild()
Rc5RequisitionCheck.model_rebuild()
Rc5RequisitionCreate.model_rebuild()
Rc5RequisitionEdit.model_rebuild()
Rc5RequisitionAction.model_rebuild()
Rc5RfqRecord.model_rebuild()
Rc5RfqCheck.model_rebuild()
Rc5RfqCreate.model_rebuild()
Rc5RfqEdit.model_rebuild()
Rc5RfqAction.model_rebuild()
Rc5QuoteRecord.model_rebuild()
Rc5QuoteCheck.model_rebuild()
Rc5QuoteCreate.model_rebuild()
Rc5QuoteEdit.model_rebuild()
Rc5QuoteAction.model_rebuild()
Rc5AwardRecord.model_rebuild()
Rc5AwardCheck.model_rebuild()
Rc5AwardCreate.model_rebuild()
Rc5AwardEdit.model_rebuild()
Rc5AwardAction.model_rebuild()
Rc5OrderRecord.model_rebuild()
Rc5OrderCheck.model_rebuild()
Rc5OrderCreate.model_rebuild()
Rc5OrderEdit.model_rebuild()
Rc5OrderAction.model_rebuild()
Rc5ReceiptRecord.model_rebuild()
Rc5ReceiptCheck.model_rebuild()
Rc5ReceiptCreate.model_rebuild()
Rc5ReceiptEdit.model_rebuild()
Rc5ReceiptAction.model_rebuild()
Rc5InspectionRecord.model_rebuild()
Rc5InspectionCheck.model_rebuild()
Rc5InspectionCreate.model_rebuild()
Rc5InspectionEdit.model_rebuild()
Rc5InspectionAction.model_rebuild()
Rc5ReturnRecord.model_rebuild()
Rc5ReturnCheck.model_rebuild()
Rc5ReturnCreate.model_rebuild()
Rc5ReturnEdit.model_rebuild()
Rc5ReturnAction.model_rebuild()
Rc5StockRecord.model_rebuild()
Rc5StockCheck.model_rebuild()
Rc5StockCreate.model_rebuild()
Rc5StockEdit.model_rebuild()
Rc5StockAction.model_rebuild()
Rc5InvoiceRecord.model_rebuild()
Rc5InvoiceCheck.model_rebuild()
Rc5InvoiceCreate.model_rebuild()
Rc5InvoiceEdit.model_rebuild()
Rc5InvoiceAction.model_rebuild()
Rc5AdjustmentRecord.model_rebuild()
Rc5AdjustmentCheck.model_rebuild()
Rc5AdjustmentCreate.model_rebuild()
Rc5AdjustmentEdit.model_rebuild()
Rc5AdjustmentAction.model_rebuild()
Rc5AdvanceRecord.model_rebuild()
Rc5AdvanceCheck.model_rebuild()
Rc5AdvanceCreate.model_rebuild()
Rc5AdvanceEdit.model_rebuild()
Rc5AdvanceAction.model_rebuild()
Rc5PaymentRecord.model_rebuild()
Rc5PaymentCheck.model_rebuild()
Rc5PaymentCreate.model_rebuild()
Rc5PaymentEdit.model_rebuild()
Rc5PaymentAction.model_rebuild()
Rc5SettlementRecord.model_rebuild()
Rc5SettlementCheck.model_rebuild()
Rc5SettlementCreate.model_rebuild()
Rc5SettlementEdit.model_rebuild()
Rc5SettlementAction.model_rebuild()
Rc5ComparisonPage.model_rebuild()
Rc5BalancePage.model_rebuild()
Rc5MovementPage.model_rebuild()
Rc5OpenItemPage.model_rebuild()
Rc5MetricPage.model_rebuild()
Rc5ApprovalPage.model_rebuild()
Rc5IssuePage.model_rebuild()
Rc5AuditPage.model_rebuild()
Rc5TracePage.model_rebuild()
Rc5Upload.model_rebuild()
Rc5BeneficiaryInput.model_rebuild()
Rc5Beneficiary.model_rebuild()
Rc5BeneficiaryAction.model_rebuild()
Rc5Hold.model_rebuild()
Rc5Register.model_rebuild()
Rc5RegisterRow.model_rebuild()
Rc5RegisterUpdate.model_rebuild()
Rc5RegisterRowPage.model_rebuild()
Rc5Department.model_rebuild()
Rc5BankLink.model_rebuild()
Rc5BudgetSlice.model_rebuild()
