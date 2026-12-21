# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Marketing plans over the API: the funnel, versions, approval and results from CRM facts."""

import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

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
from tests.test_sales_plans_api import create, draft

TODAY = fs.TODAY
RATES = {
    "qualification": {"numerator": 30, "denominator": 100},
    "visit": {"numerator": 25, "denominator": 100},
    "attendance": {"numerator": 1, "denominator": 1},
    "negotiation": {"numerator": 20, "denominator": 100},
    "closing": {"numerator": 1, "denominator": 3},
    "cancellation": "0",
}


async def source(session: AsyncSession, app_role: AppRole, fin: fs.Fin, name: str) -> str:
    sid = str(uuid.uuid4())
    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "insert into lead_sources (id, organization_id, name, kind) "
                "values (:i, :o, :n, 'digital')"
            ),
            {"i": sid, "o": fin.org, "n": name},
        )
    return sid


def body(sales_plan: str, channel: str, **over: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "sales_plan_id": sales_plan,
        "month": str(first_of_month(TODAY)),
        "currency": "INR",
        "target": 3,
        "rates": RATES,
        "pipeline": {"qualified": 0, "completed_visits": 0, "negotiations": 0},
        "cycle_days": 30,
        "channels": [{"channel_id": channel, "share": "100", "cpl": "500.00", "paid": True}],
    }
    out.update(over)
    return out


