"""One error shape for the whole API.

Every failure is returned as ``{"error": {"code", "message", "details", "request_id"}}``.
Raise an ``AppError`` subclass from services; handlers translate everything else.
"""

import logging
from typing import Any, ClassVar, cast

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)


class ErrorBody(BaseModel):
    code: str
    message: str
    details: list[dict[str, Any]] | None = None
    request_id: str


class ErrorResponse(BaseModel):
    """OpenAPI model for error responses."""

    error: ErrorBody


class AppError(Exception):
    status_code = 500
    code = "internal_error"
    message = "Something went wrong."
    # Headers every response of this error type carries, e.g. WWW-Authenticate on a 401.
    default_headers: ClassVar[dict[str, str]] = {}

    def __init__(
        self,
        message: str | None = None,
        *,
        details: list[dict[str, Any]] | None = None,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(message or self.message)
        self.message = message or self.message
        self.details = details
        self.headers = {**self.default_headers, **(headers or {})}


class UnauthorizedError(AppError):
    """Not authenticated (no, bad or expired credentials)."""

    status_code = 401
    code = "unauthorized"
    message = "Authentication is required."
    default_headers: ClassVar[dict[str, str]] = {"WWW-Authenticate": "Bearer"}


class ForbiddenError(AppError):
    """Authenticated, but not allowed to do this."""

    status_code = 403
    code = "forbidden"
    message = "You do not have permission to do this."


class RateLimitedError(AppError):
    status_code = 429
    code = "rate_limited"
    message = "Too many requests. Try again later."

    def __init__(self, retry_after: int, message: str | None = None):
        super().__init__(message, headers={"Retry-After": str(max(1, retry_after))})
        self.retry_after = max(1, retry_after)


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"
    message = "The requested resource was not found."


class ConflictError(AppError):
    status_code = 409
    code = "conflict"
    message = "The request conflicts with the current state of the resource."


class LockedPeriodError(ConflictError):
    """The month is closed for financial planning: nothing in it changes until it is reopened."""

    code = "locked_period"
    message = "That period is closed. Ask for it to be reopened or use an open-period adjustment."


class UnprocessableError(AppError):
    status_code = 422
    code = "unprocessable"
    message = "The request could not be processed."


def _response(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    details: list[dict[str, Any]] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    request_id = getattr(request.state, "request_id", "-")
    body = ErrorResponse(
        error=ErrorBody(code=code, message=message, details=details, request_id=request_id)
    )
    return JSONResponse(
        status_code=status_code,
        content=body.model_dump(),
        headers={**(headers or {}), "X-Request-ID": request_id},
    )


async def _handle_app_error(request: Request, exc: Exception) -> JSONResponse:
    err = cast(AppError, exc)
    return _response(request, err.status_code, err.code, err.message, err.details, err.headers)


async def _handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    exc = cast(RequestValidationError, exc)
    details = [
        {
            "field": ".".join(str(part) for part in err["loc"]),
            "message": err["msg"],
            "type": err["type"],
        }
        for err in exc.errors()
    ]
    return _response(request, 422, "validation_error", "Request validation failed.", details)


async def _handle_http_exception(request: Request, exc: Exception) -> JSONResponse:
    http_exc = cast(StarletteHTTPException, exc)
    code = {404: "not_found", 405: "method_not_allowed"}.get(http_exc.status_code, "http_error")
    return _response(request, http_exc.status_code, code, str(http_exc.detail))


def _locked_period(exc: BaseException | None) -> str | None:
    """The database refuses a write into a closed month with ``locked_period: <words>``."""
    while exc is not None:
        text = str(getattr(exc, "orig", exc))
        if "locked_period:" in text:
            return text.split("locked_period:", 1)[1].strip().split("\n")[0][:300]
        exc = exc.__cause__ or exc.__context__
    return None


async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
    words = _locked_period(exc)
    if words is not None:
        return _response(request, 409, "locked_period", words)
    logger.exception("Unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
    response = _response(request, 500, "internal_error", AppError.message)
    # A 500 is built outside the CORS middleware, so the browser would hide its real status and
    # call it a network failure; give it the same headers a normal answer to this origin gets.
    origin = request.headers.get("origin")
    if origin and origin in getattr(request.app.state, "cors_origins", ()):
        response.headers["access-control-allow-origin"] = origin
        response.headers["access-control-allow-credentials"] = "true"
        response.headers.append("vary", "Origin")
    return response


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _handle_app_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
    app.add_exception_handler(Exception, _handle_unexpected)
