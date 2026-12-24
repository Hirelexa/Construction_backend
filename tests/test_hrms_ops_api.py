"""HRMS contract labour and safety compliance API tests (superuser and restricted RLS)."""

import re
import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import today_in
from app.db.tenancy import clear_bindings
from app.modules.auth.models import ModuleMembership, ModuleRole, ModuleRolePermission, User
from app.modules.auth.service import IdentityService
from tests.conftest import AppRole
from tests.support import GOOD_PASSWORD, SYSTEM

BASE = "/api/v1/hrms"
HRMS_PM_PERMISSIONS = (
    "hrms:view",
    "hrms:manage",
    "hrms:recruit",
    "hrms:attendance",
    "hrms:biometrics",
    "hrms:labour",
    "hrms:safety",
    "hrms:shifts",
    "hrms:leave",
    "hrms:payroll",
)
PROJECTS = "/api/v1/projects"
LOGIN = "/api/v1/auth/login"


async def sign_in(client: AsyncClient, email: str) -> dict[str, str]:
    client.cookies.clear()
    response = await client.post(LOGIN, json={"email": email, "password": GOOD_PASSWORD})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture(params=["superuser", "restricted"])
async def client(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    identity: IdentityService,
) -> AsyncClient:
    acme = await identity.create_organization("Acme Builders", SYSTEM)
    beta = await identity.create_organization("Beta Builders", SYSTEM)
    for org, role, email in (
        (acme, "Administrator", "admin@acme.test"),
        (acme, "Project manager", "pm@acme.test"),
        (acme, "Viewer", "viewer@acme.test"),
        (acme, "Sales executive", "sales@acme.test"),
        (beta, "Administrator", "admin@beta.test"),
    ):
        await identity.create_user(
            org.id,
            role_name=role,
            email=email,
            name="HRMS Test User",
            password=GOOD_PASSWORD,
            context=SYSTEM,
        )
    # HRMS access is its own grant; a CRM role does not carry it, so give each persona one.
    for email, role_name, permissions in (
        ("pm@acme.test", "HRMS full access", HRMS_PM_PERMISSIONS),
        ("viewer@acme.test", "HRMS read only", ("hrms:view",)),
    ):
        person = await session.scalar(select(User).where(User.email == email))
        assert person is not None
        module_role = ModuleRole(
            organization_id=acme.id, module_id="hrms", name=role_name, description="test"
        )
        session.add(module_role)
        await session.flush()
        session.add_all(
            ModuleRolePermission(role_id=module_role.id, permission=p) for p in permissions
        )
        session.add(
            ModuleMembership(
                account_id=person.account_id,
                organization_id=acme.id,
                module_id="hrms",
                role_id=module_role.id,
                status="active",
            )
        )
    await session.commit()
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    client.headers.update(await sign_in(client, "admin@acme.test"))
    return client


async def create_project(client: AsyncClient, name: str = "Cedar") -> dict[str, Any]:
    res = await client.post(PROJECTS, json={"name": name, "status": "active"})
    assert res.status_code == 201, res.text
    body: dict[str, Any] = res.json()
    return body


async def test_contractor_deployment_and_muster_roll_lifecycle(client: AsyncClient) -> None:
    project = await create_project(client)

    # Create contractor
    c_res = await client.post(
        f"{BASE}/labour/contractors",
        json={
            "name": "Apex Masonry Works",
            "trade": "Masonry",
            "contact_person": "Ramesh",
            "phone": "9876543210",
            "registration_no": "LIC-4421",
        },
    )
    assert c_res.status_code == 201, c_res.text
    contractor = c_res.json()
    assert contractor["status"] == "active"

    # Duplicate contractor name -> 409
    dup = await client.post(
        f"{BASE}/labour/contractors", json={"name": "Apex Masonry Works", "trade": "Masonry"}
    )
    assert dup.status_code == 409

    # Deploy contractor to project
    d_res = await client.post(
        f"{BASE}/labour/deployments",
        json={
            "project_id": project["id"],
            "contractor_id": contractor["id"],
            "trade": "Masonry",
            "daily_wage_rate": "850.00",
            "overtime_hourly_rate": "120.00",
            "start_date": "2026-12-01",
        },
    )
    assert d_res.status_code == 201, d_res.text
    deployment = d_res.json()
    assert deployment["status"] == "active"

    # Record daily muster roll (server calculates total_wage: 10 * 850 + 5 * 120 = 9100.00)
    today = today_in("Asia/Kolkata").isoformat()
    m_res = await client.post(
        f"{BASE}/labour/muster-rolls",
        json={
            "deployment_id": deployment["id"],
            "work_date": today,
            "headcount": 10,
            "overtime_hours": "5.00",
            "notes": "Tower A blockwork",
        },
    )
    assert m_res.status_code == 201, m_res.text
    muster = m_res.json()
    assert muster["total_wage"] == "9100.00"

    # Duplicate date for same deployment -> 409
    dup_m = await client.post(
        f"{BASE}/labour/muster-rolls",
        json={"deployment_id": deployment["id"], "work_date": today, "headcount": 4},
    )
    assert dup_m.status_code == 409

    # Complete deployment -> new muster roll refused with 422
    upd = await client.patch(
        f"{BASE}/labour/deployments/{deployment['id']}",
        json={"status": "completed", "end_date": "2026-12-31"},
    )
    assert upd.status_code == 200
    assert upd.json()["status"] == "completed"

    blocked_m = await client.post(
        f"{BASE}/labour/muster-rolls",
        json={"deployment_id": deployment["id"], "work_date": "2026-12-04", "headcount": 3},
    )
    assert blocked_m.status_code == 422


