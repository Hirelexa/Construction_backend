# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Business dates follow the project's calendar (Asia/Kolkata here), never the server's or UTC. The clock is
moved to the instants around the Indian midnight (23:59, 00:00, 00:01, 05:29 and 05:30 IST: the last two are
the two sides of UTC midnight), across a month end, the fiscal year end and a leap day. Timestamps stay UTC."""

from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import set_clock, today_in
from app.modules.fpna.automation import run_scheduled
from tests import finance_support as fs
from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, call, key

IST = "+05:30"
# (name, the last local day, the first local day)
BOUNDARIES = (
    ("month_end", date(2026, 12, 31), date(2027, 1, 1)),
    ("fiscal_year_end", date(2027, 3, 31), date(2027, 4, 1)),
    ("leap_day", date(2028, 2, 29), date(2028, 3, 1)),
    ("day_before_leap_day", date(2028, 2, 28), date(2028, 2, 29)),
)


@pytest.fixture
def at() -> Iterator[Callable[[str], datetime]]:
    def go(local: str) -> datetime:
        moment = datetime.fromisoformat(f"{local}{IST}").astimezone(UTC)
        set_clock(lambda: moment)
        return moment

    yield go
    set_clock(None)


@pytest.mark.parametrize(("name", "last", "first"), BOUNDARIES, ids=[b[0] for b in BOUNDARIES])
def test_the_project_day_changes_at_indian_midnight_not_at_utc_midnight(
    name: str, last: date, first: date, at: Callable[[str], datetime]
) -> None:
    for clock, local_day in (
        (f"{last} 23:59", last),
        (f"{first} 00:00", first),
        (f"{first} 00:01", first),
        (f"{first} 05:29", first),  # still the day before in UTC
        (f"{first} 05:30", first),  # UTC midnight: nothing changes for the project
    ):
        moment = at(clock)
        assert today_in("Asia/Kolkata") == local_day, clock
        assert moment.tzinfo is UTC  # a stored timestamp is UTC
    at(f"{first} 00:01")
    assert today_in("UTC") == last  # the UTC date is a day behind: the skew the old code mixed up
    assert today_in("America/Los_Angeles") == last  # another project calendar is independent


@pytest.mark.parametrize(
    ("name", "last", "first"), BOUNDARIES[:3], ids=[b[0] for b in BOUNDARIES[:3]]
)
async def test_payment_due_dates_follow_the_project_day(
    name: str, last: date, first: date, api: AsyncClient, session: AsyncSession, app_role: AppRole,
    at: Callable[[str], datetime],
) -> None:  # fmt: skip
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    booking = await fs.booking(session, app_role, fin, "A-0101", price="1000000.00")
    at(f"{last} 23:59")
    ok = await call(
        api,
        "POST",
        fin.path("/invoices"),
        ADMIN,
        headers=key(),
        json={
            "booking_id": booking,
            "amount": "1000.00",
            "due_date": str(last),
            "tax_percent": "0",
        },
    )
    assert ok.status_code == 201, ok.text  # due today (the last local day) is fine at 23:59
    at(f"{first} 00:01")
    late = await call(
        api,
        "POST",
        fin.path("/invoices"),
        ADMIN,
        headers=key(),
        json={
            "booking_id": booking,
            "amount": "1000.00",
            "due_date": str(last),
            "tax_percent": "0",
        },
    )
    assert (
        late.status_code == 422
    )  # the same date is yesterday on the project's calendar, though UTC says today
    assert "before today" in late.text
    today_ok = await call(
        api,
        "POST",
        fin.path("/invoices"),
        ADMIN,
        headers=key(),
        json={
            "booking_id": booking,
            "amount": "1000.00",
            "due_date": str(first),
            "tax_percent": "0",
        },
    )
    assert today_ok.status_code == 201, today_ok.text
    at(f"{first} 05:30")  # UTC midnight changes nothing for the project
    again = await call(
        api,
        "POST",
        fin.path("/invoices"),
        ADMIN,
        headers=key(),
        json={
            "booking_id": booking,
            "amount": "1000.00",
            "due_date": str(last),
            "tax_percent": "0",
        },
    )
    assert again.status_code == 422


@pytest.mark.parametrize(
    ("name", "last", "first"), BOUNDARIES[:3], ids=[b[0] for b in BOUNDARIES[:3]]
)
async def test_a_month_is_unused_and_past_only_from_the_first_local_instant_after_it(
    name: str, last: date, first: date, api: AsyncClient, session: AsyncSession, app_role: AppRole,
    at: Callable[[str], datetime],
) -> None:  # fmt: skip
    """Budget availability, carry-forward eligibility and the scheduled automation all ask the same question:
    has this month ended on the project's calendar? Not at 23:59 on its last day; yes at 00:00 the next day."""
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    fiscal = date(last.year if last.month >= 4 else last.year - 1, 4, 1)
    await fp.active_plan(api, ids, fp.plan_input(ids, annual="12000000.00", fiscal=fiscal))
    month = f"{last:%Y-%m}"

    async def run(clock: str) -> dict[str, Any]:
        at(clock)
        r = await call(
            api,
            "POST",
            fp.path(fin, "/automation/runs"),
            PM,
            headers=key(),
            json={"rules": ["unused_budget"], "month": month},
        )
        assert r.status_code == 202, r.text
        return dict(r.json()["items"][0])

    before = await run(f"{last} 23:59")
    assert (
        before["created"] == 0
    )  # the month has not ended yet: nothing is "unused" or eligible to carry
    after = await run(f"{first} 00:00")
    assert after["created"] == 1  # it has ended on the project's calendar: one recommendation
    again = await run(f"{first} 05:30")
    assert (again["created"], again["duplicates_skipped"]) == (
        0,
        1,
    )  # UTC midnight neither adds nor repeats


