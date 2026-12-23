# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Forecast calculation versions: every new snapshot keeps how it was made; a repeat with the same cutoff,
scenario and records is the same figures; a recalculation follows its parent and never changes it; a snapshot
from before versions are kept says so."""

import uuid
from datetime import date
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.forecast.service import process_pending
from tests import finance_support as fs
from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, VIEWER, call, ok
from tests.test_fpna_treasury_api import run_forecast
from tests.test_workbook_f24_http import assert_workbook, journey, matrix, run_forecast_job


async def version(api: AsyncClient, fin: Any, forecast_id: str) -> dict[str, Any]:
    return dict(
        await ok(await call(api, "GET", fin.path(f"/fpna/forecast-versions/{forecast_id}"), ADMIN))
    )


async def worker(session: AsyncSession, app_role: AppRole) -> None:
    async with inv.tamper(session, app_role):
        await process_pending(session)


async def an_expense(api: AsyncClient, fin: Any) -> None:
    head = await fs.head(api, fin, name=f"Head {uuid.uuid4().hex[:8]}")
    await fs.expense(api, fin, head["id"], "1000.00", day=date(2026, 12, 20))


async def test_a_collection_forecast_keeps_how_it_was_made_and_repeats_exactly(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    j = await journey(api, session, app_role)
    fin = j["fin"]
    first = await run_forecast_job(api, session, app_role, j)
    v = await version(api, fin, first["result_id"])
    assert v["version_known"] is True
    assert v["kind"] == "collections"
    assert v["engine_version"] == "cashflow-forecast/4"
    assert v["as_of"] == "2026-11-01"
    assert v["pinned"] is True
    assert v["scenario_id"] == j["scenario"]["id"]
    assert v["trigger"] == "manual"
    assert v["parent_id"] is None
    assert v["source_fingerprint"]
    assert v["assumptions"]["as_of"] == "2026-11-01"
    # the same request again is the same snapshot, so the same figures, and comparing it with itself is identical
    again = await run_forecast_job(api, session, app_role, j)
    assert again["result_id"] == first["result_id"]
    same = await ok(
        await call(
            api,
            "GET",
            fin.path("/fpna/forecast-versions/compare"),
            ADMIN,
            params={"left": first["result_id"], "right": again["result_id"]},
        )
    )
    assert same["identical"] is True
    assert same["same_engine"] is True
    # a source changes; a recalculation of the same cutoff follows the first and leaves it alone
    await an_expense(api, fin)
    asked = await ok(
        await call(
            api,
            "POST",
            fin.path(f"/fpna/forecast-versions/{first['result_id']}/recalculate"),
            ADMIN,
            headers={"Idempotency-Key": uuid.uuid4().hex},
        ),
        202,
    )
    assert asked["queued"] is True
    assert asked["as_of"] == "2026-11-01"
    await worker(session, app_role)
    page = await ok(
        await call(
            api, "GET", fin.path("/fpna/forecast-versions"), ADMIN, params={"kind": "collections"}
        )
    )
    items = page["items"]
    child = next(i for i in items if i["parent_id"] == first["result_id"])
    assert child["trigger"] == "recalculation"
    assert child["as_of"] == "2026-11-01"
    assert child["source_fingerprint"] != v["source_fingerprint"]  # the records moved
    assert child["forecast_id"] != first["result_id"]
    assert await version(api, fin, first["result_id"]) == v  # the original is untouched
    assert_workbook(await matrix(api, fin, child["forecast_id"]))  # and the months still match
    diff = await ok(
        await call(
            api,
            "GET",
            fin.path("/fpna/forecast-versions/compare"),
            ADMIN,
            params={"left": first["result_id"], "right": child["forecast_id"]},
        )
    )
    assert diff["same_cutoff"] is True
    assert diff["same_scenario"] is True
    assert diff["same_source_fingerprint"] is False
    assert (
        diff["identical"] is True
    )  # an expense does not move collections: the figures are the same


async def test_a_snapshot_from_before_versions_is_reported_as_unknown(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    j = await journey(api, session, app_role)
    fin = j["fin"]
    job = await run_forecast_job(api, session, app_role, j)
    async with inv.tamper(session, app_role):
        await session.execute(
            text("delete from forecast_versions where forecast_id = :f"), {"f": job["result_id"]}
        )
    v = await version(api, fin, job["result_id"])
    assert v["version_known"] is False
    assert v["engine_version"] is None
    assert v["note"]
    assert v["as_of"] == "2026-11-01"  # what the snapshot itself knows is still shown
    other = await run_forecast_job(api, session, app_role, j, as_of="2026-11-02")
    cmp_ = await ok(
        await call(
            api,
            "GET",
            fin.path("/fpna/forecast-versions/compare"),
            ADMIN,
            params={"left": job["result_id"], "right": other["result_id"]},
        )
    )
    assert cmp_["same_engine"] is None  # unknown is not "equal" and not "different"
    assert cmp_["same_cutoff"] is False


async def test_a_planning_forecast_is_versioned_too_and_a_refresh_follows_its_parent(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    first = await run_forecast(api, session, app_role, ids)
    v = await version(api, fin, first["id"])
    assert v["kind"] == "planning"
    assert v["engine_version"] == "fpna-forecast/3"
    assert v["trigger"] == "manual"
    head = await fs.head(api, fin)
    await fs.expense(api, fin, head["id"], "25000.00", day=fp.TODAY)
    await worker(session, app_role)  # the worker refreshes it by itself
    page = await ok(
        await call(
            api, "GET", fin.path("/fpna/forecast-versions"), ADMIN, params={"kind": "planning"}
        )
    )
    auto = [i for i in page["items"] if i["trigger"] == "automatic"]
    assert len(auto) == 1
    assert auto[0]["parent_id"] == first["id"]
    assert auto[0]["as_of"] == first["data"]["as_of"]
    diff = await ok(
        await call(
            api,
            "GET",
            fin.path("/fpna/forecast-versions/compare"),
            ADMIN,
            params={"left": first["id"], "right": auto[0]["forecast_id"]},
        )
    )
    assert diff["identical"] is False  # the expense moved the outflow
    assert any("operating_out" in d["key"] for d in diff["differences"])
    kind_mix = await call(
        api,
        "GET",
        fin.path("/fpna/forecast-versions/compare"),
        ADMIN,
        params={"left": first["id"], "right": str(uuid.uuid4())},
    )
    assert kind_mix.status_code == 404


async def recalc(api: AsyncClient, fin: Any, fid: str, who: str, key: str | None = None) -> Any:
    return await call(
        api, "POST", fin.path(f"/fpna/forecast-versions/{fid}/recalculate"), who,
        headers={"Idempotency-Key": key or uuid.uuid4().hex},
    )  # fmt: skip


async def test_recalculation_is_idempotent_coalesced_authorized_and_project_bound(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    first = await run_forecast(api, session, app_role, ids)
    # the same key is the same answer and one queued run; a different key while it waits joins it
    key = uuid.uuid4().hex
    a = await recalc(api, fin, first["id"], ADMIN, key)
    b = await recalc(api, fin, first["id"], ADMIN, key)
    assert (a.status_code, b.status_code) == (202, 202)
    assert a.json() == b.json()
    assert a.json()["queued"] is True
    c = await recalc(api, fin, first["id"], ADMIN)
    assert c.status_code == 202
    assert c.json()["queued"] is False
    await worker(session, app_role)
    # nothing moved, so the same inputs are the same snapshot: no copy is made
    page = await ok(
        await call(
            api, "GET", fin.path("/fpna/forecast-versions"), ADMIN, params={"kind": "planning"}
        )
    )
    assert [i for i in page["items"] if i["parent_id"] == first["id"]] == []
    # a source moves; asking again then makes exactly one new snapshot that follows the first
    head = await fs.head(api, fin)
    await fs.expense(api, fin, head["id"], "25000.00", day=fp.TODAY)
    assert (await recalc(api, fin, first["id"], ADMIN)).json()["queued"] is True
    await worker(session, app_role)
    page = await ok(
        await call(
            api, "GET", fin.path("/fpna/forecast-versions"), ADMIN, params={"kind": "planning"}
        )
    )
    assert len([i for i in page["items"] if i["parent_id"] == first["id"]]) == 1
    assert (await version(api, fin, first["id"]))[
        "trigger"
    ] == "manual"  # the original stays as made
    # the person who may only read forecasts cannot ask for a recalculation
    assert (await recalc(api, fin, first["id"], VIEWER)).status_code == 403
    # a forecast of another project, or one that does not exist, is not found
    other = await call(api, "POST", "/projects", ADMIN, json={"code": "zz9", "name": "Other"})
    for fid in (str(uuid.uuid4()),):
        assert (await recalc(api, fin, fid, ADMIN)).status_code == 404
    pid = other.json()["id"]
    cross = await call(
        api, "POST", f"/projects/{pid}/fpna/forecast-versions/{first['id']}/recalculate", ADMIN,
        headers={"Idempotency-Key": uuid.uuid4().hex},
    )  # fmt: skip
    assert cross.status_code == 404
