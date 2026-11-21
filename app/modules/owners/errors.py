"""Owners errors. They all travel in the shared error envelope (``app/core/errors.py``)."""

from app.core.errors import AppError, ConflictError, UnprocessableError


class DuplicatePanError(ConflictError):
    code = "duplicate_pan"
    message = "A customer with this PAN already exists."


class PossibleDuplicatesError(ConflictError):
    code = "possible_duplicates"
    message = "Customers with the same phone or email already exist. Reuse one, or confirm."


class StaleVersionError(ConflictError):
    code = "stale_version"
    message = "This record was changed by someone else. Reload it and try again."


class DocumentNotReadyError(ConflictError):
    code = "document_not_ready"
    message = "The file has not passed the virus scan yet."


class IdempotencyMismatchError(UnprocessableError):
    code = "idempotency_key_reused"
    message = "This Idempotency-Key was already used with a different request."


class PayloadTooLargeError(AppError):
    status_code = 413
    code = "payload_too_large"
    message = "The file is larger than 10 MB."


class UnsupportedMediaTypeError(AppError):
    status_code = 415
    code = "unsupported_media_type"
    message = "Only PDF, PNG and JPEG files are accepted."
