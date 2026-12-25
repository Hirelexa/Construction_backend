# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""A forecast asked for a past cutoff stays at that cutoff however often it is recalculated, and whatever
today's date is. Rolling forecasts roll; historical ones are pinned; the first snapshot never changes."""

import uuid
from datetime import date
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import today_in
from app.modules.forecast.interface import refresh_forecasts
from app.modules.forecast.service import process_pending
from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, call, ok
from tests.test_workbook_f24_http import assert_workbook, journey, matrix, run_forecast_job


async def latest(api: AsyncClient, fin: Any, scenario: str) -> dict[str, Any]:
    return dict(
        await ok(
            await call(
                api,
                "GET",
                fin.path("/cashflow-forecasts/latest"),
                ADMIN,
                params={"scenario_id": scenario},
            )
        )
    )


async def worker(session: AsyncSession, app_role: AppRole) -> None:
    async with inv.tamper(session, app_role):
        await process_pending(session)


async def change_a_source(api: AsyncClient, fin: Any) -> None:
    head = await fs.head(api, fin, name=f"Head {uuid.uuid4().hex[:8]}")
    await fs.expense(api, fin, head["id"], "1000.00", day=date(2026, 12, 20))


async def test_the_same_historical_cutoff_gives_the_same_months_on_any_day_and_after_any_refresh(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    j = await journey(api, session, app_role)
    fin = j["fin"]
    first = await run_forecast_job(api, session, app_role, j)
    original = await matrix(api, fin, first["result_id"])
    assert_workbook(original)
    # sources change; the worker refreshes (as it does, by itself) on real days of any date
    for today in (date(2026, 12, 23), date(2027, 3, 15), date(2028, 1, 1)):
        await change_a_source(api, fin)
        async with inv.tamper(session, app_role):
            queued = await refresh_forecasts(session, fin.org, fin.project, today=today)
            await session.commit()
        assert queued == 1
        await worker(session, app_role)
        again = await latest(api, fin, j["scenario"]["id"])
        assert again["id"] != first["result_id"]
        assert again["as_of"] == "2026-11-01", today  # a historical cutoff is never moved to today
        assert_workbook(await matrix(api, fin, again["id"]))
    # the first snapshot is unchanged
    assert await matrix(api, fin, first["result_id"]) == original


@pytest.mark.parametrize("today", [date(2026, 12, 23), date(2027, 2, 10), date(2027, 8, 1)])
async def test_a_rolling_forecast_rolls_with_the_day(
    today: date, api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    j = await journey(api, session, app_role)
    fin = j["fin"]
    async with inv.tamper(session, app_role):
        real = await session.scalar(
            text("select (now() at time zone timezone)::date from projects where id = :p"),
            {"p": fin.project},
        )
    # asked for the day it is calculated: a rolling forecast
    job = await run_forecast_job(api, session, app_role, j, as_of=str(real))
    first = await ok(
        await call(api, "GET", fin.path(f"/cashflow-forecasts/{job['result_id']}"), ADMIN)
    )
    assert first["as_of"] == str(real)
    await change_a_source(api, fin)
    async with inv.tamper(session, app_role):
        assert await refresh_forecasts(session, fin.org, fin.project, today=today) == 1
        queued = await session.scalar(
            text(
                "select params->>'as_of' from forecast_jobs where project_id = :p"
                " order by sequence desc limit 1"
            ),
            {"p": fin.project},
        )
        await session.commit()
    assert queued == str(today)  # a rolling forecast follows the day it is recalculated on


async def test_the_old_behaviour_is_what_broke_the_months(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The defect, reproduced: treat every forecast as rolling (the old code did) and a recalculation
    moves a past cutoff to today, so the earlier months of the matrix change."""
    from app.modules.forecast import interface

    j = await journey(api, session, app_role)
    fin = j["fin"]
    first = await run_forecast_job(api, session, app_role, j)
    assert_workbook(await matrix(api, fin, first["result_id"]))
    project_day = today_in(
        "Asia/Kolkata"
    )  # the project's calendar day, whatever hour the test runs at
    monkeypatch.setattr(interface, "is_rolling", lambda *a, **k: True)
    await change_a_source(api, fin)
    async with inv.tamper(session, app_role):
        await refresh_forecasts(session, fin.org, fin.project, today=project_day)
        await session.commit()
    await worker(session, app_role)
    moved = await latest(api, fin, j["scenario"]["id"])
    assert moved["as_of"] == str(project_day)
    seen = await matrix(api, fin, moved["id"])
    assert seen.get(("2026-11", "booking"), 0) == 0  # November is gone, as the frontend saw
    with pytest.raises(AssertionError):
        assert_workbook(seen)


async def test_a_historical_forecast_is_compared_with_what_was_really_collected(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    j = await journey(api, session, app_role)
    fin = j["fin"]
    job = await run_forecast_job(api, session, app_role, j)
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    await fs.raise_invoice(api, fin, booking, "300000.00", days=10)
    await fs.pay(api, fin, booking, "300000.00", day=date(2026, 11, 15), auto_allocate=True)
    cmp_ = await ok(
        await call(
            api,
            "GET",
            fin.path("/fpna/forecast-comparison"),
            ADMIN,
            params={"forecast_id": job["result_id"]},
        )
    )
    assert cmp_["kind"] == "historical"
    nov = next(m for m in cmp_["months"] if m["month"] == "2026-11")
    assert nov["forecast"] == "5252075.00"
    assert nov["actual"] == "300000.00"
    assert nov["difference"] == "-4952075.00"
    # asking again changes nothing: the forecast is not touched by being compared
    assert_workbook(await matrix(api, fin, job["result_id"]))
