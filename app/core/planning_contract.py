"""RC2 wire DTOs (Bonsai SP-CF v1), generated from Bonsai_Sales_Payments_Cashflow_OpenAPI_rc2.json.

Design-file SHA-256: 63bf2cf1819d8c9eeb619070c99054bb88f59b94b2c88c44d4effc78dcc761c9
Do not edit by hand: change the contract through an amended RC version, then regenerate.
Renames: Performance -> SalesPlanPerformance, RowIssue -> PlanningImportRowIssue (the runtime
already owns those component names). Amounts are decimal strings on the wire."""

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, ClassVar, Literal, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    StringConstraints,
    WithJsonSchema,
    model_serializer,
    model_validator,
)


def _decimal_text(pattern: str, *, places: bool = False) -> Any:
    rx = re.compile(pattern)

    def parse(value: Any) -> Decimal:
        if isinstance(value, Decimal):
            cents = value.quantize(Decimal("0.01"))
            value = format(cents if places and cents == value else value, "f")
        if not isinstance(value, str) or not rx.fullmatch(value):
            raise ValueError("send an exact decimal string")
        return Decimal(value)

    return BeforeValidator(parse)


def _two_places(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.01")), "f")


def _plain(value: Decimal) -> str:
    return format(value.normalize() if value == value.to_integral() else value, "f")


def _first_of_month(value: date) -> date:
    if value.day != 1:
        raise ValueError("a month is the first day of the month")
    return value


def _unique(value: list[Any]) -> list[Any]:
    if len(set(map(str, value))) != len(value):
        raise ValueError("the items must be different from one another")
    return value


def _strip_optional_null(schema: dict[str, Any], model: type[BaseModel]) -> None:
    """Optional means absent, not null: drop the null branch of ``X | None = None`` (except for
    the fields the contract says may also be null), and show the contract's conditional rules."""
    required = set(schema.get("required", []))
    keep: frozenset[str] = getattr(model, "_keep_null", frozenset())
    rules = getattr(model, "_rules", ())
    if rules:
        schema["allOf"] = [dict(r) for r in rules]
    if getattr(model, "_min_properties", 0):
        schema["minProperties"] = model._min_properties  # type: ignore[attr-defined]
    for name, prop in schema.get("properties", {}).items():
        if name in keep:
            if "anyOf" not in prop and "$ref" not in prop:
                plain = {k: v for k, v in prop.items() if k not in ("default", "title")}
                prop.clear()
                prop["anyOf"] = [plain, {"type": "null"}]
            continue
        if name in required:
            continue
        options = prop.get("anyOf")
        if options and len(options) == 2 and {"type": "null"} in options:
            branch = next(o for o in options if o != {"type": "null"})
            prop.pop("anyOf")
            prop.update(branch)


def _present(model: BaseModel, name: str) -> bool:
    return name in model.model_fields_set and getattr(model, name) is not None


def _holds(model: BaseModel, cond: dict[str, Any]) -> bool:
    if not all(_present(model, n) for n in cond.get("required", [])):
        return False
    for name, spec in cond.get("properties", {}).items():
        if name not in model.model_fields_set:
            continue  # absent: the condition on it holds vacuously, as in JSON Schema
        value = getattr(model, name)
        if "enum" in spec and value not in spec["enum"]:
            return False
        if "const" in spec and value != spec["const"]:
            return False
    return True


def _enforce(model: BaseModel, rule: dict[str, Any]) -> None:
    for name in rule.get("required", []):
        if not _present(model, name):
            raise ValueError(f"{name} is required here")
    for name, spec in rule.get("properties", {}).items():
        if name not in model.model_fields_set:
            continue
        value = getattr(model, name)
        if "const" in spec and value != spec["const"]:
            raise ValueError(f"{name} must be {spec['const']!r} here")
        if spec.get("maxItems") == 0 and value:
            raise ValueError(f"{name} must be empty here")
        if spec.get("type") == "null" and value is not None:
            raise ValueError(f"{name} must be empty here")
        if "$ref" in spec and value is None:
            raise ValueError(f"{name} is required here")
    forbidden = rule.get("not")
    if forbidden:
        names = list(forbidden.get("required", []))
        names += [n for opt in forbidden.get("anyOf", []) for n in opt.get("required", [])]
        for name in names:
            if _present(model, name):
                raise ValueError(f"{name} is not allowed here")


_WRAPPERS = ("model", "function-after", "function-before", "function-wrap", "definitions")


def _without_serializer(schema: dict[str, Any]) -> dict[str, Any]:
    """The same core schema without the custom serializer, down through the validator wrappers."""
    out = {k: v for k, v in schema.items() if k != "serialization"}
    inner = out.get("schema")
    if schema.get("type") in _WRAPPERS and isinstance(inner, dict):
        out["schema"] = _without_serializer(inner)
    return out


class Wire(BaseModel):
    """Every input rejects unknown fields; an optional field that is None is left out."""

    model_config = ConfigDict(
        extra="forbid", json_schema_extra=_strip_optional_null, populate_by_name=True
    )
    # The contract's conditional requirements (JSON Schema if/then), which a schema generator
    # cannot express, are enforced here on every input.
    _rules: ClassVar[tuple[dict[str, Any], ...]] = ()
    _min_properties: ClassVar[int] = 0
    _keep_null: ClassVar[frozenset[str]] = frozenset()

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: Any, handler: Any) -> Any:
        """Describe the model by its fields in both directions: the serializer below only leaves
        out optional fields that are empty, it does not change the shape."""
        return handler(_without_serializer(core_schema))

    @model_validator(mode="after")
    def _contract_rules(self) -> Self:
        if self._min_properties and len(self.model_fields_set) < self._min_properties:
            raise ValueError("send the version and at least one change")
        for rule in self._rules:
            if _holds(self, rule["if"]):
                _enforce(self, rule["then"])
        return self

    @model_serializer(mode="wrap")
    def _omit_absent(self, handler: Any) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        for name, field in type(self).model_fields.items():
            key = field.serialization_alias or name
            if not field.is_required() and data.get(key, 0) is None:
                data.pop(key, None)
        return data


