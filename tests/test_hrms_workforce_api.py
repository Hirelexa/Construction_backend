"""Contract workforce API: workers, work orders, rates, allocations, daily attendance, muster rolls.

Runs as superuser and as the restricted application role (row level security on).
"""

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import today_in
from app.modules.auth.service import IdentityService
from app.modules.hrms.billing_models import LabourCostEntry
from app.modules.hrms.site_models import SiteAssignment
from app.modules.hrms.workforce_schemas import WorkerCreate, checked_id_number, worker_mobile
from tests.conftest import AppRole
from tests.hrms_support import (
    BASE,
    SITE,
    WF,
    WORK_DAY,
    build_world,
    make_client,
    make_site,
    post,
    sign_in,
)
from tests.test_flows_api import Outbox


@pytest.fixture(params=["superuser", "restricted"])
async def client(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    identity: IdentityService,
) -> AsyncClient:
    return await make_client(request.param, client, session, app_role, identity)


async def test_worker_must_be_verified_before_allocation_and_rates_cannot_overlap(
    client: AsyncClient,
) -> None:
    world = await build_world(client, allocate=False)
    pending = await post(
        client,
        f"{WF}/workers",
        {
            "contractor_id": world.contractor["id"],
            "full_name": "Sunil",
            "trade_id": world.trade["id"],
        },
    )
    body = {
        "worker_id": pending["id"],
        "work_order_id": world.work_order["id"],
        "start_date": WORK_DAY.isoformat(),
    }
    assert (await post(client, f"{WF}/allocations", body, 422))["error"]["code"]
    # A second open-ended rate for the same trade starts inside the first: rejected.
    overlap = {
        "trade_id": world.trade["id"],
        "daily_rate": "900.00",
        "effective_from": WORK_DAY.isoformat(),
    }
    await post(client, f"{WF}/work-orders/{world.work_order['id']}/rates", overlap, 409)
    # The same mobile number cannot register twice.
    await post(
        client,
        f"{WF}/workers",
        {
            "contractor_id": world.contractor["id"],
            "full_name": "Dup",
            "trade_id": world.trade["id"],
            "mobile": "9876543210",
        },
        409,
    )


async def test_hr_can_register_and_verify_a_worker_with_a_custom_trade(
    client: AsyncClient,
) -> None:
    world = await build_world(client, allocate=False)
    worker = await post(
        client,
        f"{WF}/workers",
        {
            "contractor_id": world.contractor["id"],
            "full_name": "Nina Thomas",
            "trade_id": None,
            "custom_trade_name": "Boxer",
            "skill_level": "semi-skilled",
        },
    )
    assert worker["status"] == "pending_verification"
    assert worker["trade_id"] is None
    assert worker["custom_trade_name"] == "Boxer"
    assert worker["skill_level"] == "semi-skilled"

    verified = await post(client, f"{WF}/workers/{worker['id']}/verify", {}, 200)
    assert verified["status"] == "active"
    assert verified["custom_trade_name"] is None
    trades = (await client.get(f"{WF}/trades?limit=100")).json()["items"]
    assert any(trade["name"] == "Boxer" for trade in trades)


