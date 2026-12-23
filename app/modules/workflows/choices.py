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
