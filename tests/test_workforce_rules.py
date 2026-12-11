"""The rules that keep the contract-labour records straight: who can be registered twice, which
work orders can be closed, how wage rates may change, and who may be allocated where."""

import uuid
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.service import IdentityService
from tests.conftest import AppRole
from tests.hrms_support import (
    BASE,
    PROJECTS,
    WF,
    WORK_DAY,
    World,
    build_world,
    make_client,
    post,
)


@pytest.fixture(params=["superuser", "restricted"])
async def client(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    identity: IdentityService,
) -> AsyncClient:
    return await make_client(request.param, client, session, app_role, identity)


async def new_worker(
    client: AsyncClient, world: World, name: str, mobile: str | None = None, *, verify: bool = True
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "contractor_id": world.contractor["id"],
        "full_name": name,
        "trade_id": world.trade["id"],
    }
    if mobile:
        body["mobile"] = mobile
    worker: dict[str, Any] = await post(client, f"{WF}/workers", body)
    if verify:
        worker = await post(client, f"{WF}/workers/{worker['id']}/verify", {}, 200)
    return worker


async def test_a_worker_is_registered_once(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    base = {
        "contractor_id": world.contractor["id"],
        "full_name": "Ganesh",
        "trade_id": world.trade["id"],
    }
    await post(client, f"{WF}/workers", {**base, "contractor_id": str(uuid.uuid4())}, 404)
    await post(client, f"{WF}/workers", {**base, "trade_id": str(uuid.uuid4())}, 404)
    # Ravi Kumar (from the world) already has this mobile number.
    await post(client, f"{WF}/workers", {**base, "mobile": "9876543210"}, 409)

    ganesh = await new_worker(client, world, "Ganesh", "9123456780", verify=False)
    unknown_trade = await client.patch(
        f"{WF}/workers/{ganesh['id']}", json={"trade_id": str(uuid.uuid4())}
    )
    assert unknown_trade.status_code == 404
    taken = await client.patch(f"{WF}/workers/{ganesh['id']}", json={"mobile": "9876543210"})
    assert taken.status_code == 409
    renamed = await client.patch(f"{WF}/workers/{ganesh['id']}", json={"full_name": "Ganesh R"})
    assert renamed.status_code == 200
    assert renamed.json()["full_name"] == "Ganesh R"
    missing = await client.get(f"{WF}/workers/{uuid.uuid4()}")
    assert missing.status_code == 404


async def test_a_work_order_closes_only_when_nobody_is_left_on_it(client: AsyncClient) -> None:
    world = await build_world(client)
    # Still a draft: only an active work order can be closed, only a draft activated.
    draft = await post(
        client,
        f"{WF}/work-orders",
        {
            "work_order_no": "WO-002",
            "contractor_id": world.contractor["id"],
            "project_id": world.project["id"],
            "authorised_manpower": 2,
            "start_date": WORK_DAY.isoformat(),
        },
    )
    await post(client, f"{WF}/work-orders/{draft['id']}/close", {}, 409)
    await post(client, f"{WF}/work-orders/{world.work_order['id']}/activate", {}, 409)

    # The world's work order has Ravi allocated.
    await post(client, f"{WF}/work-orders/{world.work_order['id']}/close", {}, 409)
    allocation = world.allocation  # type: ignore[attr-defined]
    ended = await post(
        client, f"{WF}/allocations/{allocation['id']}/end", {"end_date": WORK_DAY.isoformat()}, 200
    )
    assert ended["end_date"] == WORK_DAY.isoformat()
    closed = await post(client, f"{WF}/work-orders/{world.work_order['id']}/close", {}, 200)
    assert closed["status"] == "closed"


async def test_wage_rates_change_within_their_period(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    orders = f"{WF}/work-orders/{world.work_order['id']}/rates"
    start = WORK_DAY - timedelta(days=30)
    await post(
        client,
        orders,
        {
            "trade_id": str(uuid.uuid4()),
            "daily_rate": "500.00",
            "effective_from": start.isoformat(),
        },
        404,
    )
    rates = (await client.get(orders)).json()
    rate = (rates["items"] if isinstance(rates, dict) else rates)[0]

    backwards = await client.patch(
        f"{orders}/{rate['id']}",
        json={"effective_to": (start - timedelta(days=1)).isoformat()},
    )
    assert backwards.status_code == 422
    raised = await client.patch(f"{orders}/{rate['id']}", json={"daily_rate": "850.00"})
    assert raised.status_code == 200, raised.text
    assert raised.json()["daily_rate"] in ("850.00", "850")


async def test_who_may_be_allocated_where(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    allocations = f"{WF}/allocations"
    start = (WORK_DAY - timedelta(days=5)).isoformat()

    pending = await new_worker(client, world, "Pending Pal", verify=False)
    await post(
        client,
        allocations,
        {"worker_id": pending["id"], "work_order_id": world.work_order["id"], "start_date": start},
        422,
    )

    # A worker of another contractor.
    other = await post(
        client, f"{BASE}/labour/contractors", {"name": "Other Works", "trade": "Masonry"}
    )
    stranger = await post(
        client,
        f"{WF}/workers",
        {"contractor_id": other["id"], "full_name": "Stranger", "trade_id": world.trade["id"]},
    )
    await post(client, f"{WF}/workers/{stranger['id']}/verify", {}, 200)
    await post(
        client,
        allocations,
        {"worker_id": stranger["id"], "work_order_id": world.work_order["id"], "start_date": start},
        422,
    )

    # Before the work order starts.
    too_early = (WORK_DAY - timedelta(days=90)).isoformat()
    await post(
        client,
        allocations,
        {
            "worker_id": world.worker["id"],
            "work_order_id": world.work_order["id"],
            "start_date": too_early,
        },
        422,
    )

    # A work order that is not active yet.
    project = await post(client, PROJECTS, {"name": "Birch", "status": "active"})
    draft = await post(
        client,
        f"{WF}/work-orders",
        {
            "work_order_no": "WO-DRAFT",
            "contractor_id": world.contractor["id"],
            "project_id": project["id"],
            "authorised_manpower": 1,
            "start_date": WORK_DAY.isoformat(),
        },
    )
    await post(
        client,
        allocations,
        {"worker_id": world.worker["id"], "work_order_id": draft["id"], "start_date": start},
        422,
    )

    first = await post(
        client,
        allocations,
        {
            "worker_id": world.worker["id"],
            "work_order_id": world.work_order["id"],
            "start_date": start,
        },
    )
    # The same worker twice over the same days.
    await post(
        client,
        allocations,
        {
            "worker_id": world.worker["id"],
            "work_order_id": world.work_order["id"],
            "start_date": start,
        },
        409,
    )
    assert first["worker_id"] == world.worker["id"]


async def test_authorised_manpower_can_only_be_exceeded_with_a_reason(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    project = await post(client, PROJECTS, {"name": "Oak", "status": "active"})
    small = await post(
        client,
        f"{WF}/work-orders",
        {
            "work_order_no": "WO-SMALL",
            "contractor_id": world.contractor["id"],
            "project_id": project["id"],
            "authorised_manpower": 1,
            "start_date": (WORK_DAY - timedelta(days=30)).isoformat(),
        },
    )
    await post(client, f"{WF}/work-orders/{small['id']}/activate", {}, 200)
    start = (WORK_DAY - timedelta(days=5)).isoformat()
    await post(
        client,
        f"{WF}/allocations",
        {"worker_id": world.worker["id"], "work_order_id": small["id"], "start_date": start},
    )
    second = await new_worker(client, world, "Second Hand")
    body = {"worker_id": second["id"], "work_order_id": small["id"], "start_date": start}
    await post(client, f"{WF}/allocations", body, 422)
    over = await post(
        client,
        f"{WF}/allocations",
        {**body, "override_reason": "Monsoon backlog approved by the PM."},
    )
    assert over["worker_id"] == second["id"]
