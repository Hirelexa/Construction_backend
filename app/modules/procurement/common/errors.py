"""RC5 failures. Each is an ``AppError``, so every one leaves in the shared envelope
``{"error": {"code", "message", "details", "request_id"}}`` (the contract's ``Rc5Error``)."""

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError


class HiddenError(NotFoundError):
    """Missing, in another project, or outside the caller's scope: never tell which."""

    code = "not_found"
    message = "Not found."


class ActionForbiddenError(ForbiddenError):
    code = "action_forbidden"
    message = "You cannot take this action on this record."


class SelfDecisionError(ForbiddenError):
    code = "self_decision"
    message = "You cannot decide something you prepared or submitted."


class DepartmentScopeError(ForbiddenError):
    code = "department_scope"
    message = "This record includes departments outside your access."


class StaleVersionError(ConflictError):
    code = "stale_version"
    message = "The record changed since you loaded it. Reload and try again."


class StalePreviewError(ConflictError):
    code = "stale_preview"
    message = "The preview has expired or no longer matches. Preview again."


class InvalidTransitionError(ConflictError):
    code = "invalid_transition"
    message = "That action is not available in the record's current state."


class DuplicateError(ConflictError):
    code = "duplicate"
    message = "A record with the same business identity already exists."


class LockedPeriodError(ConflictError):
    code = "locked_period"
    message = "That date falls in a closed period."


class OverAllocationError(ConflictError):
    code = "over_allocated"
    message = "The quantity or amount exceeds what remains."


class PolicyMissingError(UnprocessableError):
    code = "policy_missing"
    message = "No active procurement policy or approval workflow covers this. Nothing was approved."


class BlockingIssuesError(UnprocessableError):
    code = "blocking_issues"
    message = "The preview reported blocking issues."


class DependencyUnavailableError(ConflictError):
    status_code = 503
    code = "dependency_unavailable"
    message = "A service this action depends on is not available."


__all__ = [
    "ActionForbiddenError",
    "BlockingIssuesError",
    "DepartmentScopeError",
    "DependencyUnavailableError",
    "DuplicateError",
    "HiddenError",
    "InvalidTransitionError",
    "LockedPeriodError",
    "OverAllocationError",
    "PolicyMissingError",
    "SelfDecisionError",
    "StalePreviewError",
    "StaleVersionError",
]
