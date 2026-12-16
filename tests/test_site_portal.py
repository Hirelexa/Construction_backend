"""The Site Manager portal: scope, today's summary, pick-lists and attendance as the screens use it."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.service import IdentityService
from tests.conftest import AppRole
from tests.hrms_support import (
    BASE,
    SITE,
    WORK_DAY,
    World,
    build_world,
    make_client,
    make_site,
    post,
    sign_in,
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


async def as_manager(client: AsyncClient, world: World, site_id: str) -> dict[str, str]:
    """Allocate the worker to a site, assign the manager to the project, and sign them in."""
    admin = dict(client.headers)
    await post(
        client,
        f"{BASE}/workforce/allocations",
        {
            "worker_id": world.worker["id"],
            "work_order_id": world.work_order["id"],
            "work_site_id": site_id,
            "start_date": (WORK_DAY - timedelta(days=10)).isoformat(),
        },
    )
    await post(
        client,
        f"{SITE}/assignments",
        {"account_id": str(client.manager_account_id), "project_id": world.project["id"]},  # type: ignore[attr-defined]
    )
    client.headers.clear()
    client.headers.update(await sign_in(client, "manager@acme.test"))
    return admin


def body(world: World, site_id: str, ref: uuid.UUID, **extra: Any) -> dict[str, Any]:
    return {
        "client_ref": str(ref),
        "work_date": WORK_DAY.isoformat(),
        "project_id": world.project["id"],
        "work_site_id": site_id,
        "contractor_id": world.contractor["id"],
        "work_order_id": world.work_order["id"],
        "worker_id": world.worker["id"],
        "shift_id": world.shift["id"],
        "status": "present",
        **extra,
    }


async def test_a_site_manager_sees_their_scope_and_the_pick_lists(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    site_id = await make_site(client, world)
    await as_manager(client, world, site_id)

    scope = (await client.get(f"{BASE}/site/me/scope")).json()
    assert [a["project_name"] for a in scope["assignments"]] == ["Cedar"]
    assert scope["assignments"][0]["role"] == "site_manager"

    query = f"project_id={world.project['id']}&work_date={WORK_DAY.isoformat()}"
    options = (await client.get(f"{BASE}/site/attendance-options?{query}")).json()
    assert [s["name"] for s in options["sites"]] == ["Gate 1"]
    assert options["workers"] == []  # workers appear once a site is chosen
    chosen = (
        await client.get(f"{BASE}/site/attendance-options?{query}&work_site_id={site_id}")
    ).json()
    assert [w["full_name"] for w in chosen["workers"]] == ["Ravi Kumar"]
    assert chosen["workers"][0]["work_order_no"] == "WO-001"
    assert [s["name"] for s in chosen["shifts"]] == ["Day"]

    other = uuid.uuid4()
    outside = await client.get(
        f"{BASE}/site/attendance-options?project_id={other}&work_date={WORK_DAY.isoformat()}"
    )
    assert outside.status_code == 404


async def test_a_site_manager_reads_the_shift_list_but_cannot_add_a_shift(
    client: AsyncClient,
) -> None:
    # The muster screen fills its shift filter from /hrms/shifts; it returned 403 for site staff.
    world = await build_world(client, allocate=False)
    site_id = await make_site(client, world)
    await as_manager(client, world, site_id)

    shifts = await client.get(f"{BASE}/shifts?limit=100&status=active")
    assert shifts.status_code == 200, shifts.text
    assert [s["name"] for s in shifts.json()["items"]] == ["Day"]

    add = await client.post(
        f"{BASE}/shifts", json={"name": "Night", "start_time": "20:00", "end_time": "05:00"}
    )
    assert add.status_code == 403


async def test_a_site_manager_leave_request_notifies_their_manager(client: AsyncClient) -> None:
    admin_headers = dict(client.headers)
    policy = await client.post(
        f"{BASE}/leave/policies",
        json={"name": "Casual Leave", "code": "CL", "annual_quota_days": "12.0"},
    )
    assert policy.status_code == 201, policy.text

    admin = await client.get("/api/v1/auth/me")
    assert admin.status_code == 200, admin.text
    supervisor_employee = await client.post(
        f"{BASE}/employees",
        json={
            "full_name": "HR Administrator",
            "email": "admin@acme.test",
            "user_id": admin.json()["id"],
            "joined_on": "2026-01-01",
        },
    )
    assert supervisor_employee.status_code == 201, supervisor_employee.text

    manager_headers = await sign_in(client, "manager@acme.test")
    manager = await client.get("/api/v1/auth/me", headers=manager_headers)
    assert manager.status_code == 200, manager.text
    site_manager_employee = await client.post(
        f"{BASE}/employees",
        json={
            "full_name": "Site Manager",
            "email": "manager@acme.test",
            "user_id": manager.json()["id"],
            "manager_id": supervisor_employee.json()["id"],
            "joined_on": "2026-01-01",
        },
    )
    assert site_manager_employee.status_code == 201, site_manager_employee.text

    leave = await client.post(
        f"{BASE}/leave/my-requests",
        headers=manager_headers,
        json={
            "policy_id": policy.json()["id"],
            "start_date": "2026-12-10",
            "end_date": "2026-12-10",
            "reason": "Personal leave",
        },
    )
    assert leave.status_code == 201, leave.text

    notifications = await client.get("/api/v1/notifications", headers=admin_headers)
    assert notifications.status_code == 200, notifications.text
    leave_notification = next(
        item for item in notifications.json()["items"] if item["kind"] == "leave_requested"
    )
    assert leave_notification["title"] == "Leave request from Site Manager"
    assert leave_notification["link"] == "/hrms"


async def test_attendance_is_recorded_once_per_request_and_can_be_corrected(
    client: AsyncClient,
) -> None:
    world = await build_world(client, allocate=False)
    site_id = await make_site(client, world)
    await as_manager(client, world, site_id)
    ref = uuid.uuid4()
    day = datetime.combine(WORK_DAY, datetime.min.time(), tzinfo=UTC)

    created = await client.post(
        f"{BASE}/site-attendance",
        json=body(world, site_id, ref, check_in_at=(day + timedelta(hours=8)).isoformat()),
    )
    assert created.status_code == 201, created.text
    record = created.json()
    assert record["state"] == "recorded"
    assert record["daily_rate"] is None  # a site manager does not see rates

    # The same request again is a retry, not a new record or an error.
    again = await client.post(
        f"{BASE}/site-attendance",
        json=body(world, site_id, ref, check_in_at=(day + timedelta(hours=8)).isoformat()),
    )
    assert again.status_code == 200
    assert again.json()["id"] == record["id"]
    # The same request id on a different day is refused.
    clash = await client.post(
        f"{BASE}/site-attendance", json=body(world, site_id, ref, status="absent")
    )
    assert clash.status_code == 409
    # A deployment mismatch is refused.
    wrong = await client.post(
        f"{BASE}/site-attendance",
        json={**body(world, site_id, uuid.uuid4()), "work_order_id": str(uuid.uuid4())},
    )
    assert wrong.status_code == 422

    listed = (await client.get(f"{BASE}/site-attendance?from={WORK_DAY}&to={WORK_DAY}")).json()
    assert listed["total"] == 1

    # Today the worker has no check-out: it shows as an exception until fixed.
    exceptions = (await client.get(f"{BASE}/site/exceptions?work_date={WORK_DAY}")).json()
    assert [e["kind"] for e in exceptions] == ["missing_check_out"]

    fixed = await client.patch(
        f"{BASE}/site-attendance/{record['id']}",
        json={
            "check_out_at": (day + timedelta(hours=17)).isoformat(),
            "reason": "Worker left at five",
        },
    )
    assert fixed.status_code == 200, fixed.text
    assert fixed.json()["check_out_at"] is not None
    backwards = await client.patch(
        f"{BASE}/site-attendance/{record['id']}",
        json={"check_out_at": (day + timedelta(hours=7)).isoformat(), "reason": "Typo"},
    )
    assert backwards.status_code == 422
    no_reason = await client.patch(
        f"{BASE}/site-attendance/{record['id']}", json={"status": "absent"}
    )
    assert no_reason.status_code == 422
    history = (await client.get(f"{BASE}/site-attendance/{record['id']}/changes")).json()
    assert [h["field"] for h in history] == ["check_out_at"]
    assert history[0]["reason"] == "Worker left at five"
    assert (await client.get(f"{BASE}/site/exceptions?work_date={WORK_DAY}")).json() == []


async def test_home_summary_counts_the_day_and_lists_who_is_not_marked(
    client: AsyncClient,
) -> None:
    world = await build_world(client, allocate=False)
    site_id = await make_site(client, world)
    await as_manager(client, world, site_id)

    before = (await client.get(f"{BASE}/site/home/summary?work_date={WORK_DAY}")).json()
    assert before["deployed_workers"] == 1
    assert before["attendance_recorded"] == 0
    assert before["not_yet_marked"] == 1
    assert [
        e["kind"] for e in (await client.get(f"{BASE}/site/exceptions?work_date={WORK_DAY}")).json()
    ] == ["not_marked"]

    await post(client, f"{BASE}/site-attendance", body(world, site_id, uuid.uuid4()))
    after = (await client.get(f"{BASE}/site/home/summary?work_date={WORK_DAY}")).json()
    assert (after["attendance_recorded"], after["present"], after["not_yet_marked"]) == (1, 1, 0)


async def test_bulk_attendance_reports_each_record(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    site_id = await make_site(client, world)
    admin = await as_manager(client, world, site_id)
    client.headers.clear()
    client.headers.update(admin)  # the manager role in these tests has no bulk permission

    ok = body(world, site_id, uuid.uuid4())
    bad = {
        **body(world, site_id, uuid.uuid4()),
        "work_date": (WORK_DAY - timedelta(days=60)).isoformat(),
    }
    response = await client.post(f"{BASE}/site-attendance/bulk", json={"records": [ok, bad, ok]})
    assert response.status_code == 207, response.text
    results = response.json()["results"]
    assert [r["result"] for r in results] == ["created", "rejected", "duplicate"]
    assert results[1]["message"]
