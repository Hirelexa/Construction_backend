# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""A forecast is refreshed when its source changed and not otherwise: five unchanged worker passes create
nothing; a real change refreshes each basis once; the bases stay independent; history is immutable; a failed
job is retried into one snapshot."""

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.forecast.service import process_pending
from tests import finance_support as fs
from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, call
from tests.test_fpna_f24_refresh import WANT, collected
from tests.test_fpna_treasury_api import run_forecast
from tests.test_workbook_f24_http import journey

BASES = (
    {"as_of": "2026-11-01", "start": "2026-11-01", "months": 8},
    {"as_of": "2026-11-01", "start": "2026-11-01", "months": 12},
)


async def count(session: AsyncSession, app_role: AppRole, fin: Any) -> int:
    async with inv.tamper(session, app_role):
        return int(
            await session.scalar(
                text("select count(*) from fpna_forecasts where project_id = :p"),
                {"p": fin.project},
            )
            or 0
        )


async def figures(session: AsyncSession, app_role: AppRole, fin: Any) -> dict[str, str]:
    async with inv.tamper(session, app_role):
        rows = (
            await session.execute(
                text(
                    "select id::text, md5(periods::text) from fpna_forecasts where project_id = :p"
                ),
                {"p": fin.project},
            )
        ).all()
    return {r[0]: r[1] for r in rows}


async def worker(session: AsyncSession, app_role: AppRole, times: int = 1) -> None:
    for _ in range(times):
        async with inv.tamper(session, app_role):
            await process_pending(session)


async def test_unchanged_sources_create_nothing_and_a_change_refreshes_each_basis_once(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    j = await journey(api, session, app_role)
    fin = j["fin"]
    ids = {"fin": fin, "account": j["account"]["id"]}
    eight = await run_forecast(api, session, app_role, ids, **BASES[0])
    twelve = await run_forecast(api, session, app_role, ids, **BASES[1])
    rolling = await run_forecast(api, session, app_role, ids, start="2026-11-01", months=12)
    assert collected(eight) == WANT
    assert collected(twelve) == WANT
    await worker(session, app_role)  # let anything the setup itself made settle
    await worker(session, app_role)
    settled = await count(session, app_role, fin)
    before = await figures(session, app_role, fin)
    await worker(session, app_role, times=5)  # five unchanged passes
    assert await count(session, app_role, fin) == settled, (
        "an unchanged basis must not make a snapshot per pass"
    )
    # a genuine source change refreshes each affected basis exactly once, and then it settles again
    head = await fs.head(api, fin)
    await fs.expense(api, fin, head["id"], "25000.00", day=fp.TODAY)
    await worker(
        session, app_role, times=2
    )  # a refresh may need a second pass to see its own result
    after_change = await count(session, app_role, fin)
    assert 1 <= after_change - settled <= 3, (
        settled,
        after_change,
    )  # at most one per basis (three bases)
    await worker(session, app_role, times=5)
    assert await count(session, app_role, fin) == after_change  # settled again: no loop
    # history is immutable: every earlier snapshot still has the figures it had
    now = await figures(session, app_role, fin)
    assert all(now[k] == v for k, v in before.items())
    # the independent bases kept their own length, and the workbook months hold in the refreshed historical ones
    page = await fp.get(api, fin, "/forecasts", ADMIN, scope="project", limit=50)
    pinned = [f for f in page["items"] if f["data"]["as_of"] == "2026-11-01"]
    assert {len(f["periods"]) for f in pinned} >= {8, 12}
    assert all(collected(f) == WANT for f in pinned)
    assert (
        await call(api, "GET", fin.path(f"/fpna/forecasts/{rolling['id']}"), ADMIN)
    ).status_code == 200


async def test_a_failed_job_is_retried_into_one_snapshot(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.modules.fpna import svc_forecast as sf

    j = await journey(api, session, app_role)
    fin = j["fin"]
    ids = {"fin": fin, "account": j["account"]["id"]}
    await run_forecast(api, session, app_role, ids, **BASES[0])
    await worker(session, app_role, times=2)
    settled = await count(session, app_role, fin)
    head = await fs.head(api, fin)
    await fs.expense(api, fin, head["id"], "30000.00", day=fp.TODAY)
    real = sf.ForecastMixin.compute
    state = {"fail": True}

    async def flaky(self: Any, *a: Any, **k: Any) -> Any:
        if state["fail"]:
            state["fail"] = False
            raise RuntimeError("the worker was killed mid-run")
        return await real(self, *a, **k)

    monkeypatch.setattr(sf.ForecastMixin, "compute", flaky)
    await worker(session, app_role, times=1)  # fails (or the worker restarts)
    await fp.sql(
        session, app_role, "update fpna_jobs set next_attempt_at = null where state = 'queued'"
    )
    await worker(session, app_role, times=3)  # the retry succeeds, once
    await worker(session, app_role, times=3)
    made = await count(session, app_role, fin) - settled
    assert made == 1, made
