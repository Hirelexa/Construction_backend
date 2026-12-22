# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Scenarios, forecast jobs and the published forecast, through the API and the worker."""

import uuid
from datetime import date, timedelta
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.forecast.service import process_pending
from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import (
    ADMIN,
    PM,
    VIEWER,
    approval_workflow,
    call,
    first_of_month,
    key,
    ok,
    payment_plan,
    user_id,
)
from tests.test_sales_plans_api import act, create, draft

TODAY = fs.TODAY


async def rig(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, *, opening_date: date | None = None
) -> dict[str, Any]:
    fin = await fs.build(api, session, app_role)
    plan = await payment_plan(api, fin, stage_on=first_of_month(TODAY, 2))
    owner = await user_id(session, app_role, ADMIN)
    await approval_workflow(api, session, app_role, fin, "sales_plan", PM)
    sales = await create(api, fin, draft(fin, plan, owner))
    for who, action in ((ADMIN, "submit"), (PM, "approve"), (PM, "activate")):
        sales = await ok(await act(api, fin, sales, action, who=who))
    account = await ok(
        await call(
            api,
            "POST",
            fin.path("/bank-accounts"),
            ADMIN,
            json={
                "name": "Escrow",
                "bank_name": "State Bank",
                "account_last4": "1234",
                "account_type": "current",
                "opening_balance": "2000000.00",
                "opening_date": str(opening_date or first_of_month(TODAY, -1)),
            },
        ),
        201,
    )
    scenario = await ok(
        await call(
            api,
            "POST",
            fin.path("/forecast-scenarios"),
            ADMIN,
            json=scenario_body(sales["id"], "baseline", "Baseline"),
            headers=key(),
        ),
        201,
    )
    return {"fin": fin, "sales": sales, "account": account, "scenario": scenario, "owner": owner}


def scenario_body(sales_plan: str, kind: str, name: str, **over: Any) -> dict[str, Any]:
    body = {
        "name": name,
        "kind": kind,
        "sales_plan_id": sales_plan,
        "price_multiplier": "1",
        "units_per_month": 0,
        "cancellation": "0",
        "cpl": "0.00",
        "conversion": "0",
        "collection_lag_days": 0,
        "loan_lag_days": 0,
        "milestone_delay_days": 0,
        "cost_multiplier": "1",
        "payable_shift_days": 0,
        "financing": "0.00",
        "currency": "INR",
    }
    body.update(over)
    return body


def recalc_body(r: dict[str, Any], **over: Any) -> dict[str, Any]:
    body = {
        "sales_plan_id": r["sales"]["id"],
        "as_of": str(TODAY),
        "date_from": str(first_of_month(TODAY)),
        "date_to": str(first_of_month(TODAY, 6)),
        "grain": "month",
        "reserve": "0.00",
        "opening_source_id": r["account"]["id"],
        "currency": "INR",
        "scenario_id": r["scenario"]["id"],
    }
    body.update(over)
    return body


async def run(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, r: dict[str, Any], **over: Any
) -> dict[str, Any]:
    fin = r["fin"]
    queued = await call(
        api,
        "POST",
        fin.path("/cashflow-forecasts/recalculate"),
        ADMIN,
        json=recalc_body(r, **over),
        headers=key(),
    )
    assert queued.status_code == 202, queued.text
    job_id = queued.json()["job_id"]
    async with inv.tamper(session, app_role):
        counts = await process_pending(session)
    job = await ok(await call(api, "GET", fin.path(f"/forecast-jobs/{job_id}"), VIEWER))
    detail = ""
    if job["status"] != "succeeded":
        async with inv.tamper(session, app_role):
            detail = str(
                await session.scalar(
                    text("select error::text from forecast_jobs where id = :i"), {"i": job_id}
                )
            )
    assert job["status"] == "succeeded", f"{counts} {detail}"
    assert job["progress"] == 100
    return dict(
        await ok(
            await call(api, "GET", fin.path(f"/cashflow-forecasts/{job['result_id']}"), VIEWER)
        )
    )


