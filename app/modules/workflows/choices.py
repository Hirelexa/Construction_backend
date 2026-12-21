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
}

PLANNING_SUBJECTS = frozenset(
    {
        SubjectType.SALES_PLAN.value,
        SubjectType.MARKETING_PLAN.value,
        SubjectType.BILLING_BATCH.value,
        SubjectType.REFUND_REQUEST.value,
    }
)
# What a project must configure before it can go live; planning approvals are optional setup.
SETUP_SUBJECTS = tuple(k for k in SubjectType if k.value not in PLANNING_SUBJECTS)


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