Id = UUID
Date = date
Timestamp = datetime
Flag = bool
Int = int
Count = Annotated[int, Field(ge=0)]
Version = Annotated[int, Field(ge=1)]
Progress = Annotated[int, Field(ge=0, le=100)]
Amount = Annotated[
    Decimal,
    _decimal_text("^(0|[1-9][0-9]*)\\.[0-9]{2}$", places=True),
    PlainSerializer(_two_places, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "pattern": "^(0|[1-9][0-9]*)\\.[0-9]{2}$"}),
]
DecimalText = Annotated[
    Decimal,
    _decimal_text("^(0|[1-9][0-9]*)(\\.[0-9]{1,8})?$", places=False),
    PlainSerializer(_plain, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "pattern": "^(0|[1-9][0-9]*)(\\.[0-9]{1,8})?$"}),
]
Money = Annotated[
    Decimal,
    _decimal_text("^-?(0|[1-9][0-9]*)\\.[0-9]{2}$", places=True),
    PlainSerializer(_two_places, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "pattern": "^-?(0|[1-9][0-9]*)\\.[0-9]{2}$"}),
]
Percent = Annotated[
    Decimal,
    _decimal_text("^(100(\\.0{1,8})?|[0-9]{1,2}(\\.[0-9]{1,8})?)$", places=False),
    PlainSerializer(_plain, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "pattern": "^(100(\\.0{1,8})?|[0-9]{1,2}(\\.[0-9]{1,8})?)$"}),
]
PositiveAmount = Annotated[
    Decimal,
    _decimal_text(
        "^(100000000000\\.00|[1-9][0-9]{0,10}\\.[0-9]{2}|0\\.(0[1-9]|[1-9][0-9]))$", places=True
    ),
    PlainSerializer(_two_places, return_type=str, when_used="json"),
    WithJsonSchema(
        {
            "type": "string",
            "pattern": "^(100000000000\\.00|[1-9][0-9]{0,10}\\.[0-9]{2}|0\\.(0[1-9]|[1-9][0-9]))$",
        }
    ),
]
Month = Annotated[
    date,
    AfterValidator(_first_of_month),
    WithJsonSchema({"type": "string", "format": "date", "pattern": "^\\d{4}-(0[1-9]|1[0-2])-01$"}),
]
Currency = Annotated[str, StringConstraints(pattern="^[A-Z]{3}$")]
Text = Annotated[str, StringConstraints(min_length=1, max_length=2000)]
Name = Annotated[str, StringConstraints(min_length=1, max_length=160)]
Digest = Annotated[str, StringConstraints(pattern="^[a-f0-9]{64}$")]
Grain = Literal["day", "week", "month", "quarter", "year"]
Stage = Literal[
    "booking",
    "aos",
    "clp",
    "other_receipts",
    "financing_in",
    "procurement",
    "contractor",
    "payroll",
    "marketing",
    "equipment",
    "overhead",
    "commission",
    "landowner",
    "refund",
    "tax",
    "financing_out",
    "other_out",
]
Direction = Literal["in", "out"]
State = Literal[
    "draft",
    "submitted",
    "returned",
    "approved",
    "active",
    "completed",
    "superseded",
    "cancelled",
    "rejected",
]
Bucket = Literal["future", "today", "1-7", "8-15", "16-30", "31-60", "61-90", "91+"]


class ErrorDetail(Wire):
    code: Name
    message: Text
    details: list[dict[str, Any]] | None
    request_id: Text


class Issue(Wire):
    code: Name
    message: Text
    severity: Literal["info", "warning", "blocking"]
    field: Text | None = None
    source_id: Id | None = None


class Audit(Wire):
    id: Id
    actor_id: Id | None
    source_type: Name
    source_id: Id
    source_version: Version
    action: Name
    occurred_at: Timestamp
    reason: Text | None


class Document(Wire):
    document_id: Id
    file_name: Name
    media_type: Text


class PlanAction(Wire):
    _rules: ClassVar[tuple[dict[str, Any], ...]] = tuple(
        [
            {
                "if": {
                    "required": ["action"],
                    "properties": {"action": {"enum": ["return", "cancel"]}},
                },
                "then": {"required": ["reason"]},
            },
            {
                "if": {"required": ["action"], "properties": {"action": {"enum": ["reject"]}}},
                "then": {"required": ["reason"]},
            },
            {
                "if": {
                    "required": ["action"],
                    "properties": {"action": {"enum": ["approve", "return", "reject"]}},
                },
                "then": {"required": ["approval_request_id"]},
            },
        ]
    )
    action: Literal[
        "submit", "return", "approve", "activate", "revise", "complete", "cancel", "reject"
    ]
    expected_version: Version
    reason: (
        Annotated[str, StringConstraints(pattern="\\S", min_length=3, max_length=300)] | None
    ) = None
    approval_request_id: Id | None = None


class LineDraft(Wire):
    _rules: ClassVar[tuple[dict[str, Any], ...]] = tuple(
        [{"if": {"required": ["unit_id"]}, "then": {"properties": {"quantity": {"const": 1}}}}]
    )
    month: Month
    tower_id: Id
    unit_id: Id | None = None
    unit_type_id: Id | None = None
    quantity: Version
    area_per_unit_sqft: DecimalText
    rate_per_sqft: DecimalText
    premium_per_unit: Amount
    discount_per_unit: Amount
    payment_plan_id: Id
    assignee_id: Id | None = None
    channel_id: Id | None = None


