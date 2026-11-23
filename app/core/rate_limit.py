"""Rate limiting with window counters stored in Postgres.

A shared store is required: an in-memory limiter is bypassed as soon as there is more than one
worker (docs/AUTH_REQUIREMENTS.md section 9). Each key has one counter per rule window; every hit
is a single atomic upsert, so concurrent requests cannot undercount.

Throttling, not lockout: a hard lock lets an attacker lock a real user out on purpose. Layered rules
(for example 5 per minute, 20 per 15 minutes, 100 per day) give the same escalating back-off.
"""

import hashlib
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import DateTime, Integer, String, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.errors import RateLimitedError
from app.db.base import Base

MAX_KEY_LENGTH = 190  # the column is 200; the rest is the window suffix


class RateLimit(Base):
    __tablename__ = "rate_limits"

    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    hits: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")


@dataclass(frozen=True)
class Rule:
    """At most ``limit`` hits per ``window_seconds``."""

    limit: int
    window_seconds: int


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after: int  # seconds until the blocking window ends; 0 when allowed


def rate_key(scope: str, *parts: str) -> str:
    """Build a key such as ``login:account:<hash>``.

    The variable parts (email, IP) are hashed, so the table never stores an email address and a long
    or hostile value cannot overflow the column.
    """
    digest = hashlib.sha256("\x1f".join(parts).lower().encode("utf-8")).hexdigest()[:32]
    key = f"{scope}:{digest}"
    if len(key) > MAX_KEY_LENGTH:
        raise ValueError("rate limit scope is too long")
    return key


_HIT = text(
    """
    INSERT INTO rate_limits (key, window_start, hits)
    VALUES (
      :key,
      to_timestamp(floor(extract(epoch FROM clock_timestamp()) / CAST(:win AS double precision))
                   * CAST(:win AS double precision)),
      1
    )
    ON CONFLICT (key, window_start) DO UPDATE SET hits = rate_limits.hits + 1
    RETURNING
      hits,
      ceil(extract(epoch FROM (window_start + make_interval(secs => CAST(:win AS double precision))
                               - clock_timestamp())))::integer AS retry_after
    """
)


async def hit(session: AsyncSession, key: str, rules: list[Rule]) -> Decision:
    """Count one hit against every rule. Does not commit (see ``consume``)."""
    allowed = True
    retry_after = 0
    for rule in rules:
        row = (
            await session.execute(
                _HIT, {"key": f"{key}|{rule.window_seconds}", "win": float(rule.window_seconds)}
            )
        ).one()
        if row.hits > rule.limit:
            allowed = False
            retry_after = max(retry_after, row.retry_after)
    return Decision(allowed=allowed, retry_after=retry_after)


async def consume(session: AsyncSession, key: str, rules: list[Rule]) -> None:
    """Count a hit, commit it, and raise ``RateLimitedError`` when a rule is exceeded.

    This is the one deliberate exception to "only services commit": the counter must outlive a
    request that later fails and rolls back (a failed login is exactly what has to be counted).
    Call it first in the request, before any other writes, because the commit includes them.
    """
    decision = await hit(session, key, rules)
    await session.commit()
    if not decision.allowed:
        raise RateLimitedError(decision.retry_after)


async def purge_expired(session: AsyncSession, *, older_than_seconds: int) -> int:
    """Delete counters whose window ended long ago. For a scheduled job; the caller commits."""
    result = await session.execute(
        text(
            "DELETE FROM rate_limits "
            "WHERE window_start < "
            "clock_timestamp() - make_interval(secs => CAST(:age AS double precision))"
        ),
        {"age": float(older_than_seconds)},
    )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]
