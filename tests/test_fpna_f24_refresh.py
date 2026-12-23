# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""F24 through the FP&A cash flow forecast and its automatic refresh: the workbook's eight months of
customer collections, kept when the forecast is run again, refreshed by the worker, or the register is
read today. A forecast of a past day never rewrites the shared cash register."""

from decimal import Decimal as D
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.forecast.service import process_pending
from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, call
from tests.test_fpna_treasury_api import run_forecast
from tests.test_sales_plan_calc import EXPECTED
from tests.test_workbook_f24_http import journey

WANT = [D(total) for (_b, _a, _c, total) in EXPECTED.values()]


def collected(forecast: dict[str, Any]) -> list[D]:
    return [D(p["collected"]) for p in forecast["periods"][: len(WANT)]]


async def register(api: AsyncClient, fin: Any) -> list[tuple[str, str, str]]:
    """The project's cash register for the window, as today sees it (this also brings it up to date)."""
    page = await fp.get(
        api, fin, "/cash", ADMIN, start="2026-10-01", end="2028-12-31", scope="project",
        direction="in", limit=100,
    )  # fmt: skip
    return sorted((c["obligation_key"], c["stage"], c["amount"]) for c in page["items"])


async def test_a_historical_fpna_forecast_keeps_all_eight_workbook_months_and_never_rewrites_the_register(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    j = await journey(api, session, app_role)
    fin = j["fin"]
    ids = {"fin": fin, "account": j["account"]["id"]}
    over = {"as_of": "2026-11-01", "start": "2026-11-01", "months": 12}
    first = await run_forecast(api, session, app_role, ids, **over)
    assert collected(first) == WANT
    # today's view of the register (the rolling view): planned lines that became real leave it
    today = await register(api, fin)
    # the same historical request again, and after the register was read today: the same eight months
    second = await run_forecast(api, session, app_role, ids, **over)
    assert collected(second) == WANT
    assert second["id"] == first["id"]  # identical inputs, identical result
    assert await register(api, fin) == today  # a pinned run did not rewrite the shared register
    # the worker's automatic refresh of the historical forecast follows its parent, same eight months
    head = await fp.get(api, fin, "/forecasts", ADMIN, scope="project", limit=1)
    assert head["items"][0]["id"] == second["id"]
    async with inv.tamper(session, app_role):
        await process_pending(session)
    page = await fp.get(api, fin, "/forecasts", ADMIN, scope="project", limit=20)
    pinned = [f for f in page["items"] if f["data"]["as_of"] == "2026-11-01"]
    assert pinned
    for f in pinned:
        assert collected(f) == WANT, f["id"]
    # a rolling forecast (as of today) is separate and still answers from today's register
    rolling = await run_forecast(api, session, app_role, ids, start="2026-11-01", months=12)
    assert rolling["data"]["as_of"] == str(fp.TODAY)
    assert collected(rolling) != WANT  # today's overdue and actual treatment, not the workbook
    assert (
        await call(api, "GET", fin.path(f"/fpna/forecasts/{first['id']}"), ADMIN)
    ).status_code == 200
    assert (
        collected(await fp.get(api, fin, f"/forecasts/{first['id']}", ADMIN)) == WANT
    )  # the historical snapshot is never overwritten
