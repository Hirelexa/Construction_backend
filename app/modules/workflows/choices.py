"""The fixed choices of the approval workflows. One list each, used by the database checks
(migration 0108) and by the request and response schemas, so they cannot drift apart."""

from enum import StrEnum


class SubjectType(StrEnum):
    """What a workflow approves. A module that needs approvals adds its own kind here."""

    PROJECT_ACTIVATION = "project_activation"
    LEGAL_CLEARANCE = "legal_clearance"
    AREA_BASELINE = "area_baseline"
    DESIGN_FREEZE = "design_freeze"
    BUDGET_APPROVAL = "budget_approval"
    # Sales, collections and cash flow planning: approved record by record.
    SALES_PLAN = "sales_plan"
    MARKETING_PLAN = "marketing_plan"
    BILLING_BATCH = "billing_batch"
    REFUND_REQUEST = "refund_request"
    # Financial planning (RC4): budgets, movements of authority, revenue plans, company debt, bank
    # matches and month closes are each approved as a record.
    FPNA_BUDGET = "fpna_budget"
    FPNA_ADJUSTMENT = "fpna_adjustment"
    FPNA_REVENUE = "fpna_revenue"
    FPNA_FACILITY = "fpna_facility"
    FPNA_DEBT_EVENT = "fpna_debt_event"
    FPNA_MATCH = "fpna_match"
    FPNA_CLOSURE = "fpna_closure"
    FPNA_TRANSFER = "fpna_transfer"
    # Procurement and accounts payable (RC5): each document kind is approved as a record.
    PROCUREMENT_POLICY = "procurement_policy"
    PROCUREMENT_VENDOR = "procurement_vendor"
    PROCUREMENT_BENEFICIARY = "procurement_beneficiary"
    PROCUREMENT_ITEM = "procurement_item"
    PROCUREMENT_STORE = "procurement_store"
    PROCUREMENT_REQUISITION = "procurement_requisition"
    PROCUREMENT_RFQ = "procurement_rfq"
    PROCUREMENT_QUOTE = "procurement_quote"
    PROCUREMENT_AWARD = "procurement_award"
    PROCUREMENT_ORDER = "procurement_order"
    PROCUREMENT_RECEIPT = "procurement_receipt"
    PROCUREMENT_INSPECTION = "procurement_inspection"
    PROCUREMENT_RETURN = "procurement_return"
    PROCUREMENT_STOCK = "procurement_stock"
    PROCUREMENT_INVOICE = "procurement_invoice"
    PROCUREMENT_ADJUSTMENT = "procurement_adjustment"
    PROCUREMENT_ADVANCE = "procurement_advance"
    PROCUREMENT_PAYMENT = "procurement_payment"
    PROCUREMENT_SETTLEMENT = "procurement_settlement"


SUBJECT_LABELS: dict[SubjectType, str] = {
    SubjectType.PROJECT_ACTIVATION: "Project activation",
    SubjectType.LEGAL_CLEARANCE: "Legal clearance",
    SubjectType.AREA_BASELINE: "Area baseline",
    SubjectType.DESIGN_FREEZE: "Design freeze",
    SubjectType.BUDGET_APPROVAL: "Budget approval",
    SubjectType.SALES_PLAN: "Sales plan",
    SubjectType.MARKETING_PLAN: "Marketing plan",
    SubjectType.BILLING_BATCH: "Billing batch",
    SubjectType.REFUND_REQUEST: "Refund request",
    SubjectType.FPNA_BUDGET: "Annual budget",
    SubjectType.FPNA_ADJUSTMENT: "Budget movement",
    SubjectType.FPNA_REVENUE: "Revenue plan",
    SubjectType.FPNA_FACILITY: "Company facility",
    SubjectType.FPNA_DEBT_EVENT: "Facility draw, repayment or fee",
    SubjectType.FPNA_MATCH: "Bank match",
    SubjectType.FPNA_CLOSURE: "Month close",
    SubjectType.FPNA_TRANSFER: "Transfer between projects",
    SubjectType.PROCUREMENT_POLICY: "Procurement policy",
    SubjectType.PROCUREMENT_VENDOR: "Supplier",
    SubjectType.PROCUREMENT_BENEFICIARY: "Supplier bank beneficiary",
    SubjectType.PROCUREMENT_ITEM: "Catalogue item",
    SubjectType.PROCUREMENT_STORE: "Store",
    SubjectType.PROCUREMENT_REQUISITION: "Purchase requisition",
    SubjectType.PROCUREMENT_RFQ: "Request for quotation",
    SubjectType.PROCUREMENT_QUOTE: "Supplier quotation",
    SubjectType.PROCUREMENT_AWARD: "Quotation award",
    SubjectType.PROCUREMENT_ORDER: "Purchase order",
    SubjectType.PROCUREMENT_RECEIPT: "Goods or service receipt",
    SubjectType.PROCUREMENT_INSPECTION: "Quality inspection",
    SubjectType.PROCUREMENT_RETURN: "Supplier return",
    SubjectType.PROCUREMENT_STOCK: "Stock document",
    SubjectType.PROCUREMENT_INVOICE: "Supplier invoice",
    SubjectType.PROCUREMENT_ADJUSTMENT: "Supplier credit or debit note",
    SubjectType.PROCUREMENT_ADVANCE: "Supplier advance",
    SubjectType.PROCUREMENT_PAYMENT: "Supplier payment proposal",
    SubjectType.PROCUREMENT_SETTLEMENT: "Supplier settlement",
}