class PlanLine(Wire):
    _rules: ClassVar[tuple[dict[str, Any], ...]] = tuple(
        [{"if": {"required": ["unit_id"]}, "then": {"properties": {"quantity": {"const": 1}}}}]
    )
    id: Id
    month: Month
    tower_id: Id
    unit_id: Id | None = None
    unit_type_id: Id | None = None
    quantity: Version
    area_per_unit_sqft: DecimalText
    rate_per_sqft: DecimalText
    premium_per_unit: Amount
    discount_per_unit: Amount
    payment_plan_id: Id
    assignee_id: Id | None = None
    channel_id: Id | None = None
    sales_value: Amount


class PlanDraft(Wire):
    name: Name
    date_from: Date
    date_to: Date
    currency: Currency
    owner_id: Id
    method: Literal["units", "value", "area", "tower", "configuration", "specific"]
    scenario_id: Id | None = None
    lines: Annotated[list[LineDraft], Field(min_length=1)]


class PlanTotals(Wire):
    units: Count
    area_sqft: DecimalText
    sales_value: Amount


class Plan(Wire):
    id: Id
    project_id: Id
    version: Version
    name: Name
    date_from: Date
    date_to: Date
    currency: Currency
    owner_id: Id
    method: Literal["units", "value", "area", "tower", "configuration", "specific"]
    scenario_id: Id | None = None
    status: State
    baseline_id: Id | None
    approval_id: Id | None
    allowed_actions: Annotated[list[Name], Field(min_length=0)]
    lines: Annotated[list[PlanLine], Field(min_length=1)]
    totals: PlanTotals


class ReceiptMonth(Wire):
    month: Month
    booking: Amount
    aos: Amount
    clp: Amount
    total: Amount


class PlanPreview(Wire):
    lines: Annotated[list[PlanLine], Field(min_length=1)]
    totals: PlanTotals
    currency: Currency
    receipts: Annotated[list[ReceiptMonth], Field(min_length=0)]
    conflicts: Annotated[list[Issue], Field(min_length=0)]
    warnings: Annotated[list[Issue], Field(min_length=0)]


class SalesPlanPerformance(Wire):
    tower_id: Id
    month: Month
    baseline: Count
    carry: Count
    revised: Count
    actual: Count
    variance: Int
    currency: Currency
    sales_target: Amount
    sales_actual: Amount
    booking_ids: Annotated[list[Id], Field(min_length=0)]


class PlanUpdate(Wire):
    _min_properties: ClassVar[int] = 2
    name: Name | None = None
    date_from: Date | None = None
    date_to: Date | None = None
    currency: Currency | None = None
    owner_id: Id | None = None
    method: Literal["units", "value", "area", "tower", "configuration", "specific"] | None = None
    scenario_id: Id | None = None
    lines: Annotated[list[LineDraft], Field(min_length=1)] | None = None
    expected_version: Version


class Ratio(Wire):
    numerator: Version
    denominator: Version


class Rates(Wire):
    qualification: Ratio
    visit: Ratio
    attendance: Ratio
    negotiation: Ratio
    closing: Ratio
    cancellation: Percent


class Pipeline(Wire):
    qualified: Count
    completed_visits: Count
    negotiations: Count


class Channel(Wire):
    channel_id: Id
    share: Percent
    cpl: Amount
    paid: Flag
    campaign_id: Id | None = None


class MarketingDraft(Wire):
    sales_plan_id: Id
    month: Month
    currency: Currency
    target: Count
    rates: Rates
    pipeline: Pipeline
    cycle_days: Count
    channels: Annotated[list[Channel], Field(min_length=1)]


class MarketingUpdate(Wire):
    _min_properties: ClassVar[int] = 2
    sales_plan_id: Id | None = None
    month: Month | None = None
    currency: Currency | None = None
    target: Count | None = None
    rates: Rates | None = None
    pipeline: Pipeline | None = None
    cycle_days: Count | None = None
    channels: Annotated[list[Channel], Field(min_length=1)] | None = None
    expected_version: Version


class ChannelBudget(Wire):
    channel_id: Id
    leads: Count
    budget: Amount


class Funnel(Wire):
    gross_bookings: Count
    negotiations: Count
    completed_visits: Count
    scheduled_visits: Count
    qualified: Count
    leads: Count
    paid_leads: Count
    budget: Amount
    currency: Currency
    activity_start: Date
    breakdown: Annotated[list[ChannelBudget], Field(min_length=1)]
    warnings: Annotated[list[Issue], Field(min_length=0)]


class MarketingPlan(Wire):
    id: Id
    project_id: Id
    version: Version
    status: State
    baseline_id: Id | None
    approval_id: Id | None
    allowed_actions: Annotated[list[Name], Field(min_length=0)]
    sales_plan_id: Id
    month: Month
    currency: Currency
    target: Count
    rates: Rates
    pipeline: Pipeline
    cycle_days: Count
    channels: Annotated[list[Channel], Field(min_length=1)]
    funnel: Funnel


class MarketingResult(Wire):
    channel_id: Id
    currency: Currency
    spend: Amount
    unique_leads: Count
    qualified: Count
    completed_visits: Count
    bookings: Count
    cancellations: Count
    attributed_value: Amount
    variance: Money
    cpl: Amount | None
    cost_per_booking: Amount | None
    issues: Annotated[list[Issue], Field(min_length=0)]