async def world_with_plan(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> tuple[fs.Fin, dict[str, Any], str]:
    fin = await fs.build(api, session, app_role)
    plan = await payment_plan(api, fin, stage_on=first_of_month(TODAY, 2))
    owner = await user_id(session, app_role, ADMIN)
    sales = await create(api, fin, draft(fin, plan, owner))
    channel = await source(session, app_role, fin, "Google Ads")
    await approval_workflow(api, session, app_role, fin, "marketing_plan", PM)
    return fin, sales, channel


async def test_the_shared_funnel_fixture_through_the_api(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, sales, channel = await world_with_plan(api, session, app_role)
    out = await ok(
        await call(
            api,
            "POST",
            fin.path("/marketing-plans/preview"),
            ADMIN,
            json=body(sales["id"], channel),
            headers=key(),
        )
    )
    assert (out["negotiations"], out["completed_visits"], out["qualified"], out["leads"]) == (
        9,
        45,
        180,
        600,
    )
    assert out["budget"] == "300000.00"
    assert out["breakdown"] == [{"channel_id": channel, "leads": 600, "budget": "300000.00"}]
    assert out["activity_start"] == str(
        first_of_month(TODAY).fromordinal(first_of_month(TODAY).toordinal() - 30)
    )
    assert out["warnings"] == []


async def test_blocking_problems_are_listed_in_the_preview_and_refuse_a_save(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, sales, channel = await world_with_plan(api, session, app_role)
    bad = body(
        sales["id"],
        channel,
        channels=[{"channel_id": channel, "share": "60", "cpl": "1.00", "paid": True}],
    )
    out = await ok(
        await call(
            api, "POST", fin.path("/marketing-plans/preview"), ADMIN, json=bad, headers=key()
        )
    )
    assert out["warnings"][0]["code"] == "attribution_not_100"
    saved = await call(api, "POST", fin.path("/marketing-plans"), ADMIN, json=bad, headers=key())
    assert saved.status_code == 422
    foreign = body(sales["id"], str(uuid.uuid4()))
    out = await ok(
        await call(
            api, "POST", fin.path("/marketing-plans/preview"), ADMIN, json=foreign, headers=key()
        )
    )
    assert "channel_unknown" in {w["code"] for w in out["warnings"]}


async def test_lifecycle_and_one_active_plan_per_sales_plan_and_month(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, sales, channel = await world_with_plan(api, session, app_role)
    made = dict(
        await ok(
            await call(
                api,
                "POST",
                fin.path("/marketing-plans"),
                ADMIN,
                json=body(sales["id"], channel),
                headers=key(),
            ),
            201,
        )
    )
    assert made["funnel"]["leads"] == 600
    path = f"/marketing-plans/{made['id']}/actions"

    async def step(plan: dict[str, Any], action: str, who: str = ADMIN, **extra: Any) -> Any:
        if action in ("approve", "return", "reject") and plan.get("approval_id"):
            extra.setdefault("approval_request_id", plan["approval_id"])
        if action == "cancel":
            extra.setdefault("reason", "No longer needed")
        return await call(
            api,
            "POST",
            fin.path(path.replace(made["id"], plan["id"])),
            who,
            json={"action": action, "expected_version": plan["version"], **extra},
            headers=key(),
        )

    sent = await ok(await step(made, "submit"))
    assert (await step(sent, "approve")).status_code == 403  # no self-approval
    approved = await ok(await step(sent, "approve", PM))
    active = await ok(await step(approved, "activate", PM))
    assert active["status"] == "active"
    # A second plan for the same month cannot become active beside it.
    other = dict(
        await ok(
            await call(
                api,
                "POST",
                fin.path("/marketing-plans"),
                ADMIN,
                json=body(sales["id"], channel, target=4),
                headers=key(),
            ),
            201,
        )
    )
    sent = await ok(await step(other, "submit"))
    approved = await ok(await step(sent, "approve", PM))
    assert (await step(approved, "activate", PM)).status_code == 409
    # A viewer reads but changes nothing.
    assert (
        await call(api, "GET", fin.path(f"/marketing-plans/{made['id']}"), VIEWER)
    ).status_code == 200
    assert (await step(active, "cancel", VIEWER)).status_code == 403


async def test_results_count_each_lead_and_booking_once_and_say_when_a_cost_is_unknown(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin, sales, channel = await world_with_plan(api, session, app_role)
    made = dict(
        await ok(
            await call(
                api,
                "POST",
                fin.path("/marketing-plans"),
                ADMIN,
                json=body(sales["id"], channel),
                headers=key(),
            ),
            201,
        )
    )
    empty = await ok(
        await call(api, "GET", fin.path(f"/marketing-plans/{made['id']}/performance"), VIEWER)
    )
    row = empty["items"][0]
    assert row["cpl"] is None
    assert row["cost_per_booking"] is None
    assert {i["code"] for i in row["issues"]} == {"cpl_unavailable", "cost_per_booking_unavailable"}

    async with inv.tamper(session, app_role):
        for n in range(4):
            await session.execute(
                text(
                    "insert into leads (id, organization_id, project_id, lead_number, first_name, phone_e164,"
                    " source_id, qualification_status) values (gen_random_uuid(), :o, :p, :n, 'L', :ph, :s, :q)"
                ),
                {
                    "o": fin.org,
                    "p": fin.project,
                    "n": 900 + n,
                    "ph": f"+9170000000{n}",
                    "s": channel,
                    "q": "Qualified" if n < 2 else "Qualification Pending",
                },
            )
        await session.execute(
            text(
                "insert into spend_entries (id, organization_id, project_id, source_id, spend_date, amount,"
                " origin, created_by_label) values (gen_random_uuid(), :o, :p, :s, :d, 2000, 'manual', 'test')"
            ),
            {"o": fin.org, "p": fin.project, "s": channel, "d": first_of_month(TODAY)},
        )
    got = await ok(
        await call(
            api,
            "GET",
            fin.path(f"/marketing-plans/{made['id']}/performance"),
            VIEWER,
            params={
                "date_from": str(first_of_month(TODAY)),
                "date_to": str(first_of_month(TODAY, 1)),
            },
        )
    )
    row = got["items"][0]
    assert (row["unique_leads"], row["qualified"], row["spend"]) == (4, 2, "2000.00")
    assert row["cpl"] == "500.00"
    assert row["variance"] == "-298000.00"  # spent 2,000 against a 300,000 plan