PLANNING_SUBJECTS = frozenset(
    {
        SubjectType.SALES_PLAN.value,
        SubjectType.MARKETING_PLAN.value,
        SubjectType.BILLING_BATCH.value,
        SubjectType.REFUND_REQUEST.value,
        SubjectType.FPNA_BUDGET.value,
        SubjectType.FPNA_ADJUSTMENT.value,
        SubjectType.FPNA_REVENUE.value,
        SubjectType.FPNA_FACILITY.value,
        SubjectType.FPNA_DEBT_EVENT.value,
        SubjectType.FPNA_MATCH.value,
        SubjectType.FPNA_CLOSURE.value,
        SubjectType.FPNA_TRANSFER.value,
        SubjectType.PROCUREMENT_POLICY.value,
        SubjectType.PROCUREMENT_VENDOR.value,
        SubjectType.PROCUREMENT_BENEFICIARY.value,
        SubjectType.PROCUREMENT_ITEM.value,
        SubjectType.PROCUREMENT_STORE.value,
        SubjectType.PROCUREMENT_REQUISITION.value,
        SubjectType.PROCUREMENT_RFQ.value,
        SubjectType.PROCUREMENT_QUOTE.value,
        SubjectType.PROCUREMENT_AWARD.value,
        SubjectType.PROCUREMENT_ORDER.value,
        SubjectType.PROCUREMENT_RECEIPT.value,
        SubjectType.PROCUREMENT_INSPECTION.value,
        SubjectType.PROCUREMENT_RETURN.value,
        SubjectType.PROCUREMENT_STOCK.value,
        SubjectType.PROCUREMENT_INVOICE.value,
        SubjectType.PROCUREMENT_ADJUSTMENT.value,
        SubjectType.PROCUREMENT_ADVANCE.value,
        SubjectType.PROCUREMENT_PAYMENT.value,
        SubjectType.PROCUREMENT_SETTLEMENT.value,
    }
)
# What a project must configure before it can go live; planning approvals are optional setup.
SETUP_SUBJECTS = tuple(k for k in SubjectType if k.value not in PLANNING_SUBJECTS)

# The kinds that can be set up with one click, and what several of them are called in a sentence.
DEFAULT_SUBJECTS: dict[SubjectType, str] = {
    SubjectType.BILLING_BATCH: "billing batches",
    SubjectType.REFUND_REQUEST: "refunds",
}
DEFAULT_APPROVER = "Project Manager"  # the team role that approves them, at a single level


class WorkflowStatus(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"


class RequestStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    RETURNED = "returned"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


class ActionKind(StrEnum):
    SUBMITTED = "submitted"
    APPROVED = "approved"
    RETURNED = "returned"
    REJECTED = "rejected"
    RESUBMITTED = "resubmitted"
    CANCELLED = "cancelled"
    ESCALATED = "escalated"


def values(choice: type[StrEnum]) -> str:
    """``'a', 'b'`` for an SQL ``IN (...)`` check."""
    return ", ".join(f"'{member.value}'" for member in choice)
