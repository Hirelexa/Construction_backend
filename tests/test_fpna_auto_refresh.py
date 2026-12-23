# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""A change of any source the forecast reads produces a fresh forecast on the next worker pass, with no
one pressing Recalculate: stale indicator, one refresh job however many changes, source versions kept."""

import uuid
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
from tests.sp_support import ADMIN, VIEWER
from tests.test_fpna_treasury_api import TODAY, run_forecast


async def freshness(api: AsyncClient, ids: dict[str, Any], forecast: str) -> dict[str, Any]:
    return dict(await fp.get(api, ids["fin"], f"/forecasts/{forecast}/freshness", VIEWER))


async def worker(session: AsyncSession, app_role: AppRole) -> dict[str, int]:
    async with inv.tamper(session, app_role):
        return await process_pending(session)


async def current(api: AsyncClient, ids: dict[str, Any]) -> dict[str, Any]:
    """The snapshot that still matches the records (snapshots made in one instant have no order)."""
    page = await fp.get(api, ids["fin"], "/forecasts", ADMIN, scope="project")
    fresh = [i for i in page["items"] if (await freshness(api, ids, i["id"]))["stale"] is False]
    assert len(fresh) == 1
    return dict(fresh[0])


async def test_a_source_change_makes_a_fresh_forecast_without_recalculate(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    first = await run_forecast(api, session, app_role, ids)
    assert (await freshness(api, ids, first["id"]))["stale"] is False
    again = await worker(session, app_role)  # nothing moved: nothing is queued
    assert again["fpna_refreshed"] == 0

    head = await fs.head(api, fin)
    await fs.expense(api, fin, head["id"], "25000.00", day=TODAY)
    stale = await freshness(api, ids, first["id"])
    assert stale["stale"] is True
    assert stale["stale_projects"] == [str(fin.project)]

    first_pass = await worker(session, app_role)  # the scheduled worker, nobody asked
    assert first_pass["fpna_refreshed"] == 1
    assert first_pass["fpna_done"] >= 1
    fresh = await current(api, ids)
    assert fresh["id"] != first["id"]
    assert (await freshness(api, ids, fresh["id"]))["stale"] is False
    assert (await freshness(api, ids, first["id"]))["stale"] is True  # the old snapshot says so
    assert (await worker(session, app_role))["fpna_refreshed"] == 0  # and it settles

    # a burst of changes is one job
    for _ in range(3):
        await fs.expense(api, fin, head["id"], "100.00", day=TODAY)
    burst = await worker(session, app_role)
    assert burst["fpna_refreshed"] == 1
    async with inv.tamper(session, app_role):
        jobs = await session.scalar(
            text(
                "select count(*) from fpna_jobs where project_id = :p and state = 'succeeded'"
                " and requested_by is null"
            ),
            {"p": fin.project},
        )
    assert jobs == 2  # one per settled change, not one per record
    assert uuid.UUID(fresh["id"])


async def test_the_other_sources_a_forecast_reads_each_move_its_stamp(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    first = await run_forecast(api, session, app_role, ids)
    seen = {await fp.fingerprint_of(session, app_role, fin.org, fin.project)}
    changes = {
        "bank adjustment": (
            "insert into bank_adjustments (organization_id, bank_account_id, kind, amount, adj_date)"
            " values (:o, :a, 'charges', 10, :d)"
        ),
        "investment": (
            "insert into investments (organization_id, project_id, kind, source_name, amount, invested_on)"
            " values (:o, :p, 'equity', 'F', 1000, :d)"
        ),
    }
    for name, sql in changes.items():
        await fp.sql(session, app_role, sql, o=fin.org, p=fin.project, a=ids["account"], d=TODAY)
        stamp = await fp.fingerprint_of(session, app_role, fin.org, fin.project)
        assert stamp not in seen, name
        seen.add(stamp)
    assert (await freshness(api, ids, first["id"]))["stale"] is True
    assert (await freshness(api, ids, first["id"]))["source_versions"]


async def test_a_past_cutoff_stays_put_when_the_snapshot_refreshes_itself(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    import datetime as dt

    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    past = TODAY - dt.timedelta(days=40)
    first = await run_forecast(api, session, app_role, ids, as_of=str(past))
    assert first["data"]["as_of"] == str(past)
    head = await fs.head(api, fin)
    await fs.expense(api, fin, head["id"], "25000.00", day=TODAY)
    assert (await worker(session, app_role))["fpna_refreshed"] == 1
    fresh = await current(api, ids)
    assert fresh["id"] != first["id"]
    assert fresh["data"]["as_of"] == str(past)  # the same cutoff, a new snapshot beside the old one


async def test_forecasts_are_listed_newest_first_with_stable_pages(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    made = [await run_forecast(api, session, app_role, ids, months=m) for m in (1, 2, 3)]
    # snapshots made in one test instant share a timestamp: give them an order, and one tie to break
    for hours, f in enumerate(made):
        await fp.sql(
            session, app_role,
            "update fpna_forecasts set created_at = timestamptz '2026-12-01 00:00+00' + make_interval(hours => :h) where id = :i",
            h=0 if hours == 2 else hours, i=f["id"],
        )  # fmt: skip
    listed = await fp.get(api, fin, "/forecasts", ADMIN, scope="project")
    order = [i["id"] for i in listed["items"]]
    assert set(order) == {f["id"] for f in made}
    assert (
        order[0] == made[1]["id"]
    )  # the latest by time; the tie (made[0], made[2]) falls to the id
    assert order[1:] == sorted([made[0]["id"], made[2]["id"]], reverse=True)
    # one at a time gives the same sequence, nothing twice, nothing missing
    seen: list[str] = []
    cursor = None
    while True:
        page = await fp.get(
            api,
            fin,
            "/forecasts",
            ADMIN,
            scope="project",
            limit=1,
            **({"cursor": cursor} if cursor else {}),
        )
        seen += [i["id"] for i in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert seen == order
