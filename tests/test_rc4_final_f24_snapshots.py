# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""F24 (RC4 final): the Workbook's eight months, refreshed automatically after a source change, with
existing snapshots never changed and one snapshot per fingerprint.

The figures are the ones the frontend asserts (BACKEND_DEFECT_HANDOFF.md section 1), written out here
rather than taken from the calculator's fixture, so that both have to agree."""

from decimal import Decimal as D
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fs
from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN
from tests.test_fpna_f24_refresh import WANT, collected
from tests.test_fpna_refresh_stability import BASES, worker
from tests.test_fpna_treasury_api import run_forecast
from tests.test_workbook_f24_http import journey

# Nov 2026 to Jun 2027, as the handoff lists them
HANDOFF = [
    D("5252075"), D("10009925"), D("22806462.50"), D("24907450"),
    D("28319512.50"), D("32442625"), D("22079475"), D("17865025"),
]  # fmt: skip


async def stored(
    session: AsyncSession, app_role: AppRole, project: str
) -> dict[str, tuple[Any, ...]]:
    """Every snapshot of the project with everything that must never change once it is written."""
    async with inv.tamper(session, app_role):
        rows = (
            await session.execute(
                text(
                    "select id::text, fingerprint, md5(periods::text), md5(coverage::text),"
                    " md5(source_versions::text), md5(run::text), generated_at, unscheduled,"
                    " (select count(*) from fpna_forecast_entries e where e.forecast_id = f.id)"
                    " from fpna_forecasts f where project_id = :p"
                ),
                {"p": project},
            )
        ).all()
    return {r[0]: tuple(r[1:]) for r in rows}


async def duplicates(session: AsyncSession, app_role: AppRole, project: str) -> int:
    async with inv.tamper(session, app_role):
        return int(
            await session.scalar(
                text(
                    "select count(*) from (select fingerprint from fpna_forecasts where project_id = :p"
                    " group by fingerprint having count(*) > 1) d"
                ),
                {"p": project},
            )
            or 0
        )


async def jobs(
    session: AsyncSession, app_role: AppRole, project: str
) -> list[tuple[str, str, Any]]:
    async with inv.tamper(session, app_role):
        rows = (
            await session.execute(
                text("select state, trigger, error from fpna_jobs where project_id = :p"),
                {"p": project},
            )
        ).all()
    return [(r[0], r[1], r[2]) for r in rows]


def test_the_handoff_figures_are_the_workbook_figures() -> None:
    assert HANDOFF == WANT
    assert sum(HANDOFF[:6], D(0)) == D("123738050")  # through April: ₹12,37,38,050
    assert sum(HANDOFF, D(0)) == D("163682550")  # through June: ₹16,36,82,550


async def test_a_source_change_refreshes_every_basis_once_and_history_never_moves(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    j = await journey(api, session, app_role)
    fin = j["fin"]
    ids = {"fin": fin, "account": j["account"]["id"]}
    first = {b["months"]: await run_forecast(api, session, app_role, ids, **b) for b in BASES}
    for f in first.values():
        assert collected(f) == HANDOFF
    # the same request again answers with the same snapshot: one per fingerprint
    again = await run_forecast(api, session, app_role, ids, **BASES[0])
    assert again["id"] == first[8]["id"]
    await worker(session, app_role, times=2)
    before = await stored(session, app_role, fin.project)
    assert await duplicates(session, app_role, fin.project) == 0
    # unchanged sources: nothing new
    await worker(session, app_role, times=3)
    assert await stored(session, app_role, fin.project) == before

    # a source change (an expense booked today): the worker refreshes each pinned basis by itself
    head = await fs.head(api, fin)
    await fs.expense(api, fin, head["id"], "25000.00", day=fp.TODAY)
    await worker(session, app_role, times=3)
    after = await stored(session, app_role, fin.project)
    new = set(after) - set(before)
    assert new, "the source change made no fresh snapshot"
    # every earlier snapshot is exactly as it was, to the fingerprint, figures, entries and time
    assert {k: after[k] for k in before} == before
    # one snapshot per fingerprint, also after the refresh
    assert await duplicates(session, app_role, fin.project) == 0
    # the refreshed historical snapshots carry all eight workbook months
    page = await fp.get(api, fin, "/forecasts", ADMIN, scope="project", limit=50)
    fresh = [f for f in page["items"] if f["id"] in new and f["data"]["as_of"] == "2026-11-01"]
    assert {len(f["periods"]) for f in fresh} == {8, 12}
    for f in fresh:
        assert collected(f) == HANDOFF, f["id"]
    # it was the worker, unasked, and nothing failed on the way
    states = await jobs(session, app_role, fin.project)
    assert any(t == "automatic" and s == "succeeded" for s, t, _ in states), states
    assert [x for x in states if x[0] == "failed" or x[2]] == []
    # settled again: more passes change nothing
    await worker(session, app_role, times=3)
    assert await stored(session, app_role, fin.project) == after