async def test_inactive_contractor_cannot_be_deployed(client: AsyncClient) -> None:
    project = await create_project(client)
    c_res = await client.post(
        f"{BASE}/labour/contractors",
        json={"name": "Inactive Crew", "trade": "General", "status": "inactive"},
    )
    assert c_res.status_code == 201
    res = await client.post(
        f"{BASE}/labour/deployments",
        json={
            "project_id": project["id"],
            "contractor_id": c_res.json()["id"],
            "trade": "General",
            "daily_wage_rate": "600.00",
            "start_date": "2026-12-01",
        },
    )
    assert res.status_code == 422


async def test_safety_permits_talks_incidents_and_summary(client: AsyncClient) -> None:
    project = await create_project(client)

    # Permit lifecycle
    p_res = await client.post(
        f"{BASE}/safety/permits",
        json={
            "project_id": project["id"],
            "title": "Tower A Welding Hot Work",
            "permit_type": "hot_work",
            "location": "Tower A Floor 4",
            "valid_from": "2026-12-03T08:00:00Z",
            "valid_to": "2026-12-03T18:00:00Z",
            "status": "active",
            "issuer_name": "Safety Officer",
        },
    )
    assert p_res.status_code == 201, p_res.text
    permit_id = p_res.json()["id"]

    # Toolbox talk
    t_res = await client.post(
        f"{BASE}/safety/toolbox-talks",
        json={
            "project_id": project["id"],
            "talk_date": "2026-12-03",
            "topic": "Harness inspection before scaffolding work",
            "conductor_name": "Anita",
            "attendee_count": 24,
        },
    )
    assert t_res.status_code == 201, t_res.text

    # Safety incident -> resolving sets resolved_at
    i_res = await client.post(
        f"{BASE}/safety/incidents",
        json={
            "project_id": project["id"],
            "record_type": "near_miss",
            "title": "Loose guardrail on Floor 3",
            "severity": "high",
            "location": "Tower A Floor 3",
            "reported_date": "2026-12-03",
        },
    )
    assert i_res.status_code == 201, i_res.text
    inc = i_res.json()
    assert inc["status"] == "open"
    assert inc["resolved_at"] is None

    # Summary checks
    sum_res = await client.get(f"{BASE}/summary", params={"project_id": project["id"]})
    assert sum_res.status_code == 200
    assert sum_res.json() == {
        "contractors": 0,
        "active_deployments": 0,
        "muster_headcount_today": 0,
        "active_permits": 1,
        "toolbox_talks": 1,
        "open_incidents": 1,
        "scheduled_rosters": 0,
        "pending_leave_requests": 0,
        "pending_timesheets": 0,
        "pay_runs": 0,
        "open_appraisals": 0,
    }

    # Resolve incident & close permit -> cannot re-activate closed permit
    res_upd = await client.patch(
        f"{BASE}/safety/incidents/{inc['id']}",
        json={"status": "resolved", "corrective_action": "Guardrail bolted and inspected"},
    )
    assert res_upd.status_code == 200
    assert res_upd.json()["resolved_at"] is not None

    close_p = await client.patch(
        f"{BASE}/safety/permits/{permit_id}", json={"status": "closed", "remarks": "Work finished"}
    )
    assert close_p.status_code == 200
    reopen_p = await client.patch(f"{BASE}/safety/permits/{permit_id}", json={"status": "active"})
    assert reopen_p.status_code == 422


async def test_permissions_and_tenant_isolation(client: AsyncClient) -> None:
    project = await create_project(client)
    c_res = await client.post(
        f"{BASE}/labour/contractors", json={"name": "Acme Crew", "trade": "Electrical"}
    )
    assert c_res.status_code == 201

    # Viewer can read, cannot write
    client.headers.update(await sign_in(client, "viewer@acme.test"))
    assert (await client.get(f"{BASE}/labour/contractors")).status_code == 200
    assert (
        await client.post(
            f"{BASE}/labour/contractors", json={"name": "Blocked", "trade": "Electrical"}
        )
    ).status_code == 403
    assert (
        await client.post(
            f"{BASE}/safety/toolbox-talks",
            json={
                "project_id": project["id"],
                "talk_date": "2026-12-03",
                "topic": "Blocked",
                "conductor_name": "Viewer",
                "attendee_count": 5,
            },
        )
    ).status_code == 403

    # Sales executive lacks hrms:* entirely -> 403 on read
    client.headers.update(await sign_in(client, "sales@acme.test"))
    assert (await client.get(f"{BASE}/labour/contractors")).status_code == 403

    # Project manager has full HRMS access
    client.headers.update(await sign_in(client, "pm@acme.test"))
    assert (
        await client.post(
            f"{BASE}/safety/toolbox-talks",
            json={
                "project_id": project["id"],
                "talk_date": "2026-12-03",
                "topic": "PM safety check",
                "conductor_name": "PM",
                "attendee_count": 12,
            },
        )
    ).status_code == 201

    # Beta tenant sees zero Acme records and gets 404 on Acme project/contractor
    client.headers.update(await sign_in(client, "admin@beta.test"))
    assert (await client.get(f"{BASE}/labour/contractors")).json()["total"] == 0
    assert (await client.get(f"{BASE}/safety/toolbox-talks")).json()["total"] == 0
    cross_dep = await client.post(
        f"{BASE}/labour/deployments",
        json={
            "project_id": project["id"],
            "contractor_id": c_res.json()["id"],
            "trade": "Electrical",
            "daily_wage_rate": "500.00",
            "start_date": "2026-12-01",
        },
    )
    assert cross_dep.status_code == 404


