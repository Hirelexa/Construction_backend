"""The one clock the application reads, and the calendar of a project.

Timestamps are stored in UTC and come from ``utcnow()``. A **business date** (an invoice's due
date, an overdue day, a month that has ended, a forecast's cutoff, a budget month, a period
close, the calendar day of an approval deadline) is the date *in the project's own timezone*,
never the server's local date and not UTC: ``today_in(zone)``. Tests move the clock with
``set_clock`` to check the boundaries (23:59, 00:00 and 05:29/05:30 around the Indian day,
month ends, fiscal year ends, a leap day) without waiting for them.
"""

from collections.abc import Callable
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_ZONE = "Asia/Kolkata"
_clock: Callable[[], datetime] | None = None


def utcnow() -> datetime:
    return _clock() if _clock is not None else datetime.now(UTC)


def set_clock(clock: Callable[[], datetime] | None) -> None:
    """For tests: ``set_clock(lambda: aware_datetime)``; ``set_clock(None)`` restores the clock."""
    global _clock
    _clock = clock


def today_in(zone: str | None) -> date:
    try:
        tz = ZoneInfo(zone or DEFAULT_ZONE)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo(DEFAULT_ZONE)
    return utcnow().astimezone(tz).date()