class Scope(Wire):
    _rules: ClassVar[tuple[dict[str, Any], ...]] = tuple(
        [
            {
                "if": {"required": ["kind"], "properties": {"kind": {"enum": ["tower"]}}},
                "then": {"required": ["tower_id"], "not": {"required": ["unit_id"]}},
            },
            {
                "if": {"required": ["kind"], "properties": {"kind": {"enum": ["unit"]}}},
                "then": {"required": ["unit_id"]},
            },
            {
                "if": {"required": ["kind"], "properties": {"kind": {"enum": ["project"]}}},
                "then": {"not": {"anyOf": [{"required": ["unit_id"]}, {"required": ["tower_id"]}]}},
            },
        ]
    )
    kind: Literal["project", "tower", "unit"]
    tower_id: Id | None = None
    unit_id: Id | None = None


class MappingDraft(Wire):
    _rules: ClassVar[tuple[dict[str, Any], ...]] = tuple(
        [
            {
                "if": {"required": ["trigger"], "properties": {"trigger": {"enum": ["on_stage"]}}},
                "then": {
                    "required": ["milestone_id"],
                    "properties": {"certificate_policy": {"const": "required"}},
                },
            }
        ]
    )
    payment_plan_id: Id
    plan_version: Version
    sequence: Annotated[int, Field(ge=1, le=30)]
    trigger: Literal["on_booking", "on_agreement", "on_registration", "on_date", "on_stage"]
    scope: Scope
    offset_days: Annotated[int, Field(ge=0, le=365)]
    certificate_policy: Literal["required", "contract_only"]
    wbs_id: Id | None = None
    milestone_id: Id | None = None
    percentage: Annotated[
        str,
        StringConstraints(
            pattern="^(100(\\.0{1,2})?|[1-9][0-9]?(\\.[0-9]{1,2})?|0\\.(0[1-9]|[1-9][0-9]?))$"
        ),
    ]


class MappingUpdate(Wire):
    _min_properties: ClassVar[int] = 2
    payment_plan_id: Id | None = None
    plan_version: Version | None = None
    sequence: Annotated[int, Field(ge=1, le=30)] | None = None
    trigger: (
        Literal["on_booking", "on_agreement", "on_registration", "on_date", "on_stage"] | None
    ) = None
    scope: Scope | None = None
    offset_days: Annotated[int, Field(ge=0, le=365)] | None = None
    certificate_policy: Literal["required", "contract_only"] | None = None
    wbs_id: Id | None = None
    milestone_id: Id | None = None
    percentage: (
        Annotated[
            str,
            StringConstraints(
                pattern="^(100(\\.0{1,2})?|[1-9][0-9]?(\\.[0-9]{1,2})?|0\\.(0[1-9]|[1-9][0-9]?))$"
            ),
        ]
        | None
    ) = None
    expected_version: Version


class Mapping(Wire):
    _rules: ClassVar[tuple[dict[str, Any], ...]] = tuple(
        [
            {
                "if": {"required": ["trigger"], "properties": {"trigger": {"enum": ["on_stage"]}}},
                "then": {
                    "required": ["milestone_id"],
                    "properties": {"certificate_policy": {"const": "required"}},
                },
            }
        ]
    )
    id: Id
    project_id: Id
    version: Version
    payment_plan_id: Id
    plan_version: Version
    sequence: Annotated[int, Field(ge=1, le=30)]
    trigger: Literal["on_booking", "on_agreement", "on_registration", "on_date", "on_stage"]
    scope: Scope
    offset_days: Annotated[int, Field(ge=0, le=365)]
    certificate_policy: Literal["required", "contract_only"]
    wbs_id: Id | None = None
    milestone_id: Id | None = None
    percentage: Annotated[
        str,
        StringConstraints(
            pattern="^(100(\\.0{1,2})?|[1-9][0-9]?(\\.[0-9]{1,2})?|0\\.(0[1-9]|[1-9][0-9]?))$"
        ),
    ]


class BillingInput(Wire):
    certificate_id: Id
    certificate_version: Version
    scope: Scope


class BillingLine(Wire):
    booking_id: Id
    obligation_id: Id
    eligible: Amount
    prior_net_billed: Amount
    delta: Amount
    credits: Amount
    invoice_id: Id | None
    letter_id: Id | None
    exception: Issue | None


class BatchCreate(Wire):
    preview_id: Id
    source_digest: Digest


class BillingPreview(Wire):
    preview_id: Id
    source_digest: Digest
    currency: Currency
    lines: Annotated[list[BillingLine], Field(min_length=0)]
    exclusions: Annotated[list[Issue], Field(min_length=0)]
    total: Amount


class BillingBatch(Wire):
    _keep_null: ClassVar[frozenset[str]] = frozenset(["approval_request_id"])
    id: Id
    project_id: Id
    version: Version
    preview_id: Id
    source_digest: Digest
    currency: Currency
    lines: Annotated[list[BillingLine], Field(min_length=0)]
    exclusions: Annotated[list[Issue], Field(min_length=0)]
    total: Amount
    status: Literal[
        "draft",
        "submitted",
        "returned",
        "approved",
        "issuing",
        "partial",
        "issued",
        "failed",
        "rejected",
    ]
    allowed_actions: Annotated[list[Name], Field(min_length=0)]
    approval_request_id: Id | None = None


class BillingAction(Wire):
    _rules: ClassVar[tuple[dict[str, Any], ...]] = tuple(
        [
            {
                "if": {"required": ["action"], "properties": {"action": {"enum": ["return"]}}},
                "then": {"required": ["reason"]},
            },
            {
                "if": {
                    "required": ["action"],
                    "properties": {"action": {"enum": ["approve", "return", "reject"]}},
                },
                "then": {"required": ["approval_request_id"]},
            },
            {
                "if": {"required": ["action"], "properties": {"action": {"enum": ["reject"]}}},
                "then": {"required": ["reason"]},
            },
        ]
    )
    action: Literal["submit", "return", "approve", "issue", "reject"]
    expected_version: Version
    reason: (
        Annotated[str, StringConstraints(pattern="\\S", min_length=3, max_length=300)] | None
    ) = None
    source_digest: Digest
    approval_request_id: Id | None = None


