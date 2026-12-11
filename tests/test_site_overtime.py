"""Overtime on site: the site records a worker's extra hours, small amounts count at once, larger
ones wait for HR, and the overtime register and monthly muster show what was worked."""

from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.service import IdentityService
from tests.conftest import AppRole
from tests.hrms_support import (
    BASE,
    SITE,
    WF,
    WORK_DAY,
    World,
    allocate_to,
    build_world,
    make_client,
    make_site,
    post,
)

OVERTIME = f"{SITE}/overtime"


@pytest.fixture(params=["superuser", "restricted"])
async def client(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    identity: IdentityService,
) -> AsyncClient:
    return await make_client(request.param, client, session, app_role, identity)


async def day_at_work(client: AsyncClient, status: str = "present") -> tuple[World, dict[str, Any]]:
    world = await build_world(client, allocate=False)
    await allocate_to(client, world, await make_site(client, world))
    record: dict[str, Any] = await post(
        client,
        f"{SITE}/attendance",
        {
            "worker_id": world.worker["id"],
            "work_date": WORK_DAY.isoformat(),
            "shift_id": world.shift["id"],
            "status": status,
            "overtime_hours": "0",
        },
    )
    return world, record


async def set_overtime(
    client: AsyncClient, attendance_id: str, hours: str, code: int = 200
) -> dict[str, Any]:
    response = await client.put(
        f"{OVERTIME}/{attendance_id}",
        json={"overtime_hours": hours, "reason": "Slab pour ran late."},
    )
    assert response.status_code == code, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_a_little_overtime_counts_at_once(client: AsyncClient) -> None:
    _, record = await day_at_work(client)
    row = await set_overtime(client, record["id"], "1.5")
    assert Decimal(row["overtime_hours"]) == Decimal("1.50")
    assert row["overtime_status"] == "approved"
    # Setting the same hours again changes nothing.
    again = await set_overtime(client, record["id"], "1.5")
    assert again["overtime_status"] == "approved"
    # Back to none.
    cleared = await set_overtime(client, record["id"], "0")
    assert cleared["overtime_status"] == "none"
    # Nothing is waiting for HR.
    await post(client, f"{OVERTIME}/{record['id']}/decision", {"approve": True}, 409)


async def test_more_overtime_waits_for_hr_who_approves_it(client: AsyncClient) -> None:
    _, record = await day_at_work(client)
    row = await set_overtime(client, record["id"], "3")
    assert row["overtime_status"] == "pending_hr"

    register = (await client.get(OVERTIME, params={"overtime_state": "pending_hr"})).json()
    assert [r["id"] for r in register["items"]] == [record["id"]]

    approved = await post(client, f"{OVERTIME}/{record['id']}/decision", {"approve": True}, 200)
    assert approved["overtime_status"] == "approved"
    assert Decimal(approved["overtime_hours"]) == Decimal("3.00")
    await post(client, f"{OVERTIME}/{record['id']}/decision", {"approve": True}, 409)

    everything = (await client.get(OVERTIME)).json()
    assert record["id"] in [r["id"] for r in everything["items"]]


async def test_hr_rejects_overtime_with_a_reason_and_the_hours_go(client: AsyncClient) -> None:
    _, record = await day_at_work(client)
    await set_overtime(client, record["id"], "3.5")
    # A rejection must say why.
    await post(client, f"{OVERTIME}/{record['id']}/decision", {"approve": False}, 422)
    rejected = await post(
        client,
        f"{OVERTIME}/{record['id']}/decision",
        {"approve": False, "note": "Not authorised by the site engineer."},
        200,
    )
    assert rejected["overtime_status"] == "none"
    assert Decimal(rejected["overtime_hours"]) == Decimal("0.00")


async def test_overtime_limits(client: AsyncClient) -> None:
    world, record = await day_at_work(client)
    # Above the work order's daily limit of 4 hours.
    await set_overtime(client, record["id"], "5", 422)

    absent = await absent_worker_day(client, world)
    await set_overtime(client, absent["id"], "1", 422)

    # Once the day's muster roll is submitted, overtime goes through a correction instead.
    roll = await post(
        client,
        f"{SITE}/muster-rolls/generate",
        {
            "work_order_id": world.work_order["id"],
            "work_date": WORK_DAY.isoformat(),
            "shift_id": world.shift["id"],
        },
    )
    await post(client, f"{SITE}/muster-rolls/{roll['id']}/submit", {}, 200)
    await set_overtime(client, record["id"], "1", 409)


async def absent_worker_day(client: AsyncClient, world: World) -> dict[str, Any]:
    """A second worker of the same contractor, marked absent for the same day."""
    worker = await post(
        client,
        f"{WF}/workers",
        {
            "contractor_id": world.contractor["id"],
            "full_name": "Mohan Lal",
            "trade_id": world.trade["id"],
        },
    )
    await post(client, f"{WF}/workers/{worker['id']}/verify", {}, 200)
    sites = (await client.get(f"{BASE}/work-sites")).json()
    site = (sites["items"] if isinstance(sites, dict) else sites)[0]["id"]
    await post(
        client,
        f"{WF}/allocations",
        {
            "worker_id": worker["id"],
            "work_order_id": world.work_order["id"],
            "work_site_id": site,
            "start_date": WORK_DAY.isoformat(),
        },
    )
    record: dict[str, Any] = await post(
        client,
        f"{SITE}/attendance",
        {
            "worker_id": worker["id"],
            "work_date": WORK_DAY.isoformat(),
            "shift_id": world.shift["id"],
            "status": "absent",
        },
    )
    return record


async def test_the_monthly_muster_shows_the_month(client: AsyncClient) -> None:
    world, record = await day_at_work(client)
    await set_overtime(client, record["id"], "1")
    month = WORK_DAY.strftime("%Y-%m")
    muster = await client.get(f"{SITE}/monthly-muster", params={"month": month})
    assert muster.status_code == 200, muster.text
    filtered = await client.get(
        f"{SITE}/monthly-muster",
        params={
            "month": month,
            "project_id": world.project["id"],
            "work_order_id": world.work_order["id"],
        },
    )
    assert filtered.status_code == 200, filtered.text
    assert filtered.json() == muster.json()
    bad = await client.get(f"{SITE}/monthly-muster", params={"month": "2026-13"})
    assert bad.status_code == 422