async def test_a_job_publishes_a_forecast_anchored_to_the_reconciled_opening(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    r = await rig(api, session, app_role)
    fin = r["fin"]
    forecast = await run(api, session, app_role, r)
    assert len(forecast["periods"]) == 6
    first = forecast["periods"][0]
    assert first["start"] == str(first_of_month(TODAY))
    assert first["opening"] == "2000000.00"  # the account's opening balance, no earlier cash moved
    assert first["booking"] == "1000000.00"  # 10% of the two flats planned this month
    nxt = forecast["periods"][1]
    assert nxt["opening"] == first["closing"]  # closing carries forward
    assert nxt["booking"] == "480000.00"
    assert first["closing"] == "3000000.00"
    assert forecast["totals"]["total_in"] is not None
    # What has no date or falls after the range is kept apart, not forced into the last month.
    assert forecast["totals"]["unscheduled_in"] != "0.00"
    sources = {s["source"]: s for s in forecast["source_status"]}
    assert sources["procurement"]["status"] == "missing"
    assert sources["opening_balance"]["status"] == "current"
    entries = await ok(
        await call(api, "GET", fin.path(f"/cashflow-forecasts/{forecast['id']}/entries"), VIEWER,
                   params={"stage": "booking", "direction": "in", "limit": 100})
    )  # fmt: skip
    assert {e["basis"] for e in entries["items"]} == {"expected"}
    assert {e["source_type"] for e in entries["items"]} == {"sales_plan"}
    one = await ok(
        await call(api, "GET", fin.path(f"/cashflow-forecasts/{forecast['id']}/entries"), VIEWER,
                   params={"period": first["start"], "limit": 100})
    )  # fmt: skip
    assert sum(float(e["amount"]) for e in one["items"] if e["direction"] == "in") >= 1000000.0
    assert (
        await call(api, "GET", fin.path(f"/cashflow-forecasts/{forecast['id']}"), inv.BETA)
    ).status_code == 404


async def test_repeated_requests_share_one_job_and_a_changed_input_gets_its_own(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    r = await rig(api, session, app_role)
    fin = r["fin"]
    a = await call(
        api,
        "POST",
        fin.path("/cashflow-forecasts/recalculate"),
        ADMIN,
        json=recalc_body(r),
        headers=key(),
    )
    b = await call(
        api,
        "POST",
        fin.path("/cashflow-forecasts/recalculate"),
        ADMIN,
        json=recalc_body(r),
        headers=key(),
    )
    c = await call(
        api,
        "POST",
        fin.path("/cashflow-forecasts/recalculate"),
        ADMIN,
        json=recalc_body(r, reserve="5.00"),
        headers=key(),
    )
    assert a.status_code == b.status_code == c.status_code == 202
    assert a.json()["job_id"] == b.json()["job_id"]
    assert c.json()["job_id"] != a.json()["job_id"]
    assert (
        await call(
            api,
            "POST",
            fin.path("/cashflow-forecasts/recalculate"),
            VIEWER,
            json=recalc_body(r),
            headers=key(),
        )
    ).status_code == 403
    assert (
        await call(api, "GET", fin.path(f"/forecast-jobs/{uuid.uuid4()}"), VIEWER)
    ).status_code == 404
    assert (
        await call(
            api,
            "POST",
            fin.path("/cashflow-forecasts/recalculate"),
            ADMIN,
            json=recalc_body(r, date_to=str(first_of_month(TODAY, -1))),
            headers=key(),
        )
    ).status_code == 422


async def test_an_unknown_opening_is_unknown_not_zero(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    r = await rig(api, session, app_role, opening_date=first_of_month(TODAY, 3))
    forecast = await run(api, session, app_role, r)
    assert forecast["periods"][0]["opening"] is None
    assert forecast["periods"][0]["closing"] is None
    assert forecast["periods"][0]["gap"] is None
    assert forecast["periods"][0]["total_in"] == "1000000.00"  # the flows are still known
    assert "opening_unknown" in {e["code"] for e in forecast["exceptions"]}
    fin = r["fin"]
    funding = await ok(
        await call(
            api,
            "GET",
            fin.path("/funding-requirements"),
            VIEWER,
            params={"forecast_id": forecast["id"]},
        )
    )
    assert funding["peak_gap"] is None
    assert funding["first_breach"] is None


async def test_a_reserve_breach_raises_one_review_and_clears_when_it_goes(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    r = await rig(api, session, app_role)
    fin = r["fin"]
    breach = await run(api, session, app_role, r, reserve="999999999.00")
    funding = await ok(
        await call(
            api,
            "GET",
            fin.path("/funding-requirements"),
            VIEWER,
            params={"forecast_id": breach["id"]},
        )
    )
    assert funding["first_breach"] == str(first_of_month(TODAY))
    assert funding["peak_gap"] is not None
    assert funding["minimum_available"] is not None
    health = await ok(
        await call(
            api, "GET", fin.path("/financial-health"), VIEWER, params={"forecast_id": breach["id"]}
        )
    )
    assert {k["key"] for k in health["kpis"]} >= {"closing_cash", "peak_gap", "total_receipts"}
    items = (await ok(await call(api, "GET", fin.path("/planning-exceptions"), VIEWER)))["items"]
    breaches = [i for i in items if i["issue"]["code"] == "reserve_breach"]
    assert len(breaches) == 1
    assert breaches[0]["status"] == "assigned"  # the person who asked for the forecast owns it
    await run(
        api, session, app_role, r, reserve="999999998.00"
    )  # worse or equal again: still one item
    again = (await ok(await call(api, "GET", fin.path("/planning-exceptions"), VIEWER)))["items"]
    assert len([i for i in again if i["issue"]["code"] == "reserve_breach"]) == 1
    await run(api, session, app_role, r, reserve="0.00")
    cleared = (await ok(await call(api, "GET", fin.path("/planning-exceptions"), VIEWER)))["items"]
    assert [i["status"] for i in cleared if i["issue"]["code"] == "reserve_breach"] == ["resolved"]


async def test_scenarios_compare_without_touching_the_facts(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    r = await rig(api, session, app_role)
    fin = r["fin"]
    base = r["scenario"]
    assert base["immutable"] is True
    assert (
        await call(
            api,
            "PATCH",
            fin.path(f"/forecast-scenarios/{base['id']}"),
            ADMIN,
            json={"name": "x", "expected_version": 1},
            headers=key(),
        )
    ).status_code == 409
    low = await ok(
        await call(api, "POST", fin.path("/forecast-scenarios"), ADMIN,
                   json=scenario_body(r["sales"]["id"], "conservative", "Slow", price_multiplier="0.9", collection_lag_days=45), headers=key()),
        201,
    )  # fmt: skip
    moved = await ok(
        await call(
            api,
            "PATCH",
            fin.path(f"/forecast-scenarios/{low['id']}"),
            ADMIN,
            json={"cancellation": "10", "expected_version": 1},
            headers=key(),
        )
    )
    assert (moved["version"], moved["immutable"]) == (2, False)
    stale = await call(
        api,
        "PATCH",
        fin.path(f"/forecast-scenarios/{low['id']}"),
        ADMIN,
        json={"name": "y", "expected_version": 1},
        headers=key(),
    )
    assert stale.status_code == 409
    body = {k: v for k, v in recalc_body(r).items() if k != "scenario_id"}
    body["scenario_ids"] = [base["id"], low["id"]]
    out = await ok(
        await call(
            api, "POST", fin.path("/forecast-scenarios/compare"), ADMIN, json=body, headers=key()
        )
    )
    rows = {x["scenario_id"]: x for x in out["results"]}
    assert float(rows[low["id"]]["sales"]) < float(rows[base["id"]]["sales"])
    assert float(rows[low["id"]]["receipts"]) <= float(rows[base["id"]]["receipts"])
    assert rows[base["id"]]["forecast_id"] != rows[low["id"]]["forecast_id"]
    listed = await ok(await call(api, "GET", fin.path("/forecast-scenarios"), VIEWER))
    assert len(listed["items"]) == 2
    # The facts did not move: the plan, invoices and payments are as they were.
    plan = await ok(await call(api, "GET", fin.path(f"/sales-plans/{r['sales']['id']}"), VIEWER))
    assert plan["totals"]["sales_value"] == r["sales"]["totals"]["sales_value"]
    _ = timedelta