class Allocation(Wire):
    invoice_id: Id
    amount: PositiveAmount


class PaymentProof(Wire):
    _rules: ClassVar[tuple[dict[str, Any], ...]] = tuple(
        [
            {
                "if": {
                    "required": ["mode"],
                    "properties": {
                        "mode": {
                            "enum": [
                                "cheque",
                                "bank_transfer",
                                "upi",
                                "card",
                                "demand_draft",
                                "home_loan",
                            ]
                        }
                    },
                },
                "then": {
                    "required": ["reference"],
                    "properties": {
                        "reference": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 100,
                            "pattern": "\\S",
                        }
                    },
                },
            },
            {
                "if": {
                    "required": ["mode"],
                    "properties": {"mode": {"enum": ["cheque", "demand_draft"]}},
                },
                "then": {
                    "required": ["instrument_date"],
                    "properties": {"instrument_date": {"$ref": "#/components/schemas/Date"}},
                },
            },
            {
                "if": {
                    "required": ["auto_allocate"],
                    "properties": {"auto_allocate": {"const": True}},
                },
                "then": {"properties": {"allocations": {"maxItems": 0}}},
            },
        ]
    )
    _keep_null: ClassVar[frozenset[str]] = frozenset(
        ["payer_name", "reference", "instrument_date", "drawee_bank", "bank_account_id", "note"]
    )
    booking_id: Id
    payer_name: (
        Annotated[str, StringConstraints(pattern="\\S", min_length=1, max_length=200)] | None
    ) = None
    amount: PositiveAmount
    mode: Literal["cash", "cheque", "bank_transfer", "upi", "card", "demand_draft", "home_loan"]
    reference: (
        Annotated[str, StringConstraints(pattern="\\S", min_length=1, max_length=100)] | None
    ) = None
    instrument_date: Date | None = None
    received_on: Date
    drawee_bank: (
        Annotated[str, StringConstraints(pattern="\\S", min_length=1, max_length=100)] | None
    ) = None
    bank_account_id: Id | None = None
    note: Annotated[str, StringConstraints(pattern="\\S", min_length=1, max_length=300)] | None = (
        None
    )
    allocations: Annotated[list[Allocation], Field(min_length=0, max_length=50)] | None = None
    auto_allocate: Flag | None = None
    proof_id: Id


class LinkedPayment(Wire):
    payment_id: Id
    proof_id: Id | None = None


SubmissionCreate = PaymentProof | LinkedPayment


class Submission(Wire):
    id: Id
    project_id: Id
    version: Version
    booking_id: Id
    currency: Currency
    amount: PositiveAmount
    proof_id: Id | None
    payment_id: Id | None
    bank_evidence_id: Id | None
    verification: Literal["submitted", "verified", "returned", "rejected"]
    settlement: Literal["pending", "cleared", "failed", "bounced", "reversed"]
    allocated: Amount
    reconciliation: Literal["reconciled", "match_suggested", "unmatched"]
    allowed_actions: Annotated[list[Name], Field(min_length=0)]
    unallocated: Amount
    payment_status: Literal["recorded", "bounced", "void"] | None


class SubmissionAction(Wire):
    _rules: ClassVar[tuple[dict[str, Any], ...]] = tuple(
        [
            {
                "if": {"properties": {"action": {"const": "confirm_clearance"}}},
                "then": {"required": ["evidence_id"]},
            },
            {
                "if": {
                    "required": ["action"],
                    "properties": {"action": {"enum": ["return", "reject"]}},
                },
                "then": {"required": ["reason"]},
            },
        ]
    )
    action: Literal["verify", "return", "reject", "confirm_clearance"]
    expected_version: Version
    reason: (
        Annotated[str, StringConstraints(pattern="\\S", min_length=3, max_length=300)] | None
    ) = None
    evidence_id: Id | None = None
    bank_transaction_id: Id | None = None


class Instalment(Wire):
    id: Id
    stage: Stage
    amount: Amount
    due_on: Date | None
    invoice_id: Id | None
    paid: Amount


class Position(Wire):
    booking_id: Id
    as_of: Date
    currency: Currency
    contractual: Amount
    demanded: Amount
    allocated: Amount
    cleared: Amount
    unapplied: Amount
    overdue: Amount
    outstanding: Amount
    future: Amount
    next_due: Date | None
    schedule: Annotated[list[Instalment], Field(min_length=0)]
    statement: Document | None
    issues: Annotated[list[Issue], Field(min_length=0)]


class Receivable(Wire):
    invoice_id: Id
    booking_id: Id
    currency: Currency
    outstanding: Amount
    bucket: Bucket
    due_on: Date
    promise_on: Date | None
    expected_on: Date | None
    collector_id: Id | None
    disputed: Flag


class FollowupCreate(Wire):
    invoice_id: Id
    owner_id: Id
    promise_on: Date | None = None
    next_on: Date
    reason: Text


class Followup(Wire):
    id: Id
    project_id: Id
    version: Version
    invoice_id: Id
    owner_id: Id
    promise_on: Date | None = None
    next_on: Date
    reason: Text
    status: Literal["open", "snoozed", "disputed", "resolved"]
    history: Annotated[list[Audit], Field(min_length=0)]