async def test_shifts_rosters_and_timesheets(client: AsyncClient) -> None:
    project = await create_project(client)

    shift_res = await client.post(
        f"{BASE}/shifts",
        json={
            "name": "Day Shift A",
            "start_time": "08:00",
            "end_time": "17:00",
            "break_minutes": 60,
            "overtime_threshold_hours": "8.00",
        },
    )
    assert shift_res.status_code == 201, shift_res.text
    shift_id = shift_res.json()["id"]

    roster_res = await client.post(
        f"{BASE}/rosters",
        json={
            "project_id": project["id"],
            "shift_id": shift_id,
            "employee_code": "EMP-101",
            "employee_name": "Arjun Mehta",
            "start_date": "2026-12-01",
            "end_date": "2026-12-10",
            "notes": "Tower A footing crew",
        },
    )
    assert roster_res.status_code == 201, roster_res.text
    roster_id = roster_res.json()["id"]

    overlap = await client.post(
        f"{BASE}/rosters",
        json={
            "project_id": project["id"],
            "shift_id": shift_id,
            "employee_code": "EMP-101",
            "employee_name": "Arjun Mehta",
            "start_date": "2026-12-05",
            "end_date": "2026-12-15",
        },
    )
    assert overlap.status_code == 409

    active_roster = await client.patch(f"{BASE}/rosters/{roster_id}", json={"status": "active"})
    assert active_roster.status_code == 200
    assert active_roster.json()["status"] == "active"

    edited_shift = await client.patch(
        f"{BASE}/shifts/{shift_id}",
        json={
            "name": "Day Shift B",
            "start_time": "08:30",
            "end_time": "17:30",
            "break_minutes": 45,
            "overtime_threshold_hours": "8.50",
            "is_night_shift": False,
        },
    )
    assert edited_shift.status_code == 200, edited_shift.text
    assert edited_shift.json()["name"] == "Day Shift B"
    assert edited_shift.json()["break_minutes"] == 45

    edited_roster = await client.patch(
        f"{BASE}/rosters/{roster_id}",
        json={
            "role_title": "Lead Mason",
            "allocation_pct": 80,
            "end_date": "2026-12-12",
        },
    )
    assert edited_roster.status_code == 200, edited_roster.text
    assert edited_roster.json()["role_title"] == "Lead Mason"
    assert edited_roster.json()["allocation_pct"] == 80

    ts_res = await client.post(
        f"{BASE}/timesheets",
        json={
            "project_id": project["id"],
            "employee_code": "EMP-101",
            "employee_name": "Arjun Mehta",
            "work_date": "2026-12-03",
            "task_category": "Rebar tying",
            "regular_hours": "8.00",
            "overtime_hours": "2.50",
            "submit": True,
        },
    )
    assert ts_res.status_code == 201, ts_res.text
    ts_id = ts_res.json()["id"]
    assert ts_res.json()["status"] == "submitted"

    dup_ts = await client.post(
        f"{BASE}/timesheets",
        json={
            "project_id": project["id"],
            "employee_code": "EMP-101",
            "employee_name": "Arjun Mehta",
            "work_date": "2026-12-03",
            "task_category": "Rebar tying",
            "regular_hours": "8.00",
        },
    )
    assert dup_ts.status_code == 409

    sum_mid = await client.get(f"{BASE}/summary", params={"project_id": project["id"]})
    assert sum_mid.json()["scheduled_rosters"] == 1
    assert sum_mid.json()["pending_timesheets"] == 1

    approve_ts = await client.patch(f"{BASE}/timesheets/{ts_id}", json={"status": "approved"})
    assert approve_ts.status_code == 200
    assert approve_ts.json()["approved_at"] is not None


async def test_leave_policy_quota_and_overlap(client: AsyncClient) -> None:
    policy_res = await client.post(
        f"{BASE}/leave/policies",
        json={
            "name": "Casual Leave",
            "code": "CL",
            "annual_quota_days": "3.0",
            "is_paid": True,
        },
    )
    assert policy_res.status_code == 201, policy_res.text
    policy_id = policy_res.json()["id"]

    req1 = await client.post(
        f"{BASE}/leave/requests",
        json={
            "policy_id": policy_id,
            "employee_code": "EMP-202",
            "employee_name": "Priya Nair",
            "start_date": "2026-12-04",
            "end_date": "2026-12-05",
            "reason": "Family event",
        },
    )
    assert req1.status_code == 201, req1.text
    assert req1.json()["days_count"] == "2.0"

    overlap_req = await client.post(
        f"{BASE}/leave/requests",
        json={
            "policy_id": policy_id,
            "employee_code": "EMP-202",
            "employee_name": "Priya Nair",
            "start_date": "2026-12-05",
            "end_date": "2026-12-06",
        },
    )
    assert overlap_req.status_code == 409

    app1 = await client.patch(
        f"{BASE}/leave/requests/{req1.json()['id']}",
        json={"status": "approved", "review_note": "Covered by standby"},
    )
    assert app1.status_code == 200
    assert app1.json()["reviewed_at"] is not None

    req2 = await client.post(
        f"{BASE}/leave/requests",
        json={
            "policy_id": policy_id,
            "employee_code": "EMP-202",
            "employee_name": "Priya Nair",
            "start_date": "2026-12-10",
            "end_date": "2026-12-11",
        },
    )
    assert req2.status_code == 201

    over_quota = await client.patch(
        f"{BASE}/leave/requests/{req2.json()['id']}",
        json={"status": "approved"},
    )
    assert over_quota.status_code == 422


