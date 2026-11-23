import asyncio
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.errors import RateLimitedError
from app.core.rate_limit import Rule, consume, hit, purge_expired, rate_key


def fresh_key() -> str:
    return rate_key("test", uuid.uuid4().hex)


# --- keys -------------------------------------------------------------------------------------


def test_keys_never_contain_the_raw_email_or_ip() -> None:
    key = rate_key("login:account", "Someone@Example.com", "203.0.113.9")
    assert key.startswith("login:account:")
    assert "example.com" not in key.lower()
    assert "203.0.113.9" not in key


def test_keys_are_case_insensitive_and_stable() -> None:
    assert rate_key("login", "A@B.com", "1.1.1.1") == rate_key("login", "a@b.com", "1.1.1.1")
    assert rate_key("login", "a@b.com", "1.1.1.1") != rate_key("login", "a@b.com", "1.1.1.2")
    # parts are separated, so ("ab", "c") and ("a", "bc") do not collide
    assert rate_key("x", "ab", "c") != rate_key("x", "a", "bc")


def test_a_huge_hostile_value_cannot_overflow_the_column() -> None:
    assert len(rate_key("login", "x" * 1_000_000)) < 200


def test_an_overlong_scope_is_a_programming_error() -> None:
    with pytest.raises(ValueError, match="too long"):
        rate_key("s" * 300, "x")


# --- counting ---------------------------------------------------------------------------------


async def test_hits_up_to_the_limit_are_allowed_then_blocked(session: AsyncSession) -> None:
    key, rules = fresh_key(), [Rule(limit=3, window_seconds=60)]
    for _ in range(3):
        assert (await hit(session, key, rules)).allowed
    blocked = await hit(session, key, rules)
    assert not blocked.allowed
    assert 1 <= blocked.retry_after <= 60


async def test_keys_are_counted_independently(session: AsyncSession) -> None:
    rules = [Rule(limit=1, window_seconds=60)]
    assert (await hit(session, fresh_key(), rules)).allowed
    assert (await hit(session, fresh_key(), rules)).allowed


async def test_the_strictest_rule_wins_and_its_retry_time_is_reported(
    session: AsyncSession,
) -> None:
    key = fresh_key()
    rules = [Rule(limit=100, window_seconds=60), Rule(limit=2, window_seconds=3600)]
    assert (await hit(session, key, rules)).allowed
    assert (await hit(session, key, rules)).allowed
    blocked = await hit(session, key, rules)
    assert not blocked.allowed
    # The hourly rule is the one that blocked, so the retry time is what is left of the current
    # hour. Windows are aligned to the clock, so this is not always more than a minute: the test
    # has to hold at 12:59:23 as much as at 12:00:05. The same database clock gives the answer.
    left_in_hour = await session.scalar(
        text("SELECT ceil(3600 - mod(extract(epoch FROM clock_timestamp()), 3600))::integer")
    )
    assert left_in_hour is not None
    assert 1 <= blocked.retry_after <= 3600
    assert abs(blocked.retry_after - left_in_hour) <= 1


async def test_a_new_window_starts_a_fresh_count(session: AsyncSession) -> None:
    key, rules = fresh_key(), [Rule(limit=1, window_seconds=1)]
    assert (await hit(session, key, rules)).allowed
    assert not (await hit(session, key, rules)).allowed
    await asyncio.sleep(1.1)
    assert (await hit(session, key, rules)).allowed


async def test_consume_raises_429_with_retry_after(session: AsyncSession) -> None:
    key, rules = fresh_key(), [Rule(limit=1, window_seconds=60)]
    await consume(session, key, rules)
    with pytest.raises(RateLimitedError) as excinfo:
        await consume(session, key, rules)
    assert excinfo.value.status_code == 429
    assert excinfo.value.code == "rate_limited"
    assert int(excinfo.value.headers["Retry-After"]) == excinfo.value.retry_after >= 1


async def test_a_failed_request_cannot_roll_the_counter_back(session: AsyncSession) -> None:
    """A failed login rolls its session back; the attempt must still count."""
    key, rules = fresh_key(), [Rule(limit=1, window_seconds=60)]
    await consume(session, key, rules)
    await session.rollback()  # what happens when the request later fails
    assert not (await hit(session, key, rules)).allowed


async def test_concurrent_requests_cannot_undercount(engine: AsyncEngine) -> None:
    """20 simultaneous attempts against a limit of 5: exactly 5 get through."""
    key, rules = fresh_key(), [Rule(limit=5, window_seconds=60)]

    async def attempt() -> bool:
        async with AsyncSession(engine) as own:
            decision = await hit(own, key, rules)
            await own.commit()
            return decision.allowed

    try:
        results = await asyncio.gather(*(attempt() for _ in range(20)))
        assert sum(results) == 5
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup.execute(
                text("DELETE FROM rate_limits WHERE key LIKE :k"), {"k": f"{key}|%"}
            )
            await cleanup.commit()


# --- cleanup ----------------------------------------------------------------------------------


async def test_purge_removes_only_old_windows(session: AsyncSession) -> None:
    key = fresh_key()
    await session.execute(
        text(
            "INSERT INTO rate_limits (key, window_start, hits) VALUES "
            "(:old, clock_timestamp() - interval '3 days', 4), "
            "(:new, clock_timestamp(), 1)"
        ),
        {"old": f"{key}|old", "new": f"{key}|new"},
    )
    removed = await purge_expired(session, older_than_seconds=24 * 3600)
    assert removed >= 1
    remaining = (
        (
            await session.execute(
                text("SELECT key FROM rate_limits WHERE key LIKE :k"), {"k": f"{key}|%"}
            )
        )
        .scalars()
        .all()
    )
    assert remaining == [f"{key}|new"]
