"""Manpower plans and coverage (HR-WFM-001), manpower requisitions (SITE-006) and worker transfers
(SITE-007): HR plans and decides, a Site Manager requests inside their own sites, and approving a
transfer ends the old allocation and starts the new one without overlapping."""

from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.models import ModuleRole, ModuleRolePermission
from app.modules.auth.service import IdentityService
from app.modules.hrms.manpower_service import today
from tests.conftest import AppRole
from tests.hrms_support import (
    BASE,
    PROJECTS,
    SITE,
    WF,
    WORK_DAY,
    World,
    allocate_to,
    build_world,
    make_client,
    make_site,
    post,
    sign_in,
)

PLANS = f"{BASE}/manpower-plans"
REQS = f"{BASE}/manpower-requisitions"
TRANSFERS = f"{WF}/transfers"


@pytest.fixture(params=["superuser", "restricted"])
async def client(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    identity: IdentityService,
) -> AsyncClient:
    return await make_client(request.param, client, session, app_role, identity)


async def let_site_manager_request(session: AsyncSession) -> None:
    role = await session.scalar(select(ModuleRole).where(ModuleRole.name == "Test site manager"))
    assert role is not None
    session.add(ModuleRolePermission(role_id=role.id, permission="hrms:manpower_request"))
    await session.commit()


async def as_user(client: AsyncClient, email: str) -> dict[str, str]:
    """Sign in as ``email``; returns the previous headers to switch back."""
    previous = dict(client.headers)
    client.headers.clear()
    client.headers.update(await sign_in(client, email))
    return previous


def back(client: AsyncClient, headers: dict[str, str]) -> None:
    client.headers.clear()
    client.headers.update(headers)


async def assign_manager(client: AsyncClient, world: World, site_id: str) -> None:
    await post(
        client,
        f"{SITE}/assignments",
        {
            "account_id": str(client.manager_account_id),  # type: ignore[attr-defined]
            "project_id": world.project["id"],
            "work_site_id": site_id,
        },
    )