async def test_viewer_can_apply_for_and_only_read_own_leave(client: AsyncClient) -> None:
    policy = await client.post(
        f"{BASE}/leave/policies",
        json={"name": "Casual Leave", "code": "CL", "annual_quota_days": "12.0"},
    )
    assert policy.status_code == 201, policy.text

    viewer_headers = await sign_in(client, "viewer@acme.test")
    viewer = await client.get("/api/v1/auth/me", headers=viewer_headers)
    assert viewer.status_code == 200, viewer.text
    manager_headers = await sign_in(client, "pm@acme.test")
    manager = await client.get("/api/v1/auth/me", headers=manager_headers)
    assert manager.status_code == 200, manager.text
    manager_employee = await client.post(
        f"{BASE}/employees",
        json={
            "full_name": "HR Manager",
            "email": "pm@acme.test",
            "user_id": manager.json()["id"],
            "joined_on": "2026-01-01",
        },
    )
    assert manager_employee.status_code == 201, manager_employee.text
    employee = await client.post(
        f"{BASE}/employees",
        json={
            "full_name": "Suraz Employee",
            "email": "viewer@acme.test",
            "user_id": viewer.json()["id"],
            "manager_id": manager_employee.json()["id"],
            "joined_on": "2026-01-01",
        },
    )
    assert employee.status_code == 201, employee.text

    own_request = await client.post(
        f"{BASE}/leave/my-requests",
        headers=viewer_headers,
        json={
            "policy_id": policy.json()["id"],
            "start_date": "2026-12-10",
            "end_date": "2026-12-11",
            "reason": "Personal leave",
        },
    )
    assert own_request.status_code == 201, own_request.text
    assert own_request.json()["employee_code"] == employee.json()["employee_code"]
    assert own_request.json()["employee_name"] == "Suraz Employee"
    manager_notifications = await client.get("/api/v1/notifications", headers=manager_headers)
    assert manager_notifications.status_code == 200, manager_notifications.text
    leave_notification = next(
        item for item in manager_notifications.json()["items"] if item["kind"] == "leave_requested"
    )
    assert leave_notification["title"] == "Leave request from Suraz Employee"
    assert leave_notification["link"] == "/hrms"

    other_request = await client.post(
        f"{BASE}/leave/requests",
        json={
            "policy_id": policy.json()["id"],
            "employee_code": "EMP-OTHER",
            "employee_name": "Another Employee",
            "start_date": "2026-12-15",
            "end_date": "2026-12-15",
        },
    )
    assert other_request.status_code == 201, other_request.text

    viewer_requests = await client.get(f"{BASE}/leave/requests?limit=100", headers=viewer_headers)
    assert viewer_requests.status_code == 200, viewer_requests.text
    assert [row["employee_code"] for row in viewer_requests.json()["items"]] == [
        employee.json()["employee_code"]
    ]
    assert (
        await client.post(
            f"{BASE}/leave/requests",
            headers=viewer_headers,
            json={
                "policy_id": policy.json()["id"],
                "employee_code": "EMP-OTHER",
                "employee_name": "Another Employee",
                "start_date": "2026-12-20",
                "end_date": "2026-12-20",
            },
        )
    ).status_code == 403


async def test_self_service_leave_edge_cases(client: AsyncClient) -> None:
    policy = await client.post(
        f"{BASE}/leave/policies",
        json={"name": "Short Leave", "code": "SL", "annual_quota_days": "2.0"},
    )
    assert policy.status_code == 201, policy.text
    policy_id = policy.json()["id"]
    mine = f"{BASE}/leave/my-requests"
    dates = {"start_date": "2026-12-10", "end_date": "2026-12-10"}

    # Not linked to an employee record yet: cannot apply, and sees nothing.
    viewer_headers = await sign_in(client, "viewer@acme.test")
    unlinked = await client.post(
        mine, headers=viewer_headers, json={"policy_id": policy_id, **dates}
    )
    assert unlinked.status_code == 422, unlinked.text
    nothing = await client.get(f"{BASE}/leave/requests", headers=viewer_headers)
    assert nothing.status_code == 200
    assert nothing.json()["total"] == 0

    viewer = await client.get("/api/v1/auth/me", headers=viewer_headers)
    employee = await client.post(
        f"{BASE}/employees",
        json={
            "full_name": "Edge Employee",
            "email": "viewer@acme.test",
            "user_id": viewer.json()["id"],
            "joined_on": "2026-01-01",
        },
    )
    assert employee.status_code == 201, employee.text

    unknown = await client.post(
        mine, headers=viewer_headers, json={"policy_id": str(uuid.uuid4()), **dates}
    )
    assert unknown.status_code == 404, unknown.text
    first = await client.post(mine, headers=viewer_headers, json={"policy_id": policy_id, **dates})
    assert first.status_code == 201, first.text
    overlap = await client.post(
        mine, headers=viewer_headers, json={"policy_id": policy_id, **dates}
    )
    assert overlap.status_code == 409, overlap.text

    own = await client.get(f"{BASE}/leave/requests?status=pending", headers=viewer_headers)
    assert own.json()["total"] == 1
    approved = await client.get(f"{BASE}/leave/requests?status=approved", headers=viewer_headers)
    assert approved.json()["total"] == 0

    left = await client.post(
        f"{BASE}/employees/{employee.json()['id']}/status", json={"status": "exited"}
    )
    assert left.status_code == 200, left.text
    after_exit = await client.post(
        mine,
        headers=viewer_headers,
        json={"policy_id": policy_id, "start_date": "2026-12-28", "end_date": "2026-12-28"},
    )
    assert after_exit.status_code == 422, after_exit.text