async def test_the_scheduled_automation_period_is_the_projects_month(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, at: Callable[[str], datetime]
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    await fp.active_plan(
        api, ids, fp.plan_input(ids, annual="12000000.00", fiscal=date(2026, 4, 1))
    )

    async def periods() -> set[str]:
        async with inv.tamper(session, app_role):
            rows = await session.execute(
                text("select distinct period from fpna_automation_runs where project_id = :p"),
                {"p": fin.project},
            )
            return {r[0] for r in rows}

    async def worker() -> dict[str, int]:
        async with inv.tamper(session, app_role):
            return await run_scheduled(session)

    at("2026-12-31 23:59")
    first = await worker()
    assert first["rules_run"] >= 11
    assert await periods() == {"2026-12"}
    at("2027-01-01 00:01")  # the project's new month starts at Indian midnight
    second = await worker()
    assert second["rules_run"] >= 11
    assert await periods() == {"2026-12", "2027-01"}
    at("2027-01-01 05:29")
    assert (await worker())["rules_run"] == 0  # same month, same run
    at("2027-01-01 05:30")  # UTC midnight
    assert (await worker())["rules_run"] == 0


async def test_a_forecast_is_historical_once_its_cutoff_is_before_the_project_day(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, at: Callable[[str], datetime]
) -> None:
    from tests.test_fpna_treasury_api import run_forecast

    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    at("2026-12-31 23:59")
    rolling = await run_forecast(
        api, session, app_role, ids, as_of="2026-12-31", start="2026-12-01", months=3
    )
    v = (await call(api, "GET", fin.path(f"/fpna/forecast-versions/{rolling['id']}"), ADMIN)).json()
    assert v["pinned"] is False  # today on the project's calendar: a rolling forecast
    at("2027-01-01 00:01")
    again = await run_forecast(
        api,
        session,
        app_role,
        ids,
        as_of="2026-12-31",
        start="2026-12-01",
        months=3,
        reserve="1.00",
    )
    w = (await call(api, "GET", fin.path(f"/fpna/forecast-versions/{again['id']}"), ADMIN)).json()
    assert w["pinned"] is True  # the same cutoff is now yesterday: historical, whatever UTC says
    assert w["as_of"] == "2026-12-31"


async def test_an_action_centre_deadline_counts_in_project_days(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, at: Callable[[str], datetime]
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    await fp.active_plan(
        api, ids, fp.plan_input(ids, annual="12000000.00", fiscal=date(2026, 4, 1))
    )
    at("2026-12-31 23:59")
    await call(
        api,
        "POST",
        fp.path(fin, "/automation/runs"),
        PM,
        headers=key(),
        json={"rules": ["month_end"], "month": "2026-12"},
    )
    async with inv.tamper(session, app_role):
        due = await session.scalar(
            text(
                "select due_on from planning_exceptions where project_id = :p and code = 'fpna_auto_month_end'"
            ),
            {"p": fin.project},
        )
    assert due == date(2027, 1, 2)  # two project days after 31 December, not after the UTC day
    assert today_in("Asia/Kolkata") + timedelta(days=2) == due