class FollowupAction(Wire):
    _rules: ClassVar[tuple[dict[str, Any], ...]] = tuple(
        [
            {
                "if": {"required": ["action"], "properties": {"action": {"enum": ["assign"]}}},
                "then": {"required": ["owner_id"]},
            },
            {
                "if": {"required": ["action"], "properties": {"action": {"enum": ["promise"]}}},
                "then": {"required": ["promise_on"]},
            },
            {
                "if": {"required": ["action"], "properties": {"action": {"enum": ["snooze"]}}},
                "then": {"required": ["next_on"]},
            },
        ]
    )
    action: Literal["assign", "promise", "snooze", "dispute", "escalate", "resolve"]
    expected_version: Version
    reason: (
        Annotated[str, StringConstraints(pattern="\\S", min_length=3, max_length=300)] | None
    ) = None
    owner_id: Id | None = None
    promise_on: Date | None = None
    next_on: Date | None = None


class LoanCreate(Wire):
    booking_id: Id
    bank: Name
    currency: Currency
    application_reference: Text
    sanction_amount: Amount | None = None
    sanction_on: Date | None = None


class LoanAction(Wire):
    _rules: ClassVar[tuple[dict[str, Any], ...]] = tuple(
        [
            {
                "if": {"required": ["action"], "properties": {"action": {"enum": ["reject"]}}},
                "then": {"required": ["reason"]},
            },
            {
                "if": {"required": ["action"], "properties": {"action": {"enum": ["sanction"]}}},
                "then": {"required": ["sanction_amount", "sanction_on", "evidence_id"]},
            },
        ]
    )
    action: Literal["review", "sanction", "request_documents", "reject", "close"]
    expected_version: Version
    reason: (
        Annotated[str, StringConstraints(pattern="\\S", min_length=3, max_length=300)] | None
    ) = None
    sanction_amount: PositiveAmount | None = None
    sanction_on: Date | None = None
    evidence_id: Id | None = None


class DisbursementCreate(Wire):
    expected_version: Version
    amount: PositiveAmount
    expected_on: Date
    splits: Annotated[list[Allocation], Field(min_length=1)]
    evidence_id: Id | None = None
    payment_id: Id | None = None


class Disbursement(Wire):
    id: Id
    project_id: Id
    version: Version
    amount: PositiveAmount
    expected_on: Date
    splits: Annotated[list[Allocation], Field(min_length=1)]
    evidence_id: Id | None = None
    payment_id: Id | None = None
    loan_id: Id
    status: Literal["requested", "processing", "partial", "received", "rejected"]


class RefundCreate(Wire):
    settlement_id: Id
    payment_id: Id
    currency: Currency
    amount: PositiveAmount
    reason: Text


class Refund(Wire):
    _keep_null: ClassVar[frozenset[str]] = frozenset(["approval_request_id"])
    id: Id
    project_id: Id
    version: Version
    settlement_id: Id
    payment_id: Id
    currency: Currency
    amount: PositiveAmount
    reason: Text
    status: Literal["requested", "approved", "rejected", "settled", "reconciled"]
    evidence_id: Id | None
    approval_request_id: Id | None = None


class RefundAction(Wire):
    _rules: ClassVar[tuple[dict[str, Any], ...]] = tuple(
        [
            {
                "if": {"required": ["action"], "properties": {"action": {"enum": ["reject"]}}},
                "then": {"required": ["reason"]},
            },
            {
                "if": {
                    "required": ["action"],
                    "properties": {"action": {"enum": ["record_settlement"]}},
                },
                "then": {"required": ["evidence_id"]},
            },
            {
                "if": {"required": ["action"], "properties": {"action": {"enum": ["reconcile"]}}},
                "then": {"required": ["bank_transaction_id"]},
            },
            {
                "if": {
                    "required": ["action"],
                    "properties": {"action": {"enum": ["approve", "reject"]}},
                },
                "then": {"required": ["approval_request_id"]},
            },
        ]
    )
    action: Literal["approve", "reject", "record_settlement", "reconcile"]
    expected_version: Version
    reason: (
        Annotated[str, StringConstraints(pattern="\\S", min_length=3, max_length=300)] | None
    ) = None
    evidence_id: Id | None = None
    bank_transaction_id: Id | None = None
    approval_request_id: Id | None = None


class ScenarioDraft(Wire):
    name: Name
    kind: Literal["baseline", "operational", "conservative", "base", "optimistic", "custom"]
    sales_plan_id: Id
    price_multiplier: DecimalText
    units_per_month: Count
    cancellation: Percent
    cpl: Amount
    conversion: Percent
    collection_lag_days: Count
    loan_lag_days: Count
    milestone_delay_days: Count
    cost_multiplier: DecimalText
    payable_shift_days: Int
    financing: Amount
    currency: Currency


class ScenarioUpdate(Wire):
    _min_properties: ClassVar[int] = 2
    name: Name | None = None
    kind: (
        Literal["baseline", "operational", "conservative", "base", "optimistic", "custom"] | None
    ) = None
    sales_plan_id: Id | None = None
    price_multiplier: DecimalText | None = None
    units_per_month: Count | None = None
    cancellation: Percent | None = None
    cpl: Amount | None = None
    conversion: Percent | None = None
    collection_lag_days: Count | None = None
    loan_lag_days: Count | None = None
    milestone_delay_days: Count | None = None
    cost_multiplier: DecimalText | None = None
    payable_shift_days: Int | None = None
    financing: Amount | None = None
    currency: Currency | None = None
    expected_version: Version


class Scenario(Wire):
    id: Id
    project_id: Id
    version: Version
    name: Name
    kind: Literal["baseline", "operational", "conservative", "base", "optimistic", "custom"]
    sales_plan_id: Id
    price_multiplier: DecimalText
    units_per_month: Count
    cancellation: Percent
    cpl: Amount
    conversion: Percent
    collection_lag_days: Count
    loan_lag_days: Count
    milestone_delay_days: Count
    cost_multiplier: DecimalText
    payable_shift_days: Int
    financing: Amount
    currency: Currency
    immutable: Flag


