from app.core.errors import AppError


class UnsupportedMediaTypeError(AppError):
    status_code = 415
    code = "unsupported_media_type"
    message = "Only PDF, PNG and JPEG files are accepted."


class PayloadTooLargeError(AppError):
    status_code = 413
    code = "payload_too_large"
    message = "The file is larger than 5 MB."


class IdempotencyKeyReusedError(AppError):
    status_code = 409
    code = "idempotency_key_reused"
    message = "This Idempotency-Key was already used for a different request."