async def test_attendance_through_muster_roll_lock(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await build_world(client, allocate=False)
    # Allocation needs a work site: create one through the attendance module and allocate there.
    sites = await client.post(
        f"{BASE}/work-sites",
        json={
            "project_id": world.project["id"],
            "name": "Gate 1",
            "latitude": 12.9,
            "longitude": 77.5,
        },
    )
    assert sites.status_code == 201, sites.text
    site_id = sites.json()["id"]
    await post(
        client,
        f"{WF}/allocations",
        {
            "worker_id": world.worker["id"],
            "work_order_id": world.work_order["id"],
            "work_site_id": site_id,
            "start_date": (WORK_DAY - timedelta(days=10)).isoformat(),
        },
    )
    entry = {
        "worker_id": world.worker["id"],
        "work_date": WORK_DAY.isoformat(),
        "shift_id": world.shift["id"],
        "status": "present",
        "overtime_hours": "2",
    }
    record = await post(client, f"{SITE}/attendance", entry)
    assert record["state"] == "recorded"
    assert Decimal(record["payable_days"]) == Decimal("1.0")
    assert Decimal(record["total_wage"]) == Decimal("1040.00")  # 800 + 2 * 120
    await post(client, f"{SITE}/attendance", entry, 409)  # one record per worker, day and shift
    over = {**entry, "work_date": (WORK_DAY - timedelta(days=1)).isoformat(), "overtime_hours": "5"}
    await post(client, f"{SITE}/attendance", over, 422)  # above the work order's limit
    future = {**entry, "work_date": (today_in("Asia/Kolkata") + timedelta(days=2)).isoformat()}
    await post(client, f"{SITE}/attendance", future, 422)

    patched = await client.patch(
        f"{SITE}/attendance/{record['id']}", json={"overtime_hours": "1", "reason": "Left early"}
    )
    assert patched.status_code == 200, patched.text
    assert Decimal(patched.json()["total_wage"]) == Decimal("920.00")

    generate = {
        "work_order_id": world.work_order["id"],
        "work_date": WORK_DAY.isoformat(),
        "shift_id": world.shift["id"],
    }
    roll = await post(client, f"{SITE}/muster-rolls/generate", generate)
    assert roll["status"] == "draft"
    assert roll["worker_count"] == 1
    assert roll["present_count"] == 1
    assert Decimal(roll["total_wage"]) == Decimal("920.00")
    assert roll["lines"][0]["worker_name"] == "Ravi Kumar"
    await post(client, f"{SITE}/muster-rolls/generate", generate, 409)

    muster = f"{SITE}/muster-rolls/{roll['id']}"
    await post(client, f"{muster}/lock", {}, 409)  # cannot skip submit and verify
    assert (await post(client, f"{muster}/submit", {}, 200))["status"] == "submitted"
    # Once submitted, the day can no longer be edited directly.
    blocked = await client.patch(
        f"{SITE}/attendance/{record['id']}", json={"remarks": "x", "reason": "late edit"}
    )
    assert blocked.status_code == 409

    returned = await post(client, f"{muster}/return", {"reason": "Check overtime"}, 200)
    assert returned["status"] == "returned"
    again = await post(client, f"{SITE}/muster-rolls/generate", generate)
    assert again["id"] == roll["id"]
    assert again["version"] == 2

    await post(client, f"{muster}/submit", {}, 200)
    assert (await post(client, f"{muster}/verify", {}, 200))["status"] == "hr_verified"
    locked = await post(client, f"{muster}/lock", {}, 200)
    assert locked["status"] == "locked"
    assert locked["locked_at"]

    day = (
        await client.get(f"{SITE}/attendance", params={"work_date": WORK_DAY.isoformat()})
    ).json()
    assert day["items"][0]["state"] == "locked"
    assert day["items"][0]["overtime_state"] == "verified"
    locked_edit = await client.patch(
        f"{SITE}/attendance/{record['id']}", json={"remarks": "x", "reason": "too late"}
    )
    assert locked_edit.status_code == 409

    cost = await session.scalar(
        select(LabourCostEntry).where(LabourCostEntry.muster_roll_id == uuid.UUID(roll["id"]))
    )
    assert cost is not None
    assert str(cost.total) == "920.00"


async def test_bulk_attendance_reports_each_row(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    sites = await client.post(
        f"{BASE}/work-sites",
        json={
            "project_id": world.project["id"],
            "name": "Gate 2",
            "latitude": 12.9,
            "longitude": 77.5,
        },
    )
    await post(
        client,
        f"{WF}/allocations",
        {
            "worker_id": world.worker["id"],
            "work_order_id": world.work_order["id"],
            "work_site_id": sites.json()["id"],
            "start_date": (WORK_DAY - timedelta(days=10)).isoformat(),
        },
    )
    good = {
        "worker_id": world.worker["id"],
        "work_date": WORK_DAY.isoformat(),
        "shift_id": world.shift["id"],
        "status": "half_day",
    }
    result = await post(client, f"{SITE}/attendance/bulk", {"items": [good, good]}, 200)
    assert (result["created"], result["failed"]) == (1, 1)
    assert Decimal(result["items"][0]["attendance"]["payable_days"]) == Decimal("0.5")
    assert result["items"][1]["ok"] is False


async def test_site_manager_is_limited_to_assigned_projects(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await build_world(client, allocate=False)
    admin_headers = dict(client.headers)
    manager_headers = await sign_in(client, "manager@acme.test")

    # No assignment yet: the manager sees no work orders and cannot record attendance.
    client.headers.update(manager_headers)
    listed = (await client.get(f"{WF}/work-orders")).json()
    assert listed["total"] == 0
    denied = await client.get(f"{WF}/work-orders/{world.work_order['id']}")
    assert denied.status_code == 403
    # The manager has no rate permission and no HR-wide permission.
    assert (await client.get(f"{WF}/work-orders/{world.work_order['id']}/rates")).status_code == 403
    assert (await client.post(f"{WF}/trades", json={"code": "X", "name": "X"})).status_code == 403

    # HR assigns the manager to the project.
    client.headers.clear()
    client.headers.update(admin_headers)
    session.add(
        SiteAssignment(
            organization_id=client.acme_id,  # type: ignore[attr-defined]
            account_id=client.manager_account_id,  # type: ignore[attr-defined]
            project_id=uuid.UUID(world.project["id"]),
            role="site_manager",
            valid_from=WORK_DAY - timedelta(days=60),
        )
    )
    await session.commit()
    client.headers.clear()
    client.headers.update(manager_headers)
    listed = (await client.get(f"{WF}/work-orders")).json()
    assert listed["total"] == 1
    assert (await client.get(f"{WF}/work-orders/{world.work_order['id']}")).status_code == 200


async def test_permissions_and_tenancy(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    admin_headers = dict(client.headers)
    # HRMS access comes from an HRMS role, never from the organization role (docs A-8): give the
    # viewer a read-only one.
    read_only = await post(
        client,
        "/api/v1/admin/module-roles",
        {
            "module_id": "hrms",
            "name": "Read only",
            "description": "View HRMS",
            "permissions": ["hrms:view"],
        },
    )
    users = (await client.get("/api/v1/admin/users", params={"limit": 100})).json()["items"]
    viewer = next(u["id"] for u in users if u["email"] == "viewer@acme.test")
    given = await client.put(
        f"/api/v1/admin/modules/hrms/members/{viewer}", json={"role_id": read_only["id"]}
    )
    assert given.status_code == 204, given.text

    client.headers.clear()
    client.headers.update(await sign_in(client, "viewer@acme.test"))
    assert (await client.get(f"{WF}/workers")).status_code == 200  # read only, via hrms:view
    assert (await client.post(f"{WF}/trades", json={"code": "Z", "name": "Z"})).status_code == 403
    assert (await client.get(f"{SITE}/attendance")).status_code == 403
    assert (await client.get(f"{SITE}/muster-rolls")).status_code == 403

    client.headers.clear()
    client.headers.update(await sign_in(client, "admin@beta.test"))
    other = await client.get(f"{WF}/work-orders/{world.work_order['id']}")
    assert other.status_code == 404
    assert (await client.get(f"{WF}/workers")).json()["total"] == 0
    client.headers.clear()
    client.headers.update(admin_headers)


async def test_contractor_pan_and_bank_account_are_sealed(client: AsyncClient) -> None:
    created = await post(
        client,
        f"{BASE}/labour/contractors",
        {
            "name": "Sealed Crew",
            "trade": "Plumbing",
            "contractor_code": "C-100",
            "pan": "pqrst6789u",
            "bank_account": "123456789012",
            "bank_ifsc": "HDFC0001234",
            "gstin": "29ABCDE1234F1Z5",
        },
    )
    assert created["pan_last4"] == "789U"
    assert created["bank_account_last4"] == "9012"
    for body in (created, (await client.get(f"{BASE}/labour/contractors")).json()["items"][0]):
        text = str(body).lower()
        assert "pqrst6789u" not in text
        assert "123456789012" not in text

    await post(
        client,
        f"{BASE}/labour/contractors",
        {"name": "Same Code", "trade": "Plumbing", "contractor_code": "C-100"},
        409,
    )
    bad = await client.post(
        f"{BASE}/labour/contractors", json={"name": "Bad PAN", "trade": "x", "pan": "12345"}
    )
    assert bad.status_code == 422
    assert "12345" not in bad.text

    revealed = await post(
        client, f"{BASE}/labour/contractors/{created['id']}/reveal", {"field": "pan"}, 200
    )
    assert revealed["value"] == "PQRST6789U"
    bank = await post(
        client, f"{BASE}/labour/contractors/{created['id']}/reveal", {"field": "bank_account"}, 200
    )
    assert bank["value"] == "123456789012"
    audit = (await client.get("/api/v1/admin/audit-log", params={"limit": 50})).json()
    assert any("revealed" in str(row).lower() for row in audit.get("items", []))
    assert "pqrst6789u" not in str(audit).lower()

    # A site manager has no sensitive_reveal.
    admin_headers = dict(client.headers)
    client.headers.clear()
    client.headers.update(await sign_in(client, "manager@acme.test"))
    denied = await client.post(
        f"{BASE}/labour/contractors/{created['id']}/reveal", json={"field": "pan"}
    )
    assert denied.status_code == 403
    client.headers.clear()
    client.headers.update(admin_headers)

    cleared = await client.patch(f"{BASE}/labour/contractors/{created['id']}", json={"pan": None})
    assert cleared.status_code == 200
    assert cleared.json()["pan_last4"] is None


async def test_worker_id_is_sealed_and_documents_drive_compliance(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    created = await post(
        client,
        f"{WF}/workers",
        {
            "contractor_id": world.contractor["id"],
            "full_name": "Imran",
            "trade_id": world.trade["id"],
            "id_type": "aadhaar",
            "id_number": "1234 5678 9012",
        },
    )
    assert created["id_last4"] == "9012"
    assert "id_number" not in created
    assert "123456789012" not in str(created)
    assert created["compliance_status"] == "missing"
    # The same ID cannot register twice, and the type and number go together.
    dup = {
        "contractor_id": world.contractor["id"],
        "full_name": "Imran Again",
        "trade_id": world.trade["id"],
        "id_type": "aadhaar",
        "id_number": "123456789012",
    }
    await post(client, f"{WF}/workers", dup, 409)
    await post(client, f"{WF}/workers", {**dup, "id_number": None}, 422)

    wid = created["id"]
    today = today_in("Asia/Kolkata")
    doc = await post(
        client,
        f"{WF}/workers/{wid}/documents",
        {
            "document_type": "Safety induction",
            "expiry_date": (today + timedelta(days=90)).isoformat(),
        },
    )
    assert (await client.get(f"{WF}/workers/{wid}")).json()["compliance_status"] == "pending"
    decision = f"{WF}/workers/{wid}/documents/{doc['id']}/decision"
    await post(client, decision, {"approve": True}, 200)
    await post(client, decision, {"approve": True}, 409)
    assert (await client.get(f"{WF}/workers/{wid}")).json()["compliance_status"] == "compliant"
    old = await post(
        client,
        f"{WF}/workers/{wid}/documents",
        {"document_type": "Identity proof", "expiry_date": (today - timedelta(days=1)).isoformat()},
    )
    assert old["verification_status"] == "pending"
    assert (await client.get(f"{WF}/workers/{wid}")).json()["compliance_status"] == "expired"
    listed = (await client.get(f"{WF}/workers/{wid}/documents")).json()
    assert [d["expired"] for d in listed] == [False, True]
    await post(
        client,
        f"{WF}/workers/{wid}/documents",
        {"document_type": "Insurance", "issue_date": "2026-05-02", "expiry_date": "2026-05-01"},
        422,
    )


async def test_worker_status_changes_end_allocations(client: AsyncClient) -> None:
    world = await build_world(client)
    wid = world.worker["id"]
    await post(client, f"{WF}/workers/{wid}/block", {}, 422)
    blocked = await post(client, f"{WF}/workers/{wid}/block", {"reason": "Fake ID"}, 200)
    assert blocked["status"] == "blocked"
    allocations = (await client.get(f"{WF}/allocations", params={"worker_id": wid})).json()
    assert [a["status"] for a in allocations["items"]] == ["ended"]
    await post(client, f"{WF}/workers/{wid}/reactivate", {"reason": "Cleared"}, 409)
    # A blocked worker can still be demobilised? No: only active or inactive workers can.
    await post(client, f"{WF}/workers/{wid}/demobilise", {"reason": "Left"}, 409)

    other = await post(
        client,
        f"{WF}/workers",
        {
            "contractor_id": world.contractor["id"],
            "full_name": "Meena",
            "trade_id": world.trade["id"],
        },
    )
    await post(client, f"{WF}/workers/{other['id']}/verify", {}, 200)
    inactive = await post(
        client, f"{WF}/workers/{other['id']}/deactivate", {"reason": "On leave"}, 200
    )
    assert inactive["status"] == "inactive"
    active = await post(client, f"{WF}/workers/{other['id']}/reactivate", {"reason": "Back"}, 200)
    assert active["status"] == "active"
    gone = await post(client, f"{WF}/workers/{other['id']}/demobilise", {"reason": "Left"}, 200)
    assert gone["status"] == "demobilised"


async def test_worker_trade_work_order_and_rate_updates(client: AsyncClient) -> None:
    world = await build_world(client)
    wid = world.worker["id"]
    changed = await client.patch(
        f"{WF}/workers/{wid}", json={"full_name": "Ravi K", "skill_level": "skilled"}
    )
    assert changed.status_code == 200
    assert changed.json()["full_name"] == "Ravi K"
    assert (await client.patch(f"{WF}/workers/{wid}", json={})).status_code == 422
    assert (await client.patch(f"{WF}/workers/{wid}", json={"full_name": None})).status_code == 422

    archived = await client.patch(f"{WF}/trades/{world.trade['id']}", json={"status": "archived"})
    assert archived.status_code == 200
    assert archived.json()["status"] == "archived"
    assert (
        await client.patch(f"{WF}/trades/{uuid.uuid4()}", json={"name": "x"})
    ).status_code == 404

    wo = world.work_order["id"]
    detail = (await client.get(f"{WF}/work-orders/{wo}")).json()
    assert detail["allocated"] == 1
    assert detail["balance"] == 4
    assert (
        await client.patch(f"{WF}/work-orders/{wo}", json={"authorised_manpower": 0})
    ).status_code == 200
    low = await client.patch(f"{WF}/work-orders/{wo}", json={"authorised_manpower": 1})
    assert low.status_code == 200
    assert low.json()["balance"] == 0
    early = await client.patch(
        f"{WF}/work-orders/{wo}", json={"end_date": (WORK_DAY - timedelta(days=90)).isoformat()}
    )
    assert early.status_code == 422
    # Active allocations block closing.
    await post(client, f"{WF}/work-orders/{wo}/close", {}, 409)

    rates = (await client.get(f"{WF}/work-orders/{wo}/rates")).json()["items"]
    rate = await client.patch(
        f"{WF}/work-orders/{wo}/rates/{rates[0]['id']}", json={"daily_rate": "850.00"}
    )
    assert rate.status_code == 200
    assert Decimal(rate.json()["daily_rate"]) == Decimal("850")
    bad = await client.patch(
        f"{WF}/work-orders/{wo}/rates/{rates[0]['id']}",
        json={"effective_to": (WORK_DAY - timedelta(days=90)).isoformat()},
    )
    assert bad.status_code == 422
    assert (
        await client.patch(f"{WF}/work-orders/{wo}/rates/{uuid.uuid4()}", json={"daily_rate": "1"})
    ).status_code == 404


async def test_allocation_override_lookup_and_inbox(client: AsyncClient) -> None:
    world = await build_world(client)
    wo = world.work_order["id"]
    await client.patch(f"{WF}/work-orders/{wo}", json={"authorised_manpower": 1})
    second = await post(
        client,
        f"{WF}/workers",
        {
            "contractor_id": world.contractor["id"],
            "full_name": "Extra",
            "trade_id": world.trade["id"],
        },
    )
    await post(client, f"{WF}/workers/{second['id']}/verify", {}, 200)
    body = {
        "worker_id": second["id"],
        "work_order_id": wo,
        "start_date": WORK_DAY.isoformat(),
    }
    await post(client, f"{WF}/allocations", body, 422)
    await post(client, f"{WF}/allocations", {**body, "override_reason": "ok"}, 422)
    over = await post(
        client, f"{WF}/allocations", {**body, "override_reason": "Pour day, approved"}, 201
    )
    assert over["status"] == "active"

    found = await client.get(
        f"{WF}/workers/{second['id']}/allocation", params={"on": WORK_DAY.isoformat()}
    )
    assert found.status_code == 200
    assert found.json()["id"] == over["id"]
    missing = await client.get(
        f"{WF}/workers/{second['id']}/allocation",
        params={"on": (WORK_DAY - timedelta(days=5)).isoformat()},
    )
    assert missing.status_code == 404

    pending = await post(
        client,
        f"{WF}/workers",
        {
            "contractor_id": world.contractor["id"],
            "full_name": "Waiting",
            "trade_id": world.trade["id"],
        },
    )
    await post(
        client,
        f"{WF}/workers/{pending['id']}/documents",
        {
            "document_type": "Identity proof",
            "expiry_date": (today_in("Asia/Kolkata") + timedelta(days=5)).isoformat(),
        },
    )
    counts = (await client.get(f"{WF}/inbox-counts")).json()
    assert counts["workers_to_verify"] == 1
    assert counts["documents_expiring"] == 1
    assert set(counts) == {
        "workers_to_verify",
        "muster_rolls_to_verify",
        "overtime_to_verify",
        "documents_expiring",
        "invoices_to_verify",
    }


async def test_contractor_invitation_links_the_account_to_its_contractor(
    client: AsyncClient,
) -> None:
    world = await build_world(client, allocate=False)
    roles = (await client.get("/api/v1/admin/module-roles", params={"module_id": "hrms"})).json()
    contractor_role = next(r["id"] for r in roles if r["name"] == "Contractor")
    manager_role = next(r["id"] for r in roles if r["name"] == "Site Manager")
    invite = {
        "email": "foreman@apex.test",
        "name": "Apex Foreman",
        "target_type": "module",
        "target_module_id": "hrms",
        "module_role_id": contractor_role,
    }
    url = "/api/v1/admin/invitations"
    # The Contractor role needs a contractor; no other role may carry one.
    assert (await client.post(url, json=invite)).status_code == 422
    other = {**invite, "module_role_id": manager_role, "contractor_id": world.contractor["id"]}
    assert (await client.post(url, json=other)).status_code == 422
    unknown = {**invite, "contractor_id": str(uuid.uuid4())}
    assert (await client.post(url, json=unknown)).status_code == 404
    outbox = Outbox()
    client._transport.app.state.email_sender = outbox  # type: ignore[attr-defined]
    ok = await client.post(url, json={**invite, "contractor_id": world.contractor["id"]})
    assert ok.status_code == 201, ok.text

    # Accepting the invitation makes the new person act for that contractor, and only that one.
    admin_headers = dict(client.headers)
    accepted = await client.post(
        "/api/v1/auth/accept-invite",
        json={"token": outbox.token(), "password": "Str0ng-Passw0rd-123"},
    )
    assert accepted.status_code == 200, accepted.text
    client.headers["Authorization"] = f"Bearer {accepted.json()['access_token']}"
    workers = (await client.get(f"{WF}/workers")).json()
    assert [w["full_name"] for w in workers["items"]] == ["Ravi Kumar"]
    client.headers.update(admin_headers)
    # A contractor's staff work for the contractor: they are not the organization's employees.
    staff = (await client.get(f"{BASE}/employees", params={"q": "foreman@apex.test"})).json()
    assert staff["items"] == []


async def test_joining_hrms_as_hr_makes_the_person_an_employee(client: AsyncClient) -> None:
    await build_world(client, allocate=False)
    roles = (await client.get("/api/v1/admin/module-roles", params={"module_id": "hrms"})).json()
    hr_role = next(r["id"] for r in roles if r["name"] == "HR Manager")
    outbox = Outbox()
    client._transport.app.state.email_sender = outbox  # type: ignore[attr-defined]
    invited = await client.post(
        "/api/v1/admin/invitations",
        json={
            "email": "Neha.HR@acme.test",
            "name": "Neha",
            "target_type": "module",
            "target_module_id": "hrms",
            "module_role_id": hr_role,
        },
    )
    assert invited.status_code == 201, invited.text
    admin_headers = dict(client.headers)
    accepted = await client.post(
        "/api/v1/auth/accept-invite",
        json={"token": outbox.token(), "password": "Str0ng-Passw0rd-123"},
    )
    assert accepted.status_code == 200, accepted.text
    client.headers.update(admin_headers)

    # No employee record existed for them, so joining created one, linked to their login.
    found = (await client.get(f"{BASE}/employees", params={"q": "neha.hr@acme.test"})).json()
    assert [(e["full_name"], e["status"], e["has_login"]) for e in found["items"]] == [
        ("Neha", "active", True)
    ]
    assert found["items"][0]["employee_code"].startswith("EMP-")


async def test_giving_someone_an_hrms_role_makes_them_an_employee(client: AsyncClient) -> None:
    await build_world(client, allocate=False)
    roles = (await client.get("/api/v1/admin/module-roles", params={"module_id": "hrms"})).json()
    by_name = {r["name"]: r["id"] for r in roles}
    users = (await client.get("/api/v1/admin/users", params={"limit": 100})).json()["items"]
    viewer = next(u["id"] for u in users if u["email"] == "viewer@acme.test")
    url = f"/api/v1/admin/modules/hrms/members/{viewer}"

    given = await client.put(url, json={"role_id": by_name["HR Manager"]})
    assert given.status_code == 204, given.text
    # A second change of role neither fails nor adds a second record.
    again = await client.put(url, json={"role_id": by_name["Site Manager"]})
    assert again.status_code == 204, again.text

    found = (await client.get(f"{BASE}/employees", params={"q": "viewer@acme.test"})).json()
    assert [(e["status"], e["has_login"]) for e in found["items"]] == [("active", True)]


async def test_site_manager_reads_scoped_sites_and_safe_contractor_options(
    client: AsyncClient,
) -> None:
    world = await build_world(client, allocate=False)
    assigned_site_id = await make_site(client, world, name="Main Gate")
    other_project = await post(client, "/api/v1/projects", {"name": "Unassigned Pine"})
    await post(
        client,
        f"{BASE}/work-sites",
        {
            "project_id": other_project["id"],
            "name": "Hidden Yard",
            "latitude": 12.9,
            "longitude": 77.5,
        },
    )
    await post(
        client,
        f"{SITE}/assignments",
        {
            "account_id": str(client.manager_account_id),  # type: ignore[attr-defined]
            "project_id": world.project["id"],
        },
    )

    client.headers.clear()
    client.headers.update(await sign_in(client, "manager@acme.test"))

    sites_res = await client.get(f"{BASE}/work-sites")
    assert sites_res.status_code == 200, sites_res.text
    sites_data = sites_res.json()
    assert [s["id"] for s in sites_data] == [assigned_site_id]
    assert sites_data[0]["qr_token"] is None

    # Contractor picklist stays accessible to Site Manager without exposing PAN/bank fields
    opts_res = await client.get(f"{WF}/contractors")
    assert opts_res.status_code == 200, opts_res.text
    opts_item = opts_res.json()["items"][0]
    assert opts_item["name"] == "Apex Masonry"
    assert set(opts_item.keys()) == {"id", "name", "trade", "status"}

    # Full HR contractor endpoint stays locked to hrms:view
    assert (await client.get(f"{BASE}/labour/contractors")).status_code == 403


# ---- worker identity rules: mobile, Aadhaar, document types, search ----------------------------


@pytest.mark.parametrize(
    ("raw", "stored"),
    [
        ("9876543210", "+919876543210"),
        ("+91 98765 43210", "+919876543210"),
        ("+971-50-1234-5678", "+9715012345678"),
        ("+1 (415) 555-0100", "+14155550100"),
    ],
)
def test_a_mobile_keeps_its_country_code(raw: str, stored: str) -> None:
    assert worker_mobile(raw) == stored


@pytest.mark.parametrize(
    "raw",
    ["987654321", "98765432101", "+91 987654321", "9" * 40, "+0 9876543210", "+1234 9876543210"],
)
def test_a_mobile_must_be_ten_digits(raw: str) -> None:
    with pytest.raises(ValueError, match="10 digit"):
        worker_mobile(raw)


def test_an_aadhaar_number_is_twelve_digits() -> None:
    assert checked_id_number("aadhaar", "1234 5678 9012") == "123456789012"
    assert checked_id_number("passport", "N1234567") == "N1234567"
    assert checked_id_number(None, None) is None
    for bad in ("12345678901", "1234567890123", "1234-5678-9012", "12345678901A"):
        with pytest.raises(ValueError, match="12 digits"):
            checked_id_number("aadhaar", bad)
    base = {"contractor_id": str(uuid.uuid4()), "full_name": "A", "trade_id": str(uuid.uuid4())}
    with pytest.raises(ValidationError):
        WorkerCreate(**base, id_type="aadhaar", id_number="1" * 22)


async def test_the_api_stores_the_full_number_and_refuses_bad_ones(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    # The world's worker was registered with a bare 10 digit number.
    assert world.worker["mobile"] == "+919876543210"
    base = {
        "contractor_id": world.contractor["id"],
        "full_name": "Arjun",
        "trade_id": world.trade["id"],
    }
    await post(client, f"{WF}/workers", {**base, "mobile": "9" * 40}, 422)
    await post(client, f"{WF}/workers", {**base, "mobile": "98765"}, 422)
    # The same phone written with its country code is the same worker.
    await post(client, f"{WF}/workers", {**base, "mobile": "+91 98765 43210"}, 409)
    await post(
        client,
        f"{WF}/workers",
        {**base, "mobile": "9123456780", "id_type": "aadhaar", "id_number": "1" * 22},
        422,
    )
    arjun = await post(
        client,
        f"{WF}/workers",
        {
            **base,
            "mobile": "+971 5012345678",
            "id_type": "aadhaar",
            "id_number": "1234 5678 9012",
        },
    )
    assert arjun["mobile"] == "+9715012345678"
    changed = await client.patch(f"{WF}/workers/{arjun['id']}", json={"mobile": "12345"})
    assert changed.status_code == 422


async def test_a_document_must_be_one_of_the_known_types(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    url = f"{WF}/workers/{world.worker['id']}/documents"
    await post(client, url, {"document_type": "wewewe"}, 422)
    added = await post(client, url, {"document_type": "Medical fitness", "document_number": "MF-1"})
    assert added["document_type"] == "Medical fitness"


async def test_hr_deletes_only_a_rejected_document(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    docs = f"{WF}/workers/{world.worker['id']}/documents"
    wrong = await post(client, docs, {"document_type": "Identity proof", "document_number": "X"})
    kept = await post(client, docs, {"document_type": "Address proof"})
    # Still pending: HR has not decided it.
    assert (await client.delete(f"{docs}/{wrong['id']}")).status_code == 409
    await post(client, f"{docs}/{wrong['id']}/decision", {"approve": False}, 200)
    await post(client, f"{docs}/{kept['id']}/decision", {"approve": True}, 200)
    # A verified document is the worker's record.
    assert (await client.delete(f"{docs}/{kept['id']}")).status_code == 409
    assert (await client.delete(f"{docs}/{wrong['id']}")).status_code == 204
    assert (await client.delete(f"{docs}/{wrong['id']}")).status_code == 404
    listed = (await client.get(docs)).json()
    assert [d["document_type"] for d in listed] == ["Address proof"]
    # With the rejected one gone, the worker's documents are compliant again.
    worker = (await client.get(f"{WF}/workers/{world.worker['id']}")).json()
    assert worker["compliance_status"] == "compliant"
    # A site manager cannot delete documents.
    rejected = await post(client, docs, {"document_type": "Insurance"})
    await post(client, f"{docs}/{rejected['id']}/decision", {"approve": False}, 200)
    client.headers.clear()
    client.headers.update(await sign_in(client, "manager@acme.test"))
    assert (await client.delete(f"{docs}/{rejected['id']}")).status_code == 403


async def test_workers_are_found_by_name_code_or_mobile(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    code = world.worker["worker_code"]

    async def found(q: str) -> list[str]:
        response = await client.get(f"{WF}/workers", params={"q": q})
        assert response.status_code == 200, response.text
        return [w["worker_code"] for w in response.json()["items"]]

    assert await found("ravi") == [code]
    assert await found(code.lower()) == [code]
    assert await found("98765 43210") == [code]
    assert await found("+91-98765") == [code]
    assert await found("nobody") == []
    # A worker code is matched as a code, not as the digits of someone's mobile.
    other = await post(
        client,
        f"{WF}/workers",
        {
            "contractor_id": world.contractor["id"],
            "full_name": "Venkat",
            "trade_id": world.trade["id"],
            "mobile": f"9100{code[-6:]}",
        },
    )
    assert await found(code) == [code]
    assert await found(other["mobile"][-8:]) == [other["worker_code"]]
    # Too few digits to mean a phone number.
    assert await found("987") == []
