"""Errors specific to identity and access. Each carries one fixed, non-revealing message."""

from app.core.errors import (
    AppError,
    ConflictError,
    ForbiddenError,
    UnauthorizedError,
    UnprocessableError,
)


class InvalidInvitationError(AppError):
    """One answer for an unknown, used, revoked or expired invitation, so none can be probed."""

    status_code = 400
    code = "invalid_invitation"
    message = "This invitation link is invalid or has expired."


class InvalidResetTokenError(AppError):
    status_code = 400
    code = "invalid_reset_token"
    message = "This password reset link is invalid or has expired."


class WrongPasswordError(UnprocessableError):
    code = "wrong_password"
    message = "The current password is not correct."


class SystemRoleLockedError(ForbiddenError):
    code = "role_locked"
    message = "The Administrator role is locked and cannot be changed."


class LastAdministratorError(ConflictError):
    code = "last_administrator"
    message = "There must always be at least one active Administrator."


class IdempotencyKeyReusedError(UnprocessableError):
    code = "idempotency_key_reused"
    message = "This Idempotency-Key was already used with a different request."


class InvalidSupportKeyError(UnauthorizedError):
    code = "invalid_support_key"
    message = "A valid support key is required."


class ModuleNotEnabledError(ForbiddenError):
    """The company does not have this module, or it is suspended. No role overrides that."""

    code = "module_not_enabled"
    message = "This module is not enabled for your organization."
