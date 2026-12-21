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


SUBJECT_LABELS: dict[SubjectType, str] = {
    SubjectType.PROJECT_ACTIVATION: "Project activation",
    SubjectType.LEGAL_CLEARANCE: "Legal clearance",
    SubjectType.AREA_BASELINE: "Area baseline",
    SubjectType.DESIGN_FREEZE: "Design freeze",
    SubjectType.BUDGET_APPROVAL: "Budget approval",
}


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