async def test_ops_lists_open_and_missing_records_are_refused(client: AsyncClient) -> None:
    ghost = str(uuid.uuid4())
    for path in (
        "shifts",
        "rosters",
        "leave/policies",
        "leave/requests",
        "timesheets",
        "payroll/structures",
        "payroll/runs",
        "performance/appraisals",
        "biometric/batches",
        "labour/contractors",
        "labour/deployments",
        "labour/muster-rolls",
        "safety/permits",
        "safety/incidents",
    ):
        listed = await client.get(f"{BASE}/{path}")
        assert listed.status_code in {200, 404}, (path, listed.text)

    for path, body in (
        (f"shifts/{ghost}", {"name": "Ghost"}),
        (f"rosters/{ghost}", {"status": "cancelled"}),
        (f"leave/requests/{ghost}", {"status": "approved"}),
        (f"timesheets/{ghost}", {"status": "approved"}),
        (f"payroll/runs/{ghost}", {"status": "paid"}),
        (f"performance/appraisals/{ghost}", {"status": "completed"}),
        (f"biometric/batches/{ghost}/reconcile", {}),
        (f"labour/contractors/{ghost}", {"trade": "Ghost"}),
        (f"labour/deployments/{ghost}", {"status": "ended"}),
        (f"safety/permits/{ghost}", {"status": "closed"}),
    ):
        missing = await client.patch(f"{BASE}/{path}", json=body)
        assert missing.status_code in {404, 422}, (path, missing.text)

    shift = {"name": "Twin Shift", "start_time": "06:00", "end_time": "14:00"}
    assert (await client.post(f"{BASE}/shifts", json=shift)).status_code == 201
    assert (await client.post(f"{BASE}/shifts", json=shift)).status_code == 409
    policy = {"name": "Twin Policy", "code": "TP", "annual_quota_days": "5.0"}
    assert (await client.post(f"{BASE}/leave/policies", json=policy)).status_code == 201
    assert (await client.post(f"{BASE}/leave/policies", json=policy)).status_code == 409


async def test_payroll_auto_calc_and_appraisals(client: AsyncClient) -> None:
    project = await create_project(client)

    sal_res = await client.post(
        f"{BASE}/payroll/structures",
        json={
            "employee_code": "EMP-301",
            "employee_name": "Vikram Singh",
            "basic_pay": "30000.00",
            "allowances": "5000.00",
            "deductions": "1000.00",
            "overtime_hourly_rate": "200.00",
            "effective_from": "2026-12-01",
        },
    )
    assert sal_res.status_code == 201, sal_res.text

    ts_res = await client.post(
        f"{BASE}/timesheets",
        json={
            "project_id": project["id"],
            "employee_code": "EMP-301",
            "employee_name": "Vikram Singh",
            "work_date": "2026-12-07",
            "task_category": "Concrete pour",
            "regular_hours": "8.00",
            "overtime_hours": "4.00",
            "submit": True,
        },
    )
    assert ts_res.status_code == 201
    await client.patch(f"{BASE}/timesheets/{ts_res.json()['id']}", json={"status": "approved"})

    lop_policy = await client.post(
        f"{BASE}/leave/policies",
        json={
            "name": "Loss of Pay",
            "code": "LOP",
            "annual_quota_days": "30.0",
            "is_paid": False,
        },
    )
    assert lop_policy.status_code == 201
    lop_req = await client.post(
        f"{BASE}/leave/requests",
        json={
            "policy_id": lop_policy.json()["id"],
            "employee_code": "EMP-301",
            "employee_name": "Vikram Singh",
            "start_date": "2026-12-14",
            "end_date": "2026-12-15",
            "days_count": "1.5",
        },
    )
    assert lop_req.status_code == 201
    await client.patch(f"{BASE}/leave/requests/{lop_req.json()['id']}", json={"status": "approved"})

    run_res = await client.post(f"{BASE}/payroll/runs", json={"pay_month": "2026-12-01"})
    assert run_res.status_code == 201, run_res.text
    run = run_res.json()
    assert run["employee_count"] == 1
    assert run["total_gross"] == "35800.00"
    assert run["total_deductions"] == "2750.00"
    assert run["total_net"] == "33050.00"

    dup_run = await client.post(f"{BASE}/payroll/runs", json={"pay_month": "2026-12-01"})
    assert dup_run.status_code == 409

    slips = await client.get(f"{BASE}/payroll/runs/{run['id']}/payslips")
    assert slips.status_code == 200
    slip = slips.json()["items"][0]
    assert slip["overtime_hours"] == "4.00"
    assert slip["overtime_pay"] == "800.00"
    assert slip["unpaid_leave_days"] == "1.5"
    assert slip["lop_deduction"] == "1750.00"
    assert slip["net_pay"] == "33050.00"

    pay_before_approve = await client.patch(
        f"{BASE}/payroll/runs/{run['id']}", json={"status": "paid"}
    )
    assert pay_before_approve.status_code == 422

    app_run = await client.patch(f"{BASE}/payroll/runs/{run['id']}", json={"status": "approved"})
    assert app_run.status_code == 200
    paid_run = await client.patch(f"{BASE}/payroll/runs/{run['id']}", json={"status": "paid"})
    assert paid_run.status_code == 200
    assert paid_run.json()["paid_at"] is not None

    appr = await client.post(
        f"{BASE}/performance/appraisals",
        json={
            "project_id": project["id"],
            "cycle_name": "Q4 2026 Site Review",
            "employee_code": "EMP-301",
            "employee_name": "Vikram Singh",
            "reviewer_name": "Anand Verma",
            "self_rating": 4,
        },
    )
    assert appr.status_code == 201
    upd_appr = await client.patch(
        f"{BASE}/performance/appraisals/{appr.json()['id']}",
        json={"manager_rating": 5, "status": "completed", "remarks": "Exceeded slab targets"},
    )
    assert upd_appr.status_code == 200
    assert upd_appr.json()["status"] == "completed"