async def second_order(
    client: AsyncClient, contractor_id: str, number: str, name: str
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """A new project with one site and an active work order of ``contractor_id``."""
    project = await post(client, PROJECTS, {"name": name, "status": "active"})
    order = await post(
        client,
        f"{WF}/work-orders",
        {
            "work_order_no": number,
            "contractor_id": contractor_id,
            "project_id": project["id"],
            "authorised_manpower": 5,
            "start_date": (WORK_DAY - timedelta(days=30)).isoformat(),
        },
    )
    await post(client, f"{WF}/work-orders/{order['id']}/activate", {}, 200)
    site = await post(
        client,
        f"{BASE}/work-sites",
        {"project_id": project["id"], "name": f"{name} gate", "latitude": 1, "longitude": 1},
    )
    return project, order, site["id"]


def plan_body(world: World, **extra: Any) -> dict[str, Any]:
    return {
        "project_id": world.project["id"],
        "trade_id": world.trade["id"],
        "required_count": 3,
        "start_date": (WORK_DAY - timedelta(days=5)).isoformat(),
        **extra,
    }


async def test_hr_plans_headcount_and_sees_planned_deployed_present_and_shortage(
    client: AsyncClient,
) -> None:
    world = await build_world(client, allocate=False)
    site = await make_site(client, world)
    await allocate_to(client, world, site)  # one mason deployed at the site
    plan = await post(client, PLANS, plan_body(world, estimated_daily_cost="2400.00"))
    assert plan["trade_name"] == "Mason"
    assert plan["project_name"] == "Cedar"
    await post(client, PLANS, plan_body(world, skill_level="skilled", required_count=2))
    await post(client, PLANS, plan_body(world, work_site_id=site, required_count=1))

    await post(
        client,
        f"{SITE}/attendance",
        {
            "worker_id": world.worker["id"],
            "work_date": WORK_DAY.isoformat(),
            "shift_id": world.shift["id"],
            "status": "present",
        },
    )
    coverage = (await client.get(f"{PLANS}/coverage", params={"on": str(WORK_DAY)})).json()
    lines = {(line["skill_level"], line["work_site_id"]): line for line in coverage["items"]}
    project_wide = lines[(None, None)]
    assert (project_wide["deployed"], project_wide["present"], project_wide["shortage"]) == (
        1,
        1,
        2,
    )
    assert lines[("skilled", None)]["deployed"] == 0  # the worker has no skill level
    at_site = lines[(None, site)]
    assert (at_site["deployed"], at_site["present"], at_site["shortage"]) == (1, 1, 0)
    # The trade summary counts the worker once although two Mason lines match them.
    assert [
        (t["trade_name"], t["planned"], t["deployed"], t["present"], t["shortage"])
        for t in coverage["trades"]
    ] == [("Mason", 6, 1, 1, 5)]
    assert (coverage["required"], coverage["deployed"], coverage["shortage"]) == (6, 1, 5)

    # A plan line that has not started yet is not counted.
    future = (WORK_DAY + timedelta(days=30)).isoformat()
    later = await post(client, PLANS, plan_body(world, start_date=future))
    coverage = (await client.get(f"{PLANS}/coverage", params={"on": str(WORK_DAY)})).json()
    assert coverage["total"] == 3

    changed = await client.patch(
        f"{PLANS}/{later['id']}", json={"required_count": 4, "status": "closed"}
    )
    assert changed.status_code == 200, changed.text
    assert (changed.json()["required_count"], changed.json()["status"]) == (4, "closed")
    listed = (await client.get(PLANS, params={"plan_status": "closed"})).json()
    assert [p["id"] for p in listed["items"]] == [later["id"]]


async def test_plan_links_must_belong_to_the_project(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    oak = await post(client, PROJECTS, {"name": "Oak", "status": "active"})
    other_site = (
        await client.post(
            f"{BASE}/work-sites",
            json={"project_id": oak["id"], "name": "Oak gate", "latitude": 1, "longitude": 1},
        )
    ).json()["id"]
    bad = await client.post(PLANS, json=plan_body(world, work_site_id=other_site))
    assert bad.status_code == 422
    backwards = plan_body(world, end_date=(WORK_DAY - timedelta(days=10)).isoformat())
    assert (await client.post(PLANS, json=backwards)).status_code == 422
    assert (await client.post(PLANS, json=plan_body(world, required_count=0))).status_code == 422


async def test_a_site_manager_sees_and_requests_only_for_their_own_site(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await build_world(client, allocate=False)
    gate = await make_site(client, world, "Gate 1")
    tower = await make_site(client, world, "Tower B")
    await assign_manager(client, world, gate)
    await post(client, PLANS, plan_body(world))  # project wide
    mine = await post(client, PLANS, plan_body(world, work_site_id=gate))
    await post(client, PLANS, plan_body(world, work_site_id=tower))
    await let_site_manager_request(session)

    admin = await as_user(client, "manager@acme.test")
    coverage = (await client.get(f"{PLANS}/coverage")).json()
    assert [line["id"] for line in coverage["items"]] == [mine["id"]]
    assert (await client.post(PLANS, json=plan_body(world))).status_code == 403

    request = {
        "project_id": world.project["id"],
        "trade_id": world.trade["id"],
        "required_count": 4,
        "needed_from": today().isoformat(),
        "duration_days": 20,
        "priority": "urgent",
        "fulfillment_mode": "contractor",
        "justification": "Slab casting next week",
    }
    elsewhere = await client.post(REQS, json={**request, "work_site_id": tower})
    assert elsewhere.status_code == 403
    assert (await client.post(REQS, json=request)).status_code == 422  # a site is required
    created = await post(client, REQS, {**request, "work_site_id": gate})
    assert (created["status"], created["trade_name"], created["work_site_name"]) == (
        "pending",
        "Mason",
        "Gate 1",
    )
    past = {**request, "work_site_id": gate, "needed_from": str(today() - timedelta(days=1))}
    assert (await client.post(REQS, json=past)).status_code == 422
    # Only HR decides.
    approve = await client.post(f"{REQS}/{created['id']}/decision", json={"decision": "approve"})
    assert approve.status_code == 403
    back(client, admin)

    assert created["can_cancel"] is True
    hr_inbox = (await client.get("/api/v1/notifications")).json()["items"]
    assert any(
        n["kind"] == "manpower_requested" and n["link"] == "/hrms/workforce?tab=requisitions"
        for n in hr_inbox
    )

    # HR raises one for the tower (the site manager does not see it) and one for the gate (seen,
    # but only HR or its requester may cancel it).
    at_tower = await post(client, REQS, {**request, "work_site_id": tower})
    hr_gate = await post(client, REQS, {**request, "work_site_id": gate})
    admin = await as_user(client, "manager@acme.test")
    seen = {r["id"]: r for r in (await client.get(REQS)).json()["items"]}
    assert set(seen) == {created["id"], hr_gate["id"]}
    assert (seen[created["id"]]["can_cancel"], seen[hr_gate["id"]]["can_cancel"]) == (True, False)
    refused = await client.post(f"{REQS}/{hr_gate['id']}/decision", json={"decision": "cancel"})
    assert refused.status_code == 404
    cancelled = await post(client, f"{REQS}/{created['id']}/decision", {"decision": "cancel"}, 200)
    assert (cancelled["status"], cancelled["can_cancel"]) == ("cancelled", False)
    back(client, admin)

    # Deciding tells only the managers of the request's site.
    for row, note in ((hr_gate, "Gate approved"), (at_tower, "Tower approved")):
        await post(
            client, f"{REQS}/{row['id']}/decision", {"decision": "approve", "note": note}, 200
        )
    admin = await as_user(client, "manager@acme.test")
    told = [
        n["body"]
        for n in (await client.get("/api/v1/notifications")).json()["items"]
        if n["kind"] == "manpower_approved"
    ]
    assert told == ["Gate approved"]
    back(client, admin)


async def test_hr_approves_rejects_and_fulfils_requisitions(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    body = {
        "project_id": world.project["id"],
        "work_site_id": await make_site(client, world),
        "trade_id": world.trade["id"],
        "required_count": 2,
        "needed_from": today().isoformat(),
        "duration_days": 10,
        "justification": "Plastering behind schedule",
    }
    first = await post(client, REQS, body)
    assert (first["priority"], first["fulfillment_mode"]) == ("medium", "undecided")
    no_note = await client.post(f"{REQS}/{first['id']}/decision", json={"decision": "reject"})
    assert no_note.status_code == 422
    early = await client.post(f"{REQS}/{first['id']}/decision", json={"decision": "fulfil"})
    assert early.status_code == 409
    approved = await post(
        client, f"{REQS}/{first['id']}/decision", {"decision": "approve", "note": "OK"}, 200
    )
    assert (approved["status"], approved["decision_note"]) == ("approved", "OK")
    assert approved["decided_at"] is not None
    fulfilled = await post(client, f"{REQS}/{first['id']}/decision", {"decision": "fulfil"}, 200)
    assert fulfilled["status"] == "fulfilled"
    assert fulfilled["fulfilled_at"] is not None
    again = await client.post(f"{REQS}/{first['id']}/decision", json={"decision": "approve"})
    assert again.status_code == 409

    second = await post(client, REQS, body)
    rejected = await post(
        client,
        f"{REQS}/{second['id']}/decision",
        {"decision": "reject", "note": "Use the existing gang"},
        200,
    )
    assert rejected["status"] == "rejected"
    pending = (await client.get(REQS, params={"requisition_status": "rejected"})).json()
    assert [r["id"] for r in pending["items"]] == [second["id"]]


async def allocations_of(client: AsyncClient, worker_id: str) -> dict[str, dict[str, Any]]:
    rows = (await client.get(f"{WF}/allocations", params={"worker_id": worker_id})).json()
    return {r["id"]: r for r in rows["items"]}


async def test_plan_options_list_the_projects_sites_activities_and_shifts(
    client: AsyncClient,
) -> None:
    world = await build_world(client, allocate=False)
    await make_site(client, world)
    options = (
        await client.get(f"{PLANS}/options", params={"project_id": world.project["id"]})
    ).json()
    assert [s["name"] for s in options["sites"]] == ["Gate 1"]
    assert [s["name"] for s in options["shifts"]] == ["Day"]
    assert options["activities"] == []
    projects = (await client.get(f"{PLANS}/projects")).json()
    assert [p["name"] for p in projects] == ["Cedar"]


async def test_an_approved_transfer_ends_the_old_allocation_and_starts_the_new_one(
    client: AsyncClient,
) -> None:
    world = await build_world(client, allocate=False)
    allocation = await allocate_to(client, world, await make_site(client, world))
    _, order, oak_site = await second_order(client, world.contractor["id"], "WO-002", "Oak")

    deployed = (await client.get(f"{TRANSFERS}/deployed")).json()
    assert [d["worker_name"] for d in deployed["items"]] == ["Ravi Kumar"]
    targets = (
        await client.get(f"{TRANSFERS}/targets", params={"allocation_id": allocation["id"]})
    ).json()
    oak_target = next(t for t in targets if t["work_order_id"] == order["id"])
    assert [s["name"] for s in oak_target["sites"]] == ["Oak gate"]

    effective = today() + timedelta(days=3)
    body = {
        "from_allocation_id": allocation["id"],
        "to_work_order_id": order["id"],
        "to_site_id": oak_site,
        "effective_date": effective.isoformat(),
        "reason": "Oak needs masons for the podium",
    }
    backdated = {**body, "effective_date": (today() - timedelta(days=1)).isoformat()}
    assert (await client.post(TRANSFERS, json=backdated)).status_code == 422
    no_site = {k: v for k, v in body.items() if k != "to_site_id"}
    assert (await client.post(TRANSFERS, json=no_site)).status_code == 422
    transfer = await post(client, TRANSFERS, body)
    assert (transfer["status"], transfer["to_project_name"], transfer["to_site_name"]) == (
        "requested",
        "Oak",
        "Oak gate",
    )
    assert (transfer["from_work_order_no"], transfer["from_site_name"]) == ("WO-001", "Gate 1")
    assert (await client.post(TRANSFERS, json=body)).status_code == 409  # one open at a time
    assert (await client.get(f"{TRANSFERS}/deployed")).json()["items"][0]["transfer_open"]

    approved = await post(
        client, f"{TRANSFERS}/{transfer['id']}/decision", {"decision": "approve"}, 200
    )
    assert approved["status"] == "approved"
    rows = await allocations_of(client, world.worker["id"])
    old, new = rows[allocation["id"]], rows[approved["to_allocation_id"]]
    assert old["end_date"] == (effective - timedelta(days=1)).isoformat()
    assert old["status"] == "active"  # still on site until the day before
    assert (new["start_date"], new["status"], new["work_site_id"], new["work_order_id"]) == (
        effective.isoformat(),
        "active",
        oak_site,
        order["id"],
    )
    again = await client.post(
        f"{TRANSFERS}/{transfer['id']}/decision", json={"decision": "approve"}
    )
    assert again.status_code == 409


async def test_a_transfer_from_today_ends_the_old_allocation_at_once(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    allocation = await allocate_to(client, world, await make_site(client, world))
    tower = await make_site(client, world, "Tower B")
    transfer = await post(
        client,
        TRANSFERS,
        {
            "from_allocation_id": allocation["id"],
            "to_work_order_id": world.work_order["id"],
            "to_site_id": tower,
            "effective_date": today().isoformat(),
            "reason": "Move to the tower",
        },
    )
    approved = await post(
        client, f"{TRANSFERS}/{transfer['id']}/decision", {"decision": "approve"}, 200
    )
    rows = await allocations_of(client, world.worker["id"])
    old = rows[allocation["id"]]
    assert (old["status"], old["end_date"]) == (
        "ended",
        (today() - timedelta(days=1)).isoformat(),
    )
    new = rows[approved["to_allocation_id"]]
    assert (new["work_site_id"], new["start_date"]) == (tower, today().isoformat())


async def test_a_deployment_without_a_site_cannot_be_transferred(client: AsyncClient) -> None:
    world = await build_world(client)  # deployed without a site
    allocation: dict[str, Any] = world.allocation  # type: ignore[attr-defined]
    _, order, oak_site = await second_order(client, world.contractor["id"], "WO-002", "Oak")
    assert (await client.get(f"{TRANSFERS}/deployed")).json()["items"] == []
    response = await client.post(
        TRANSFERS,
        json={
            "from_allocation_id": allocation["id"],
            "to_work_order_id": order["id"],
            "to_site_id": oak_site,
            "effective_date": today().isoformat(),
            "reason": "Oak needs masons",
        },
    )
    assert response.status_code == 422


async def test_transfers_stay_with_the_same_contractor_and_need_hr(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await build_world(client, allocate=False)
    gate = await make_site(client, world)
    allocation = await allocate_to(client, world, gate)
    other = await post(client, f"{BASE}/labour/contractors", {"name": "Bright", "trade": "Masonry"})
    _, foreign, pine_site = await second_order(client, other["id"], "WO-009", "Pine")
    _, oak_order, oak_site = await second_order(client, world.contractor["id"], "WO-002", "Oak")
    body = {
        "from_allocation_id": allocation["id"],
        "to_work_order_id": foreign["id"],
        "to_site_id": pine_site,
        "effective_date": (today() + timedelta(days=1)).isoformat(),
        "reason": "Short at Pine",
    }
    assert (await client.post(TRANSFERS, json=body)).status_code == 422
    same_place = {**body, "to_work_order_id": world.work_order["id"], "to_site_id": gate}
    assert (await client.post(TRANSFERS, json=same_place)).status_code == 422
    wrong_site = {**body, "to_work_order_id": oak_order["id"], "to_site_id": gate}
    assert (await client.post(TRANSFERS, json=wrong_site)).status_code == 422
    to_oak = {**body, "to_work_order_id": oak_order["id"], "to_site_id": oak_site}

    # The site manager of the gate raises one, cannot approve it, and may cancel it.
    await assign_manager(client, world, gate)
    await let_site_manager_request(session)
    admin = await as_user(client, "manager@acme.test")
    raised = await post(client, TRANSFERS, to_oak)
    refused = await client.post(
        f"{TRANSFERS}/{raised['id']}/decision", json={"decision": "approve"}
    )
    assert refused.status_code == 403
    assert [t["id"] for t in (await client.get(TRANSFERS)).json()["items"]] == [raised["id"]]
    cancelled = await post(
        client, f"{TRANSFERS}/{raised['id']}/decision", {"decision": "cancel"}, 200
    )
    assert cancelled["status"] == "cancelled"
    back(client, admin)

    # HR rejects with a reason; nothing moves.
    again = await post(client, TRANSFERS, to_oak)
    no_note = await client.post(f"{TRANSFERS}/{again['id']}/decision", json={"decision": "reject"})
    assert no_note.status_code == 422
    rejected = await post(
        client,
        f"{TRANSFERS}/{again['id']}/decision",
        {"decision": "reject", "note": "Gate is short too"},
        200,
    )
    assert rejected["status"] == "rejected"
    still = (await allocations_of(client, world.worker["id"]))[allocation["id"]]
    assert (still["status"], still["end_date"]) == ("active", None)


async def test_a_transfer_cannot_take_effect_before_the_deployment_starts(
    client: AsyncClient,
) -> None:
    world = await build_world(client, allocate=False)
    gate = await make_site(client, world)
    tower = await make_site(client, world, "Tower B")
    starts = today() + timedelta(days=5)
    allocation = await post(
        client,
        f"{WF}/allocations",
        {
            "worker_id": world.worker["id"],
            "work_order_id": world.work_order["id"],
            "work_site_id": gate,
            "start_date": starts.isoformat(),
        },
    )
    body = {
        "from_allocation_id": allocation["id"],
        "to_work_order_id": world.work_order["id"],
        "to_site_id": tower,
        "effective_date": (starts - timedelta(days=2)).isoformat(),
        "reason": "Move before they start",
    }
    assert (await client.post(TRANSFERS, json=body)).status_code == 409
    on_start = await post(client, TRANSFERS, {**body, "effective_date": starts.isoformat()})
    assert on_start["can_cancel"] is True
    hr_inbox = (await client.get("/api/v1/notifications")).json()["items"]
    assert any(n["link"] == "/hrms/workforce?tab=transfers" for n in hr_inbox)