class Recalculate(Wire):
    sales_plan_id: Id
    as_of: Date
    date_from: Date
    date_to: Date
    grain: Grain
    reserve: Amount
    opening_source_id: Id
    currency: Currency
    scenario_id: Id


class ComparisonInput(Wire):
    sales_plan_id: Id
    as_of: Date
    date_from: Date
    date_to: Date
    grain: Grain
    reserve: Amount
    opening_source_id: Id
    currency: Currency
    scenario_ids: Annotated[
        list[Id],
        Field(min_length=2, json_schema_extra={"uniqueItems": True}),
        AfterValidator(_unique),
    ]


class ComparisonRow(Wire):
    scenario_id: Id
    forecast_id: Id
    currency: Currency
    sales: Amount
    receipts: Amount
    expenditure: Amount
    closing: Money | None
    minimum_available: Money | None
    peak_gap: Amount | None
    breach_periods: Count | None
    issues: Annotated[list[Issue], Field(min_length=0)]


class Comparison(Wire):
    results: Annotated[list[ComparisonRow], Field(min_length=1)]


class JobAccepted(Wire):
    job_id: Id
    status: Literal["queued", "running"]


class Job(Wire):
    _rules: ClassVar[tuple[dict[str, Any], ...]] = tuple(
        [
            {
                "if": {"required": ["status"], "properties": {"status": {"enum": ["succeeded"]}}},
                "then": {
                    "properties": {
                        "result_id": {"$ref": "#/components/schemas/Id"},
                        "error": {"type": "null"},
                        "progress": {"const": 100},
                    }
                },
            },
            {
                "if": {"required": ["status"], "properties": {"status": {"enum": ["failed"]}}},
                "then": {
                    "properties": {
                        "error": {"$ref": "#/components/schemas/ErrorDetail"},
                        "result_id": {"type": "null"},
                    }
                },
            },
            {
                "if": {
                    "required": ["status"],
                    "properties": {"status": {"enum": ["running", "queued"]}},
                },
                "then": {"properties": {"result_id": {"type": "null"}, "error": {"type": "null"}}},
            },
        ]
    )
    job_id: Id
    status: Literal["queued", "running", "succeeded", "failed"]
    progress: Progress
    result_id: Id | None
    error: ErrorDetail | None


class Period(Wire):
    start: Date
    end: Date
    opening: Money | None
    booking: Amount | None
    aos: Amount | None
    clp: Amount | None
    other_receipts: Amount | None
    financing_in: Amount | None
    total_in: Amount | None
    total_out: Amount | None
    net: Money | None
    closing: Money | None
    restricted: Amount | None
    available: Money | None
    reserve: Amount
    gap: Amount | None
    issues: Annotated[list[Issue], Field(min_length=0)]


class ForecastTotals(Wire):
    total_in: Amount | None
    total_out: Amount | None
    net: Money | None
    closing: Money | None
    unscheduled_in: Amount
    unscheduled_out: Amount
    outside_range_in: Amount
    outside_range_out: Amount


class SourceStatus(Wire):
    source: Name
    status: Literal["current", "stale", "missing", "partial"]
    refreshed_at: Timestamp | None
    reason: Text | None


class Forecast(Wire):
    id: Id
    project_id: Id
    version: Version
    scenario_id: Id
    as_of: Date
    date_from: Date
    date_to: Date
    grain: Grain
    currency: Currency
    computed_at: Timestamp
    source_status: Annotated[list[SourceStatus], Field(min_length=1)]
    periods: Annotated[list[Period], Field(min_length=1)]
    totals: ForecastTotals
    exceptions: Annotated[list[Issue], Field(min_length=0)]


class Entry(Wire):
    id: Id
    obligation_id: Id
    source_type: Name
    source_id: Id
    source_version: Version
    stage: Stage
    direction: Direction
    amount: Amount
    currency: Currency
    contract_due_on: Date | None
    expected_on: Date | None
    actual_on: Date | None
    remaining: Amount
    booking_id: Id | None = None
    tower_id: Id | None = None
    replaces_id: Id | None = None
    explanation: Text
    basis: Literal["actual", "expected", "unscheduled", "outside_range"]


class Funding(Wire):
    forecast_id: Id
    currency: Currency
    peak_gap: Amount | None
    first_breach: Date | None
    minimum_available: Money | None
    computed_at: Timestamp
    issues: Annotated[list[Issue], Field(min_length=0)]
    periods: Annotated[list[Period], Field(min_length=1)]


class KPI(Wire):
    key: Name
    value: Money | None
    unit: Literal["currency", "count", "percent"]
    entry_ids: Annotated[list[Id], Field(min_length=0)]
    reason: Text | None


class Health(Wire):
    forecast_id: Id
    currency: Currency
    peak_gap: Amount | None
    first_breach: Date | None
    minimum_available: Money | None
    computed_at: Timestamp
    issues: Annotated[list[Issue], Field(min_length=0)]
    kpis: Annotated[list[KPI], Field(min_length=0)]
    source_status: Annotated[list[SourceStatus], Field(min_length=1)]


class ColumnBinding(Wire):
    column: Name
    field: Name


class PlanningImportRowIssue(Wire):
    row: Version
    issue: Issue


class ImportResult(Wire):
    draft_ids: Annotated[list[Id], Field(min_length=0)]
    issues: Annotated[list[Issue], Field(min_length=0)]


class ExportInput(Wire):
    kind: Literal[
        "sales", "marketing", "collections", "statement", "ageing", "cashflow", "variance"
    ]
    source_id: Id
    format: Literal["xlsx", "pdf"]
    date_from: Date
    date_to: Date
    tower_id: Id | None = None
    channel_id: Id | None = None


