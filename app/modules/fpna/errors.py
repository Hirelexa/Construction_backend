"""RC4 error codes (the contract's stable list). Each is an ordinary application error, so the one
error envelope applies: ``{"error": {"code", "message", "details", "request_id"}}``."""

from app.core.errors import AppError, LockedPeriodError

__all__ = ["LockedPeriodError"]


class StalePreviewError(AppError):
    status_code = 409
    code = "stale_preview"
    message = "The preview is out of date or has expired. Preview again."


class OverAllocatedError(AppError):
    status_code = 409
    code = "over_allocated"
    message = "There is not enough authority available for that."


class DuplicateSourceError(AppError):
    status_code = 409
    code = "duplicate_source"
    message = "That source is already used."


class InvalidTransitionError(AppError):
    status_code = 409
    code = "invalid_transition"
    message = "That action is not allowed in the current state."


class PolicyMissingError(AppError):
    status_code = 422
    code = "policy_missing"
    message = "A policy or a basis the request needs is missing."


class ScopeDeniedError(AppError):
    status_code = 403
    code = "scope_denied"
    message = "That scope is not available to you."


class FeedUnavailableError(AppError):
    status_code = 503
    code = "feed_unavailable"
    message = "A source this needs is not available."


class ApprovalRequiredError(AppError):
    status_code = 409
    code = "approval_required"
    message = "That change needs a second person's approval."
