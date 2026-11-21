"""Housekeeping for the identity tables, run daily as ``python -m app.cli purge-expired``.

Only rows that can no longer do anything are removed, and only after a grace period so a support
investigation still has the recent history. Accepted invitations stay (they record who joined, and
how); the audit log is never touched (it is append-only).
"""

# ruff: noqa: S608
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limit import purge_expired

# Table names and ages below are constants of this module, never user input.
_AGE = "clock_timestamp() - make_interval(days => :days)"

_STATEMENTS: dict[str, tuple[str, int]] = {
    "refresh_tokens": (
        f"DELETE FROM refresh_tokens WHERE expires_at < {_AGE} OR revoked_at < {_AGE}",
        30,
    ),
    "invitations": (
        f"DELETE FROM invitations WHERE (accepted_at IS NULL AND expires_at < {_AGE}) "
        f"OR revoked_at < {_AGE}",
        30,
    ),
    "password_reset_tokens": (
        f"DELETE FROM password_reset_tokens WHERE expires_at < {_AGE} OR used_at < {_AGE}",
        7,
    ),
    "idempotency_keys": (f"DELETE FROM idempotency_keys WHERE created_at < {_AGE}", 7),
}


async def purge_expired_auth_data(session: AsyncSession) -> dict[str, int]:
    """Delete spent tokens and old counters. Returns how many rows went from each table.

    Row level security still applies, so the database role must be allowed to see every
    organization (the owner role with BYPASSRLS, or a superuser), as with ``seed-dev``.
    """
    removed: dict[str, int] = {}
    for table, (statement, days) in _STATEMENTS.items():
        result = await session.execute(text(statement), {"days": days})
        removed[table] = int(result.rowcount or 0)  # type: ignore[attr-defined]
    removed["rate_limits"] = await purge_expired(session, older_than_seconds=24 * 3600)
    await session.commit()
    return removed