class Access(Wire):
    project_id: Id
    permissions: Annotated[list[Name], Field(min_length=0)]
    available_features: Annotated[list[Name], Field(min_length=0)]


class Approval(Wire):
    _keep_null: ClassVar[frozenset[str]] = frozenset(["approval_request_id"])
    id: Id
    source_type: Name
    source_id: Id
    version: Version
    owner_id: Id | None
    status: Name
    allowed_actions: Annotated[list[Name], Field(min_length=0)]
    approval_request_id: Id | None = None


class ExceptionItem(Wire):
    id: Id
    project_id: Id
    version: Version
    issue: Issue
    owner_id: Id | None
    due_on: Date | None
    source_id: Id
    status: Literal["open", "assigned", "resolved"]


class ExceptionAction(Wire):
    action: Literal["assign", "resolve", "reopen"]
    expected_version: Version
    reason: (
        Annotated[str, StringConstraints(pattern="\\S", min_length=3, max_length=300)] | None
    ) = None
    owner_id: Id | None = None


class Reminder(Wire):
    offset_days: Int
    channel: Literal["in_app", "email", "whatsapp", "sms"]
    enabled: Flag


class Configuration(Wire):
    id: Id
    project_id: Id
    version: Version
    currency: Currency
    reserve: Amount
    default_plan_id: Id | None
    due_days: Count
    grace_days: Count
    reminder_rules: Annotated[list[Reminder], Field(min_length=0)]


class ConfigurationUpdate(Wire):
    _min_properties: ClassVar[int] = 2
    _keep_null: ClassVar[frozenset[str]] = frozenset(["default_plan_id"])
    currency: Currency | None = None
    reserve: Amount | None = None
    default_plan_id: Id | None = None
    due_days: Count | None = None
    grace_days: Count | None = None
    reminder_rules: Annotated[list[Reminder], Field(min_length=0)] | None = None
    expected_version: Version


class PlanPage(Wire):
    items: Annotated[list[Plan], Field(min_length=0)]
    next_cursor: Text | None


class PerformancePage(Wire):
    items: Annotated[list[SalesPlanPerformance], Field(min_length=0)]
    next_cursor: Text | None


class MarketingPlanPage(Wire):
    items: Annotated[list[MarketingPlan], Field(min_length=0)]
    next_cursor: Text | None


class MarketingResultPage(Wire):
    items: Annotated[list[MarketingResult], Field(min_length=0)]
    next_cursor: Text | None


class MappingPage(Wire):
    items: Annotated[list[Mapping], Field(min_length=0)]
    next_cursor: Text | None


# Added after RC2 (listBillingBatches): a batch without its lines, for lists.
BillingBatchStatus = Literal[
    "draft",
    "submitted",
    "returned",
    "approved",
    "issuing",
    "partial",
    "issued",
    "failed",
    "rejected",
]


class BillingBatchSummary(Wire):
    id: Id
    project_id: Id
    version: Version
    status: BillingBatchStatus
    currency: Currency
    total: Amount
    booking_count: Count
    certificate_id: Id
    certificate_label: Text
    created_at: Timestamp
    created_by: Id | None
    submitted_by: Id | None
    approval_request_id: Id | None


class BillingBatchPage(Wire):
    items: Annotated[list[BillingBatchSummary], Field(min_length=0)]
    next_cursor: Text | None


class SubmissionPage(Wire):
    items: Annotated[list[Submission], Field(min_length=0)]
    next_cursor: Text | None


class ReceivablePage(Wire):
    items: Annotated[list[Receivable], Field(min_length=0)]
    next_cursor: Text | None


class FollowupPage(Wire):
    items: Annotated[list[Followup], Field(min_length=0)]
    next_cursor: Text | None


class RefundPage(Wire):
    items: Annotated[list[Refund], Field(min_length=0)]
    next_cursor: Text | None


class ScenarioPage(Wire):
    items: Annotated[list[Scenario], Field(min_length=0)]
    next_cursor: Text | None


class EntryPage(Wire):
    items: Annotated[list[Entry], Field(min_length=0)]
    next_cursor: Text | None


class ApprovalPage(Wire):
    items: Annotated[list[Approval], Field(min_length=0)]
    next_cursor: Text | None


class AuditPage(Wire):
    items: Annotated[list[Audit], Field(min_length=0)]
    next_cursor: Text | None


class ExceptionItemPage(Wire):
    items: Annotated[list[ExceptionItem], Field(min_length=0)]
    next_cursor: Text | None


class PaymentPlanVersion(Wire):
    payment_plan_id: Id
    plan_version: Version
    source_digest: Digest


class Loan(Wire):
    id: Id
    project_id: Id
    version: Version
    booking_id: Id
    bank: Name
    currency: Currency
    application_reference: Text
    sanction_amount: Amount | None = None
    sanction_on: Date | None = None
    status: Literal[
        "applied",
        "review",
        "sanctioned",
        "documentation",
        "requested",
        "processing",
        "partial",
        "disbursed",
        "rejected",
        "closed",
    ]
    disbursed: Amount
    remaining: Amount | None
    requests: Annotated[list[Disbursement], Field(min_length=0)]


class ImportInput(Wire):
    document_id: Id
    kind: Literal["sales", "marketing", "receivables"]
    first_month: Month
    columns: Annotated[list[ColumnBinding], Field(min_length=1)]


class ImportPreview(Wire):
    preview_id: Id
    source_digest: Digest
    accepted_rows: Count
    rejected_rows: Count
    errors: Annotated[list[PlanningImportRowIssue], Field(min_length=0)]
    totals: PlanTotals | None


class LoanPage(Wire):
    items: Annotated[list[Loan], Field(min_length=0)]
    next_cursor: Text | None
