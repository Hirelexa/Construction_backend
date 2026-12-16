"""The contractor workspace: a labour contractor's own view of work orders, deployments, musters,
wage registers, billing and worker replacements, and HR's decision on a replacement."""

import uuid
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.service import IdentityService
from app.modules.hrms.workforce_models import ContractorUser
from tests.conftest import AppRole
from tests.hrms_support import (
    BASE,
    WF,
    WORK_DAY,
    World,
    allocate_to,
    build_world,
    lock_day,
    make_client,
    make_site,
    post,
    sign_in,
)

C = f"{BASE}/contractor"


@pytest.fixture(params=["superuser", "restricted"])
async def client(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    identity: IdentityService,
) -> AsyncClient:
    return await make_client(request.param, client, session, app_role, identity)


async def link_contractor(client: AsyncClient, session: AsyncSession, contractor_id: str) -> None:
    session.add(
        ContractorUser(
            contractor_id=uuid.UUID(contractor_id),
            account_id=client.contractor_account_id,  # type: ignore[attr-defined]
            organization_id=client.acme_id,  # type: ignore[attr-defined]
        )
    )
    await session.commit()


async def as_contractor(client: AsyncClient) -> dict[str, str]:
    """Switch the client to the contractor login; returns the admin headers to switch back."""
    admin = dict(client.headers)
    client.headers.clear()
    client.headers.update(await sign_in(client, "contractor@acme.test"))
    return admin


def back_to(client: AsyncClient, headers: dict[str, str]) -> None:
    client.headers.clear()
    client.headers.update(headers)


