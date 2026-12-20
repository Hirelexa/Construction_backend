"""The fixed choices of Readiness & Activation, shared by the database checks (migration 0109) and
the schemas."""

from enum import StrEnum


class GateKind(StrEnum):
    COMPUTED = "computed"  # read from the project's own records; clears itself
    APPROVAL = "approval"  # clears when its approval request is approved
    MANUAL = "manual"  # someone attests it, with evidence


class EventKind(StrEnum):
    ATTESTED = "attested"
    WITHDRAWN = "withdrawn"
    REQUESTED = "requested"
    ACTIVATED = "activated"
    ASSESSED = "assessed"  # "Evaluate readiness" was run
    REVIEW = "review"  # a review someone wrote down
    CREATED = "created"  # shown first in the history; read from the project, not stored


class EventStatus(StrEnum):
    COMPLETE = "complete"
    READY = "ready"
    PENDING = "pending"
    BLOCKED = "blocked"


def values(choice: type[StrEnum]) -> str:
    """``'a', 'b'`` for an SQL ``IN (...)`` check."""
    return ", ".join(f"'{member.value}'" for member in choice)