async def test_ops_permissions_and_tenant_isolation(client: AsyncClient) -> None:
    project = await create_project(client)
    shift_res = await client.post(
        f"{BASE}/shifts",
        json={"name": "General", "start_time": "09:00", "end_time": "18:00"},
    )
    assert shift_res.status_code == 201

    client.headers.update(await sign_in(client, "viewer@acme.test"))
    assert (await client.get(f"{BASE}/shifts")).status_code == 200
    assert (await client.get(f"{BASE}/leave/requests")).status_code == 200
    assert (await client.get(f"{BASE}/payroll/runs")).status_code == 403
    assert (
        await client.post(
            f"{BASE}/shifts", json={"name": "Blocked", "start_time": "09:00", "end_time": "18:00"}
        )
    ).status_code == 403

    client.headers.update(await sign_in(client, "admin@beta.test"))
    assert (await client.get(f"{BASE}/shifts")).json()["total"] == 0
    cross_roster = await client.post(
        f"{BASE}/rosters",
        json={
            "project_id": project["id"],
            "shift_id": shift_res.json()["id"],
            "employee_code": "EMP-X",
            "employee_name": "Cross Tenant",
            "start_date": "2026-12-01",
            "end_date": "2026-12-02",
        },
    )
    assert cross_roster.status_code == 404


async def test_dashboard_kpis_allocations_sync_batches_and_ghost_signals(
    client: AsyncClient,
) -> None:
    project = await create_project(client)
    today_str = today_in("Asia/Kolkata").isoformat()

    shift_res = await client.post(
        f"{BASE}/shifts",
        json={"name": "Allocation Shift", "start_time": "08:00", "end_time": "17:00"},
    )
    assert shift_res.status_code == 201
    roster_res = await client.post(
        f"{BASE}/rosters",
        json={
            "project_id": project["id"],
            "shift_id": shift_res.json()["id"],
            "employee_code": "EMP-701",
            "employee_name": "Kiran Rao",
            "role_title": "Safety Stewardship",
            "supervisor_name": "Rakesh Kadam",
            "allocation_pct": 75,
            "start_date": today_str,
            "end_date": today_str,
        },
    )
    assert roster_res.status_code == 201, roster_res.text
    roster = roster_res.json()
    assert roster["role_title"] == "Safety Stewardship"
    assert roster["supervisor_name"] == "Rakesh Kadam"
    assert roster["allocation_pct"] == 75
    await client.patch(f"{BASE}/rosters/{roster['id']}", json={"status": "active"})

    policy = await client.post(
        f"{BASE}/leave/policies",
        json={"name": "Annual", "code": "AL", "annual_quota_days": "15.0", "is_paid": True},
    )
    leave_req = await client.post(
        f"{BASE}/leave/requests",
        json={
            "policy_id": policy.json()["id"],
            "employee_code": "EMP-702",
            "employee_name": "Meera Das",
            "start_date": today_str,
            "end_date": today_str,
        },
    )
    assert leave_req.status_code == 201
    await client.patch(
        f"{BASE}/leave/requests/{leave_req.json()['id']}", json={"status": "approved"}
    )

    site = await client.post(
        f"{BASE}/work-sites",
        json={
            "project_id": project["id"],
            "name": "North Gate",
            "latitude": 17.44,
            "longitude": 78.38,
            "radius_m": 200,
        },
    )
    assert site.status_code == 201, site.text
    device = await client.post(
        f"{BASE}/biometric/devices",
        json={
            "work_site_id": site.json()["id"],
            "name": "Gate FacePulse",
            "serial_number": "SN-777",
        },
    )
    assert device.status_code == 201, device.text
    device_id = device.json()["id"]

    batch = await client.post(
        f"{BASE}/biometric/batches",
        json={
            "device_id": device_id,
            "batch_code": "SYNC-20261203-01",
            "received_count": 50,
            "processed_count": 48,
            "failed_count": 2,
            "error_summary": "2 unmatched templates",
        },
    )
    assert batch.status_code == 201, batch.text
    assert batch.json()["status"] == "partial"
    assert batch.json()["reconciled"] is False

    signals_before = await client.get(f"{BASE}/workforce/ghost-signals")
    assert signals_before.status_code == 200
    assert any(s["signal_type"] == "biometric_mismatch" for s in signals_before.json()["items"])

    rec = await client.patch(f"{BASE}/biometric/batches/{batch.json()['id']}/reconcile")
    assert rec.status_code == 200
    assert rec.json()["reconciled"] is True
    assert rec.json()["reconciled_at"] is not None

    dash = await client.get(f"{BASE}/dashboard")
    assert dash.status_code == 200, dash.text
    d = dash.json()
    assert d["on_leave_today"] == 1
    assert d["site_workforce"] == 1
    assert d["project_workforce"] == [{"label": "Cedar", "count": 1}]
    assert len(d["attendance_trend_detail"]) == 7
    assert d["attendance_trend_detail"][-1]["on_leave"] == 1


