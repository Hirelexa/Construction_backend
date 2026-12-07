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


class ModuleNotEnabledError(ForbiddenError):
    code = "module_not_enabled"
    message = "This module is not enabled for your organization."


class LastAdministratorError(ConflictError):
    code = "last_administrator"
    message = "There must always be at least one active Administrator."


class RoleInUseError(ConflictError):
    """A custom role someone still holds (or is invited with) cannot be deleted."""

    code = "role_in_use"
    message = "This role is in use. Give its holders another role first."


class IdempotencyKeyReusedError(UnprocessableError):
    code = "idempotency_key_reused"
    message = "This Idempotency-Key was already used with a different request."


class InvalidSupportKeyError(UnauthorizedError):
    code = "invalid_support_key"
    message = "A valid support key is required."