async def test_contractor_worker_pages_allow_unset_trade_and_skill_fields(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await build_world(client, allocate=False)
    await link_contractor(client, session, world.contractor["id"])
    await as_contractor(client)

    trades = await client.get(f"{C}/trades")
    assert trades.status_code == 200, trades.text
    trade = next(item for item in trades.json() if item["id"] == world.trade["id"])
    assert trade["skill_category"] is None

    workers = await client.get(f"{C}/workers?limit=100")
    assert workers.status_code == 200, workers.text
    worker = next(item for item in workers.json()["items"] if item["id"] == world.worker["id"])
    assert worker["skill_level"] is None


async def test_custom_trade_is_available_only_after_hr_verifies_worker(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await build_world(client, allocate=False)
    await link_contractor(client, session, world.contractor["id"])
    admin_headers = await as_contractor(client)

    response = await client.post(
        f"{C}/workers",
        json={
            "contractor_id": world.contractor["id"],
            "full_name": "Mina Thomas",
            "trade_id": None,
            "custom_trade_name": "Tile setter",
            "skill_level": "semi-skilled",
        },
    )
    assert response.status_code == 201, response.text
    worker = response.json()
    assert worker["trade_id"] is None
    assert worker["trade_name"] == "Tile setter"
    assert worker["status"] == "pending_verification"
    listed_workers = (await client.get(f"{C}/workers?limit=100")).json()["items"]
    listed_worker = next(item for item in listed_workers if item["id"] == worker["id"])
    assert listed_worker["trade_name"] == "Tile setter"
    trades_before = (await client.get(f"{C}/trades")).json()
    assert all(trade["name"] != "Tile setter" for trade in trades_before)

    back_to(client, admin_headers)
    notifications = await client.get("/api/v1/notifications")
    assert notifications.status_code == 200, notifications.text
    assert any(
        item["kind"] == "worker_submitted"
        and item["link"] == "/hrms/workforce"
        and "Mina Thomas" in (item["body"] or "")
        for item in notifications.json()["items"]
    )
    verified = await post(client, f"{WF}/workers/{worker['id']}/verify", {}, 200)
    assert verified["status"] == "active"
    assert verified["trade_id"] is not None
    assert verified["custom_trade_name"] is None
    trades_after = (await client.get(f"{WF}/trades?limit=100")).json()["items"]
    assert any(trade["name"] == "Tile setter" for trade in trades_after)


async def second_worker(
    client: AsyncClient, world: World, name: str = "Mohan Lal"
) -> dict[str, Any]:
    worker = await post(
        client,
        f"{WF}/workers",
        {
            "contractor_id": world.contractor["id"],
            "full_name": name,
            "trade_id": world.trade["id"],
        },
    )
    verified: dict[str, Any] = await post(client, f"{WF}/workers/{worker['id']}/verify", {}, 200)
    return verified


async def test_a_contractor_sees_their_own_workspace(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await build_world(client, allocate=False)
    await allocate_to(client, world, await make_site(client, world))
    roll = await lock_day(client, world, WORK_DAY - timedelta(days=1))
    await post(
        client,
        f"{BASE}/safety/toolbox-talks",
        {
            "project_id": world.project["id"],
            "talk_date": WORK_DAY.isoformat(),
            "topic": "Working at height",
            "conductor_name": "Safety officer",
            "attendee_count": 12,
        },
    )
    admin = await as_contractor(client)

    # Not linked to a contractor yet: nothing to show, and the page says why.
    assert (await client.get(f"{C}/summary")).status_code == 403
    assert (await client.get(f"{C}/musters")).status_code == 403

    back_to(client, admin)
    await link_contractor(client, session, world.contractor["id"])
    await as_contractor(client)

    summary = (await client.get(f"{C}/summary")).json()
    assert summary["contractors"] == 1
    assert summary["active_workers"] == 1
    assert summary["deployed_workers"] == 1
    assert summary["active_work_orders"] == 1
    assert summary["billable_musters"] == 1
    assert float(summary["billable_amount"]) == 800.0
    assert summary["open_invoices"] == 0

    orders = (await client.get(f"{C}/work-orders")).json()
    assert [o["work_order_no"] for o in orders] == ["WO-001"]
    assert orders[0]["project_name"] == "Cedar"
    assert orders[0]["allocated"] == 1

    deployments = (await client.get(f"{C}/deployments")).json()
    assert len(deployments) == 1
    assert deployments[0]["worker_name"] == "Ravi Kumar"
    assert deployments[0]["work_site_name"] == "Gate 1"
    assert deployments[0]["replacement_open"] is False

    talks = (await client.get(f"{C}/safety-talks")).json()
    assert talks["total"] == 1
    assert talks["items"][0]["topic"] == "Working at height"

    contacts = (await client.get(f"{C}/contacts")).json()
    assert [p["project_name"] for p in contacts["projects"]] == ["Cedar"]

    musters = (await client.get(f"{C}/musters")).json()
    assert musters["total"] == 1
    assert musters["items"][0]["work_order_no"] == "WO-001"
    detail = (await client.get(f"{C}/musters/{roll['id']}")).json()
    assert len(detail["lines"]) == 1
    assert detail["lines"][0]["attendance_id"]  # what a dispute points at


async def test_a_contractor_lists_their_attendance_and_disputes(
    client: AsyncClient, session: AsyncSession
) -> None:
    # Hours are numeric: the attendance list used to fail with a 500 serialising them as text.
    world = await build_world(client, allocate=False)
    await allocate_to(client, world, await make_site(client, world))
    await lock_day(client, world, WORK_DAY - timedelta(days=1))
    await link_contractor(client, session, world.contractor["id"])
    await as_contractor(client)

    attendance = await client.get(f"{C}/attendance?limit=100")
    assert attendance.status_code == 200, attendance.text
    rows = attendance.json()["items"]
    assert [r["worker_id"] for r in rows] == [world.worker["id"]]
    assert float(rows[0]["regular_hours"]) > 0
    disputes = await client.get(f"{C}/disputes?limit=100")
    assert disputes.status_code == 200, disputes.text


async def test_a_contractor_never_sees_another_firms_data(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await build_world(client, allocate=False)
    await allocate_to(client, world, await make_site(client, world))
    roll = await lock_day(client, world, WORK_DAY - timedelta(days=1))
    other = await post(
        client, f"{BASE}/labour/contractors", {"name": "Other Crew", "trade": "Carpentry"}
    )
    await link_contractor(client, session, other["id"])
    admin = await as_contractor(client)

    assert (await client.get(f"{C}/work-orders")).json() == []
    assert (await client.get(f"{C}/deployments")).json() == []
    assert (await client.get(f"{C}/musters")).json()["total"] == 0
    assert (await client.get(f"{C}/musters/{roll['id']}")).status_code == 404
    assert (await client.get(f"{C}/billable-musters")).json() == []
    assert (await client.get(f"{C}/safety-talks")).json()["total"] == 0

    # HR is not a contractor: these pages are for the firm's own people.
    back_to(client, admin)
    assert (await client.get(f"{C}/summary")).status_code == 403


async def test_wage_registers_show_only_approved_ones(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await build_world(client, allocate=False)
    await allocate_to(client, world, await make_site(client, world))
    await lock_day(client, world, WORK_DAY - timedelta(days=2), overtime="2")
    await lock_day(client, world, WORK_DAY - timedelta(days=1))
    register = await post(
        client,
        f"{BASE}/wage-registers",
        {
            "contractor_id": world.contractor["id"],
            "project_id": world.project["id"],
            "period_start": (WORK_DAY - timedelta(days=5)).isoformat(),
            "period_end": WORK_DAY.isoformat(),
        },
    )
    await link_contractor(client, session, world.contractor["id"])
    admin = await as_contractor(client)

    assert (await client.get(f"{C}/wage-registers")).json()["total"] == 0  # still a draft
    assert (await client.get(f"{C}/wage-registers/{register['id']}")).status_code == 404

    back_to(client, admin)
    await post(client, f"{BASE}/wage-registers/{register['id']}/approve", {}, 200)
    await as_contractor(client)
    listed = (await client.get(f"{C}/wage-registers")).json()
    assert listed["total"] == 1
    assert listed["items"][0]["project_name"] == "Cedar"
    assert float(listed["items"][0]["net_wages"]) == 1840.0
    detail = (await client.get(f"{C}/wage-registers/{register['id']}")).json()
    assert detail["lines"][0]["worker_name"] == "Ravi Kumar"
    assert detail["lines"][0]["daily_rate"] is None  # rates are HR's to see


async def test_billable_musters_shrink_once_invoiced_and_totals_are_checked(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await build_world(client, allocate=False)
    await allocate_to(client, world, await make_site(client, world))
    first = await lock_day(client, world, WORK_DAY - timedelta(days=2), overtime="2")
    second = await lock_day(client, world, WORK_DAY - timedelta(days=1))
    await link_contractor(client, session, world.contractor["id"])
    await as_contractor(client)

    billable = (await client.get(f"{C}/billable-musters")).json()
    assert {b["id"] for b in billable} == {first["id"], second["id"]}
    assert sum(float(b["total_wage"]) for b in billable) == 1840.0

    body = {
        "invoice_no": "INV-1",
        "work_order_id": world.work_order["id"],
        "muster_roll_ids": [first["id"]],
    }
    wrong = await client.post(f"{BASE}/invoices", json={**body, "declared_amount": "999.00"})
    assert wrong.status_code == 422  # the total must match the muster rolls
    invoice = await post(client, f"{BASE}/invoices", {**body, "declared_amount": "1040.00"})
    assert invoice["status"] == "submitted"

    left = (await client.get(f"{C}/billable-musters")).json()
    assert [b["id"] for b in left] == [second["id"]]
    summary = (await client.get(f"{C}/summary")).json()
    assert summary["open_invoices"] == 1
    assert float(summary["outstanding_amount"]) == 1040.0
    muster = (await client.get(f"{C}/musters/{first['id']}")).json()
    assert muster["invoice_id"] == invoice["id"]


async def test_replacement_request_is_approved_by_hr_and_swaps_the_deployment(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await build_world(client, allocate=False)
    await allocate_to(client, world, await make_site(client, world))
    substitute = await second_worker(client, world)
    await link_contractor(client, session, world.contractor["id"])
    admin = await as_contractor(client)

    deployment = (await client.get(f"{C}/deployments")).json()[0]
    request = {
        "allocation_id": deployment["allocation_id"],
        "reason_code": "absconded",
        "reason": "Left site without notice",
        "substitute_worker_id": substitute["id"],
    }
    # Only a verified worker of the same firm can step in; an unknown id is not found.
    missing = await client.post(
        f"{C}/replacements", json={**request, "substitute_worker_id": str(uuid.uuid4())}
    )
    assert missing.status_code == 404
    created = await post(client, f"{C}/replacements", request)
    assert created["status"] == "requested"
    assert created["worker_name"] == "Ravi Kumar"
    assert created["substitute_worker_name"] == "Mohan Lal"
    # One open request per deployment.
    assert (await client.post(f"{C}/replacements", json=request)).status_code == 409
    assert (await client.get(f"{C}/deployments")).json()[0]["replacement_open"] is True
    assert (await client.get(f"{C}/summary")).json()["open_replacements"] == 1
    # A contractor cannot decide their own request.
    denied = await client.post(
        f"{BASE}/workforce/replacements/{created['id']}/decision", json={"approve": True}
    )
    assert denied.status_code == 403

    back_to(client, admin)
    queue = (await client.get(f"{BASE}/workforce/replacements?replacement_status=requested")).json()
    assert [r["id"] for r in queue["items"]] == [created["id"]]
    # Rejecting needs a reason.
    no_reason = await client.post(
        f"{BASE}/workforce/replacements/{created['id']}/decision", json={"approve": False}
    )
    assert no_reason.status_code == 422
    approved = await post(
        client, f"{BASE}/workforce/replacements/{created['id']}/decision", {"approve": True}, 200
    )
    assert approved["status"] == "approved"
    # Decided once, final.
    again = await client.post(
        f"{BASE}/workforce/replacements/{created['id']}/decision", json={"approve": True}
    )
    assert again.status_code == 409

    allocations = (await client.get(f"{WF}/allocations?limit=50")).json()["items"]
    by_worker = {a["worker_id"]: a for a in allocations}
    assert by_worker[world.worker["id"]]["status"] == "ended"
    assert by_worker[substitute["id"]]["status"] == "active"
    assert by_worker[substitute["id"]]["work_site_id"] == deployment["work_site_id"]

    await as_contractor(client)
    now = (await client.get(f"{C}/deployments")).json()
    assert [d["worker_name"] for d in now] == ["Mohan Lal"]
    assert (await client.get(f"{C}/summary")).json()["open_replacements"] == 0


async def test_replacement_can_be_rejected_or_cancelled(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await build_world(client, allocate=False)
    await allocate_to(client, world, await make_site(client, world))
    await link_contractor(client, session, world.contractor["id"])
    admin = await as_contractor(client)
    allocation_id = (await client.get(f"{C}/deployments")).json()[0]["allocation_id"]
    body = {"allocation_id": allocation_id, "reason_code": "unfit", "reason": "Not fit for height"}

    first = await post(client, f"{C}/replacements", body)
    cancelled = await post(client, f"{C}/replacements/{first['id']}/cancel", {}, 200)
    assert cancelled["status"] == "cancelled"
    assert (await client.post(f"{C}/replacements/{first['id']}/cancel", json={})).status_code == 409

    second = await post(client, f"{C}/replacements", body)  # a new one is allowed after a cancel
    back_to(client, admin)
    rejected = await post(
        client,
        f"{BASE}/workforce/replacements/{second['id']}/decision",
        {"approve": False, "note": "Replacement not ready"},
        200,
    )
    assert rejected["status"] == "rejected"
    assert rejected["decision_note"] == "Replacement not ready"
    # The worker is still deployed.
    allocations = (await client.get(f"{WF}/allocations?limit=50")).json()["items"]
    assert [a["status"] for a in allocations] == ["active"]


async def test_a_contractor_cannot_replace_another_firms_worker(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await build_world(client, allocate=False)
    await allocate_to(client, world, await make_site(client, world))
    admin = dict(client.headers)
    allocation_id = (await client.get(f"{WF}/allocations")).json()["items"][0]["id"]
    other = await post(
        client, f"{BASE}/labour/contractors", {"name": "Other Crew", "trade": "Carpentry"}
    )
    await link_contractor(client, session, other["id"])
    await as_contractor(client)
    response = await client.post(
        f"{C}/replacements",
        json={"allocation_id": allocation_id, "reason_code": "other", "reason": "Not my worker"},
    )
    assert response.status_code == 404
    back_to(client, admin)


async def test_the_daily_headcount_log_ignores_generated_muster_rolls(
    client: AsyncClient,
) -> None:
    world = await build_world(client, allocate=False)
    await allocate_to(client, world, await make_site(client, world))
    await lock_day(client, world, WORK_DAY - timedelta(days=1))
    listed = await client.get(f"{BASE}/labour/muster-rolls")
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 0