async def test_create_and_update_employee_with_invite_links_user_for_qr_punch(
    client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="app.mailer.console")
    project = await create_project(client)
    site = (
        await client.post(
            f"{BASE}/work-sites",
            json={
                "project_id": project["id"],
                "name": "South Gate",
                "latitude": 17.44,
                "longitude": 78.38,
                "radius_m": 200,
            },
        )
    ).json()

    roles_res = await client.get("/api/v1/admin/module-roles", params={"module_id": "hrms"})
    assert roles_res.status_code == 200
    employee_role = next(r for r in roles_res.json() if r["name"] == "Employee")

    # Missing email -> 422
    no_email = await client.post(
        f"{BASE}/employees",
        json={
            "full_name": "No Email",
            "joined_on": "2026-12-01",
            "invite_module_role_id": employee_role["id"],
        },
    )
    assert no_email.status_code == 422

    # Create employee + send portal invite in one call
    created = await client.post(
        f"{BASE}/employees",
        json={
            "full_name": "Suraz",
            "email": "suraz@acme.test",
            "joined_on": "2026-12-01",
            "invite_module_role_id": employee_role["id"],
        },
    )
    assert created.status_code == 201, created.text
    emp_id = created.json()["id"]
    assert created.json()["has_login"] is False

    token_match = re.findall(r"#token=([A-Za-z0-9_-]+)", caplog.text)
    assert token_match, f"Expected invite link token in logs, got: {caplog.text}"
    invite_token = token_match[-1]

    # Accept the invite -> auto-links the employee and lets Suraz scan the gate QR immediately
    admin_auth = dict(client.headers)
    client.headers.pop("Authorization", None)
    client.cookies.clear()
    accepted = await client.post(
        "/api/v1/auth/accept-invite",
        json={"token": invite_token, "name": "Suraz", "password": GOOD_PASSWORD},
    )
    assert accepted.status_code == 200, accepted.text
    suraz_token = accepted.json()["access_token"]
    suraz_me = accepted.json()["user"]

    client.headers.update({"Authorization": f"Bearer {suraz_token}"})
    punch = await client.post(
        f"{BASE}/attendance/punch",
        json={
            "qr_token": site["qr_token"],
            "latitude": "17.440000",
            "longitude": "78.380000",
            "accuracy_m": "10.0",
        },
    )
    assert punch.status_code == 200, punch.text
    assert punch.json()["action"] == "check_in"

    client.headers.update(admin_auth)
    refreshed = await client.get(f"{BASE}/employees/{emp_id}")
    assert refreshed.status_code == 200
    assert refreshed.json()["has_login"] is True
    assert refreshed.json()["user_email"] == "suraz@acme.test"
    # The role shown is the HRMS role they were invited with; they were never given CRM access.
    assert refreshed.json()["user_role_id"] == employee_role["id"]
    assert refreshed.json()["user_role_name"] == "Employee"
    assert suraz_me["modules"] == ["hrms"]
    assert suraz_me["permissions"] == []

    # Existing unlinked employee can also be invited on PATCH
    existing = await client.post(
        f"{BASE}/employees",
        json={"full_name": "Vikram", "email": "vikram@acme.test", "joined_on": "2026-12-01"},
    )
    assert existing.status_code == 201
    patched = await client.patch(
        f"{BASE}/employees/{existing.json()['id']}",
        json={"invite_module_role_id": employee_role["id"]},
    )
    assert patched.status_code == 200, patched.text
    assert len(re.findall(r"#token=([A-Za-z0-9_-]+)", caplog.text)) >= 2


