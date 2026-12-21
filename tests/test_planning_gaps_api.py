# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Reads and updates the other planning tests only reach indirectly: each is called here with its
own assertions (the contract validation report requires every operation to have a test)."""

from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, VIEWER, approval_workflow, call, key, ok, user_id
from tests.test_billing_batches_api import rig, rule, unit_milestone  # noqa: F401
from tests.test_forecast_api import TODAY, run
from tests.test_marketing_plans_api import body as marketing_body
from tests.test_marketing_plans_api import source
from tests.test_planning_supplement_api import issued_batch
from tests.test_sales_plans_api import act, create, draft


async def test_batches_rules_and_collection_forecasts_can_be_read_back(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, rig: dict[str, Any]
) -> None:
    fin = rig["fin"]
    cert, _ = await issued_batch(api, session, app_role, rig)
    batch = await ok(
        await call(api, "GET", fin.path(f"/billing-batches/{cert['batch_id']}"), VIEWER)
    )
    assert (batch["status"], batch["total"]) == ("issued", "8250000.00")
    assert len(batch["lines"]) == 2
    rules = (
        await ok(
            await call(
                api,
                "GET",
                fin.path("/payment-milestone-mappings"),
                VIEWER,
                params={"payment_plan_id": rig["plan"]["id"]},
            )
        )
    )["items"]
    assert len(rules) == 2
    one = await ok(
        await call(api, "GET", fin.path(f"/payment-milestone-mappings/{rules[0]['id']}"), VIEWER)
    )
    assert one["id"] == rules[0]["id"]
    assert (
        await call(
            api,
            "GET",
            fin.path(f"/billing-batches/{batch['id']}"),
            inv.BETA,
        )
    ).status_code == 404


async def test_followups_and_refunds_can_be_listed_and_read(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    invoice = await fs.raise_invoice(api, fin, booking, "100000.00")
    me = await user_id(session, app_role, ADMIN)
    made = await ok(
        await call(api, "POST", fin.path("/collection-followups"), ADMIN,
                   json={"invoice_id": invoice["id"], "owner_id": me, "next_on": str(TODAY), "reason": "Call"}, headers=key()),
        201,
    )  # fmt: skip
    got = await ok(await call(api, "GET", fin.path(f"/collection-followups/{made['id']}"), VIEWER))
    assert got["id"] == made["id"]
    assert (
        await ok(
            await call(
                api, "GET", fin.path("/collection-followups"), VIEWER, params={"owner_id": me}
            )
        )
    )["items"][0]["id"] == made["id"]
    assert (await ok(await call(api, "GET", fin.path("/refund-requests"), VIEWER)))["items"] == []
    assert (
        await call(
            api, "GET", fin.path("/refund-requests/00000000-0000-4000-8000-0000000000aa"), VIEWER
        )
    ).status_code == 404


async def test_a_refund_can_be_read_after_it_is_made(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await fs.build(api, session, app_role)
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    await fs.raise_invoice(api, fin, booking, "100000.00")
    paid = await fs.pay(api, fin, booking, "100000.00", auto_allocate=True)
    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "update bookings set status = 'cancelled', cancelled_at = now(), cancel_reason = 'x' where id = :b"
            ),
            {"b": booking},
        )
    settlement = await ok(
        await call(
            api,
            "POST",
            fin.path(f"/bookings/{booking}/settlement"),
            ADMIN,
            json={"forfeited_amount": "20000.00", "reason": "Charge"},
        ),
        201,
    )
    made = await ok(
        await call(api, "POST", fin.path("/refund-requests"), ADMIN,
                   json={"settlement_id": settlement["id"], "payment_id": paid["id"], "currency": "INR", "amount": "80000.00", "reason": "Refund"}, headers=key()),
        201,
    )  # fmt: skip
    assert (await ok(await call(api, "GET", fin.path(f"/refund-requests/{made['id']}"), VIEWER)))[
        "status"
    ] == "requested"
    listed = await ok(
        await call(
            api, "GET", fin.path("/refund-requests"), VIEWER, params={"payment_id": paid["id"]}
        )
    )
    assert [r["id"] for r in listed["items"]] == [made["id"]]


async def test_scenarios_and_collection_forecasts_are_readable(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    r = await forecast_rig_world(api, session, app_role)
    fin = r["fin"]
    got = await ok(
        await call(api, "GET", fin.path(f"/forecast-scenarios/{r['scenario']['id']}"), VIEWER)
    )
    assert got["id"] == r["scenario"]["id"]
    forecast = await run(api, session, app_role, r)
    items = await ok(
        await call(
            api,
            "GET",
            fin.path("/collection-forecasts"),
            VIEWER,
            params={"forecast_id": forecast["id"], "stage": "booking"},
        )
    )
    assert items["items"]
    assert all(e["direction"] == "in" and e["stage"] == "booking" for e in items["items"])
    assert (
        await call(
            api,
            "GET",
            fin.path("/collection-forecasts"),
            VIEWER,
            params={"forecast_id": "00000000-0000-4000-8000-0000000000aa"},
        )
    ).status_code == 404


async def forecast_rig_world(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> dict[str, Any]:
    from tests.test_forecast_api import rig as make

    return await make(api, session, app_role)


async def test_the_approval_and_audit_views_follow_a_plan_and_a_marketing_plan_can_be_changed(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    from tests.sp_support import first_of_month, payment_plan

    fin = await fs.build(api, session, app_role)
    plan = await payment_plan(api, fin, stage_on=first_of_month(TODAY, 2))
    owner = await user_id(session, app_role, ADMIN)
    await approval_workflow(api, session, app_role, fin, "sales_plan", PM)
    sales = await create(api, fin, draft(fin, plan, owner))
    sent = await ok(await act(api, fin, sales, "submit"))
    approved = await ok(await act(api, fin, sent, "approve", who=PM))
    views = (
        await ok(
            await call(
                api,
                "GET",
                fin.path("/planning-approvals"),
                ADMIN,
                params={"source_id": sales["id"]},
            )
        )
    )["items"]
    assert [(v["source_type"], v["status"], v["version"]) for v in views] == [
        ("sales_plan", "approved", sent["version"])
    ]
    trail = (
        await ok(
            await call(
                api,
                "GET",
                fin.path("/planning-audit"),
                ADMIN,
                params={"source_id": sales["id"], "limit": 100},
            )
        )
    )["items"]
    assert {"created", "submitted", "approval_approved"} <= {a["action"] for a in trail}
    assert (
        await call(
            api, "GET", fin.path("/planning-audit"), VIEWER, params={"source_id": sales["id"]}
        )
    ).status_code == 403  # needs planning:audit
    channel = await source(session, app_role, fin, "Meta")
    made = await ok(
        await call(
            api,
            "POST",
            fin.path("/marketing-plans"),
            ADMIN,
            json=marketing_body(sales["id"], channel),
            headers=key(),
        ),
        201,
    )
    changed = await ok(
        await call(
            api,
            "PATCH",
            fin.path(f"/marketing-plans/{made['id']}"),
            ADMIN,
            json={"target": 6, "expected_version": made["version"]},
            headers=key(),
        )
    )
    assert (changed["target"], changed["version"], changed["funnel"]["leads"]) == (
        6,
        made["version"] + 1,
        1200,
    )
    stale = await call(
        api,
        "PATCH",
        fin.path(f"/marketing-plans/{made['id']}"),
        ADMIN,
        json={"target": 7, "expected_version": made["version"]},
        headers=key(),
    )
    assert stale.status_code == 409
    assert approved["status"] == "approved"
