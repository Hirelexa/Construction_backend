from app.core.errors import AppError, ConflictError


class ApprovalUnavailableError(AppError):
    """Issuance and refunds need an approval workflow; without one they fail closed."""

    status_code = 503
    code = "approval_unavailable"
    message = "No active approval workflow is set up for this. Set one up before continuing."


class StaleVersionError(ConflictError):
    code = "stale_version"
    message = "Someone changed this since you opened it. Reload and try again."