@pytest.mark.asyncio
async def test_payroll_eligibility_recalculate_and_delete(client: AsyncClient) -> None:
    admin_auth = await sign_in(client, "admin@acme.test")
    client.headers.update(admin_auth)

    # Employee joined Jan 2025 with salary effective Jan 2025 -> eligible for Jan 2025 & Feb 2025.
    early = await client.post(
        f"{BASE}/employees",
        json={"full_name": "Early Joiner", "joined_on": "2025-01-01"},
    )
    assert early.status_code == 201, early.text
    early_emp = early.json()

    # Employee joined Dec 2026 -> MUST NOT be included in Jan 2025 or Feb 2025 pay runs.
    late = await client.post(
        f"{BASE}/employees",
        json={"full_name": "Late Joiner", "joined_on": "2026-12-10"},
    )
    assert late.status_code == 201, late.text
    late_emp = late.json()

    # Employee exited Jan 2025 -> eligible for Jan 2025, excluded from Feb 2025 onwards.
    exited = await client.post(
        f"{BASE}/employees",
        json={"full_name": "Jan Leaver", "joined_on": "2024-06-01"},
    )
    assert exited.status_code == 201, exited.text
    exited_emp = exited.json()
    exit_res = await client.post(
        f"{BASE}/employees/{exited_emp['id']}/status",
        json={"status": "exited", "exited_on": "2025-01-20"},
    )
    assert exit_res.status_code == 200, exit_res.text

    for emp, eff, basic in (
        (early_emp, "2026-11-01", "20000.00"),
        (late_emp, "2025-01-01", "40000.00"),
        (exited_emp, "2025-01-01", "15000.00"),
    ):
        sal = await client.post(
            f"{BASE}/payroll/structures",
            json={
                "employee_code": emp["employee_code"],
                "employee_name": emp["full_name"],
                "basic_pay": basic,
                "allowances": "0.00",
                "deductions": "0.00",
                "overtime_hourly_rate": "0.00",
                "effective_from": eff,
            },
        )
        assert sal.status_code == 201, sal.text

    # Before anyone joined (2024-01-01), no eligible salary structures -> 422
    too_early = await client.post(f"{BASE}/payroll/runs", json={"pay_month": "2024-01-01"})
    assert too_early.status_code == 422

    # Jan 2025 includes Early Joiner + Jan Leaver (excludes Late Joiner who joined Dec 2026),
    # even when Early Joiner's single salary structure carries a later effective_from date.
    jan_run_res = await client.post(f"{BASE}/payroll/runs", json={"pay_month": "2025-01-01"})
    assert jan_run_res.status_code == 201, jan_run_res.text
    jan_run = jan_run_res.json()
    assert jan_run["employee_count"] == 2
    assert jan_run["total_net"] == "35000.00"

    jan_slips = (await client.get(f"{BASE}/payroll/runs/{jan_run['id']}/payslips")).json()["items"]
    assert {s["employee_code"] for s in jan_slips} == {
        early_emp["employee_code"],
        exited_emp["employee_code"],
    }

    # Feb 2025 excludes Jan Leaver (exited 2025-01-20) & Late Joiner, and draft can be deleted cleanly
    feb_res = await client.post(f"{BASE}/payroll/runs", json={"pay_month": "2025-02-01"})
    assert feb_res.status_code == 201, feb_res.text
    assert feb_res.json()["employee_count"] == 1
    feb_id = feb_res.json()["id"]
    assert (await client.delete(f"{BASE}/payroll/runs/{feb_id}")).status_code == 204
    assert (await client.get(f"{BASE}/payroll/runs/{feb_id}/payslips")).status_code == 404

    # Updating Early Joiner's salary structure (EPF + PT) and moving Jan Leaver's joining date past
    # Jan 2025 updates recalculated totals and removes Jan Leaver from the draft pay run.
    upd_sal = await client.post(
        f"{BASE}/payroll/structures",
        json={
            "employee_code": early_emp["employee_code"],
            "employee_name": early_emp["full_name"],
            "basic_pay": "25000.00",
            "allowances": "0.00",
            "epf_contribution": "1800.00",
            "professional_tax": "200.00",
            "deductions": "0.00",
            "overtime_hourly_rate": "0.00",
            "effective_from": "2026-11-01",
        },
    )
    assert upd_sal.status_code == 201
    reactivate = await client.post(
        f"{BASE}/employees/{exited_emp['id']}/status",
        json={"status": "active"},
    )
    assert reactivate.status_code == 200, reactivate.text
    move_exit = await client.post(
        f"{BASE}/employees/{exited_emp['id']}/status",
        json={"status": "exited", "exited_on": "2024-12-20"},
    )
    assert move_exit.status_code == 200, move_exit.text

    recalc_res = await client.post(f"{BASE}/payroll/runs/{jan_run['id']}/recalculate")
    assert recalc_res.status_code == 200, recalc_res.text
    recalc = recalc_res.json()
    assert recalc["employee_count"] == 1
    assert recalc["total_deductions"] == "2000.00"
    assert recalc["total_net"] == "23000.00"
    recalc_slips = (await client.get(f"{BASE}/payroll/runs/{jan_run['id']}/payslips")).json()[
        "items"
    ]
    assert [s["employee_code"] for s in recalc_slips] == [early_emp["employee_code"]]
    assert recalc_slips[0]["epf_contribution"] == "1800.00"
    assert recalc_slips[0]["professional_tax"] == "200.00"
    assert recalc_slips[0]["total_deductions"] == "2000.00"

    # Approved runs cannot be recalculated or deleted (422)
    assert (
        await client.patch(f"{BASE}/payroll/runs/{jan_run['id']}", json={"status": "approved"})
    ).status_code == 200
    assert (
        await client.post(f"{BASE}/payroll/runs/{jan_run['id']}/recalculate")
    ).status_code == 422
    assert (await client.delete(f"{BASE}/payroll/runs/{jan_run['id']}")).status_code == 422
