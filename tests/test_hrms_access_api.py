"""Who reaches what in HRMS (superuser and restricted RLS): a team lead acts only on their direct
reports; finance approves payroll that a payroll officer prepares; self-service (checking in, own
leave) needs HRMS enabled and some HRMS role, the permission-less Employee role included."""

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tenancy import clear_bindings
from app.modules.auth.service import IdentityService
from tests.conftest import AppRole
from tests.support import GOOD_PASSWORD, SYSTEM

BASE = "/api/v1/hrms"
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
    for role, module_roles, email in (
        ("Administrator", None, "admin@acme.test"),
        ("Member", {"hrms": "team_lead"}, "lead@acme.test"),
        ("Member", {"hrms": "team_lead"}, "lonely-lead@acme.test"),
        ("Member", None, "report@acme.test"),
        ("Member", None, "outsider@acme.test"),
        ("Member", {"hrms": "employee"}, "staff@acme.test"),
        ("Member", {"hrms": "finance"}, "finance@acme.test"),
        ("Member", {"hrms": "payroll_officer"}, "payroll@acme.test"),
    ):
        await identity.create_user(
            acme.id,
            role_name=role,
            module_roles=module_roles,
            email=email,
            name="HRMS Team User",
            password=GOOD_PASSWORD,
            context=SYSTEM,
        )
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    client.headers.update(await sign_in(client, "admin@acme.test"))
    return client


async def user_id(client: AsyncClient, email: str) -> str:
    me = await client.get("/api/v1/auth/me", headers=await sign_in(client, email))
    assert me.status_code == 200, me.text
    value: str = me.json()["id"]
    return value


async def add_employee(client: AsyncClient, name: str, **extra: Any) -> dict[str, Any]:
    res = await client.post(
        f"{BASE}/employees", json={"full_name": name, "joined_on": "2026-01-01", **extra}
    )
    assert res.status_code == 201, res.text
    body: dict[str, Any] = res.json()
    return body


def person(employee: dict[str, Any], uid: str | None = None) -> dict[str, Any]:
    """The fields that tie a leave request, timesheet or appraisal to an employee."""
    out: dict[str, Any] = {
        "employee_code": employee["employee_code"],
        "employee_name": employee["full_name"],
        "employee_id": employee["id"],
    }
    if uid is not None:
        out["user_id"] = uid
    return out


async def test_team_lead_acts_only_on_direct_reports(client: AsyncClient) -> None:
    admin = dict(client.headers)
    lead_uid = await user_id(client, "lead@acme.test")
    report_uid = await user_id(client, "report@acme.test")
    outsider_uid = await user_id(client, "outsider@acme.test")
    client.headers.update(admin)

    lead_emp = await add_employee(client, "Lena Lead", user_id=lead_uid)
    report = await add_employee(
        client, "Ravi Report", user_id=report_uid, manager_id=lead_emp["id"]
    )
    # A report with no login: their records are tied by employee id alone.
    crew = await add_employee(client, "Chitra Crew", manager_id=lead_emp["id"])
    outsider = await add_employee(client, "Omar Outsider", user_id=outsider_uid)

    project = await client.post("/api/v1/projects", json={"name": "Cedar", "status": "active"})
    assert project.status_code == 201, project.text
    policy = await client.post(
        f"{BASE}/leave/policies",
        json={"name": "Casual Leave", "code": "CL", "annual_quota_days": "12.0"},
    )
    assert policy.status_code == 201, policy.text

    leave: dict[str, str] = {}
    timesheet: dict[str, str] = {}
    appraisal: dict[str, str] = {}
    for key, emp, uid in (
        ("report", report, report_uid),
        ("outsider", outsider, outsider_uid),
        ("self", lead_emp, lead_uid),
    ):
        res = await client.post(
            f"{BASE}/leave/requests",
            json={
                "policy_id": policy.json()["id"],
                "start_date": "2026-12-10",
                "end_date": "2026-12-10",
                **person(emp, uid),
            },
        )
        assert res.status_code == 201, res.text
        leave[key] = res.json()["id"]
        res = await client.post(
            f"{BASE}/timesheets",
            json={
                "project_id": project.json()["id"],
                "work_date": "2026-12-03",
                "task_category": "Rebar tying",
                "regular_hours": "8.00",
                "submit": True,
                **person(emp, uid),
            },
        )
        assert res.status_code == 201, res.text
        timesheet[key] = res.json()["id"]
        res = await client.post(
            f"{BASE}/performance/appraisals",
            json={"cycle_name": "Q4 2026", "reviewer_name": "HR", **person(emp)},
        )
        assert res.status_code == 201, res.text
        appraisal[key] = res.json()["id"]

    lead = await sign_in(client, "lead@acme.test")

    # Employees: the direct reports only; anyone else (themselves included) is not found.
    people = await client.get(f"{BASE}/employees", headers=lead)
    assert people.status_code == 200, people.text
    assert sorted(r["full_name"] for r in people.json()["items"]) == ["Chitra Crew", "Ravi Report"]
    assert people.json()["total"] == 2
    asked_other = await client.get(
        f"{BASE}/employees", params={"manager_id": outsider["id"]}, headers=lead
    )
    assert asked_other.json()["total"] == 0
    assert (await client.get(f"{BASE}/employees/{report['id']}", headers=lead)).status_code == 200
    for other in (outsider, lead_emp):
        assert (
            await client.get(f"{BASE}/employees/{other['id']}", headers=lead)
        ).status_code == 404

    # Lists hold the team's records only.
    for path, ids in (
        ("leave/requests", leave),
        ("timesheets", timesheet),
        ("performance/appraisals", appraisal),
    ):
        res = await client.get(f"{BASE}/{path}", headers=lead)
        assert res.status_code == 200, res.text
        assert [r["id"] for r in res.json()["items"]] == [ids["report"]], path

    # Decisions on a report's records go through; anyone else's (or their own) are not found.
    for key in ("outsider", "self"):
        assert (
            await client.patch(
                f"{BASE}/leave/requests/{leave[key]}", json={"status": "approved"}, headers=lead
            )
        ).status_code == 404
        assert (
            await client.patch(
                f"{BASE}/timesheets/{timesheet[key]}", json={"status": "approved"}, headers=lead
            )
        ).status_code == 404
        assert (
            await client.patch(
                f"{BASE}/performance/appraisals/{appraisal[key]}",
                json={"manager_rating": 5},
                headers=lead,
            )
        ).status_code == 404
    approved = await client.patch(
        f"{BASE}/leave/requests/{leave['report']}", json={"status": "approved"}, headers=lead
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    assert approved.json()["reviewed_at"] is not None
    ts = await client.patch(
        f"{BASE}/timesheets/{timesheet['report']}", json={"status": "approved"}, headers=lead
    )
    assert ts.status_code == 200, ts.text
    rated = await client.patch(
        f"{BASE}/performance/appraisals/{appraisal['report']}",
        json={"manager_rating": 4, "remarks": "Solid quarter"},
        headers=lead,
    )
    assert rated.status_code == 200, rated.text
    assert rated.json()["manager_rating"] == 4

    # New appraisals: for a report, yes; for anyone else or themselves, not found.
    new = {"cycle_name": "Q1 2027", "reviewer_name": "Lena Lead"}
    created = await client.post(
        f"{BASE}/performance/appraisals", json={**new, **person(crew)}, headers=lead
    )
    assert created.status_code == 201, created.text
    for other in (outsider, lead_emp):
        assert (
            await client.post(
                f"{BASE}/performance/appraisals", json={**new, **person(other)}, headers=lead
            )
        ).status_code == 404
    unnamed = {k: v for k, v in person(crew).items() if k != "employee_id"}
    assert (
        await client.post(f"{BASE}/performance/appraisals", json={**new, **unnamed}, headers=lead)
    ).status_code == 404

    # They can load the leave types (to apply for their own leave).
    assert (await client.get(f"{BASE}/leave/policies", headers=lead)).json()["total"] == 1

    # Company-wide and salary screens stay closed.
    for path in (
        "payroll/runs",
        "payroll/structures",
        "departments",
        "dashboard",
        "positions",
        "attendance/daily",
    ):
        assert (await client.get(f"{BASE}/{path}", headers=lead)).status_code == 403, path
    assert (
        await client.post(f"{BASE}/payroll/runs", json={"pay_month": "2026-12-01"}, headers=lead)
    ).status_code == 403

    # HR still sees everyone.
    client.headers.update(admin)
    assert (await client.get(f"{BASE}/leave/requests")).json()["total"] == 3
    assert (await client.get(f"{BASE}/employees")).json()["total"] == 4


async def test_team_lead_without_an_employee_record_sees_nobody(client: AsyncClient) -> None:
    await add_employee(client, "Someone Else")
    lonely = await sign_in(client, "lonely-lead@acme.test")
    for path in ("employees", "leave/requests", "timesheets", "performance/appraisals"):
        res = await client.get(f"{BASE}/{path}", headers=lonely)
        assert res.status_code == 200, res.text
        assert res.json()["total"] == 0, path


async def test_finance_approves_what_payroll_prepares(client: AsyncClient) -> None:
    structure = await client.post(
        f"{BASE}/payroll/structures",
        json={
            "employee_code": "EMP-301",
            "employee_name": "Vikram Singh",
            "basic_pay": "30000.00",
            "allowances": "5000.00",
            "deductions": "1000.00",
            "effective_from": "2026-12-01",
        },
    )
    assert structure.status_code == 201, structure.text

    payroll = await sign_in(client, "payroll@acme.test")
    run = await client.post(
        f"{BASE}/payroll/runs", json={"pay_month": "2026-12-01"}, headers=payroll
    )
    assert run.status_code == 201, run.text
    run_url = f"{BASE}/payroll/runs/{run.json()['id']}"
    assert (
        await client.patch(run_url, json={"status": "approved"}, headers=payroll)
    ).status_code == 403

    finance = await sign_in(client, "finance@acme.test")
    assert (await client.get(f"{BASE}/payroll/runs", headers=finance)).json()["total"] == 1
    assert (await client.get(f"{BASE}/payroll/structures", headers=finance)).status_code == 200
    slips = await client.get(f"{run_url}/payslips", headers=finance)
    assert slips.status_code == 200, slips.text
    assert slips.json()["total"] == 1
    assert (
        await client.post(f"{BASE}/payroll/runs", json={"pay_month": "2027-01-01"}, headers=finance)
    ).status_code == 403
    assert (
        await client.post(
            f"{BASE}/payroll/structures",
            json={
                "employee_code": "EMP-302",
                "employee_name": "Asha Rao",
                "basic_pay": "1.00",
                "effective_from": "2026-12-01",
            },
            headers=finance,
        )
    ).status_code == 403
    approved = await client.patch(run_url, json={"status": "approved"}, headers=finance)
    assert approved.status_code == 200, approved.text
    paid = await client.patch(run_url, json={"status": "paid"}, headers=finance)
    assert paid.status_code == 200, paid.text
    assert paid.json()["paid_at"] is not None


async def test_self_service_needs_hrms_enabled_and_an_hrms_role(
    client: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    admin = dict(client.headers)
    staff_uid = await user_id(client, "staff@acme.test")
    report_uid = await user_id(client, "report@acme.test")
    client.headers.update(admin)
    await add_employee(client, "Sita Staff", user_id=staff_uid)
    # Linked to an employee, but holding no HRMS role.
    await add_employee(client, "Ravi Report", user_id=report_uid)
    policy = await client.post(
        f"{BASE}/leave/policies",
        json={"name": "Casual Leave", "code": "CL", "annual_quota_days": "12.0"},
    )
    assert policy.status_code == 201, policy.text
    leave = {"policy_id": policy.json()["id"], "start_date": "2026-12-10", "end_date": "2026-12-10"}
    # A QR code that is no site's: past the access check, the punch itself is refused (404).
    punch = {"qr_token": "x" * 24, "latitude": "12.971600", "longitude": "77.594600"}

    async def calls(headers: dict[str, str]) -> list[int]:
        return [
            (
                await client.post(f"{BASE}/attendance/punch", json=punch, headers=headers)
            ).status_code,
            (await client.get(f"{BASE}/attendance/me", headers=headers)).status_code,
            (
                await client.post(f"{BASE}/leave/my-requests", json=leave, headers=headers)
            ).status_code,
            (await client.get(f"{BASE}/leave/my-requests", headers=headers)).status_code,
        ]

    no_role = await sign_in(client, "report@acme.test")
    assert await calls(no_role) == [403, 403, 403, 403]
    assert (await client.get(f"{BASE}/leave/policies", headers=no_role)).status_code == 403

    staff = await sign_in(client, "staff@acme.test")
    # The leave types for the request form are open to them, but not editing them.
    types = await client.get(f"{BASE}/leave/policies", headers=staff)
    assert types.status_code == 200, types.text
    assert [p["id"] for p in types.json()["items"]] == [policy.json()["id"]]
    assert (
        await client.post(
            f"{BASE}/leave/policies", json={"name": "Extra", "code": "EX"}, headers=staff
        )
    ).status_code == 403
    assert await calls(staff) == [404, 200, 201, 200]
    mine = await client.get(f"{BASE}/leave/my-requests", headers=staff)
    assert [r["employee_name"] for r in mine.json()["items"]] == ["Sita Staff"]
    # Self-service opens no HR screens.
    assert (await client.get(f"{BASE}/leave/requests", headers=staff)).status_code == 403
    assert (await client.get(f"{BASE}/employees", headers=staff)).status_code == 403

    # HRMS switched off for the organization: module_not_enabled, even for the employee.
    await app_role.off()
    await session.execute(
        text(
            "update organization_modules set status = 'suspended' where module_id = 'hrms' "
            "and organization_id = (select id from organizations where name = 'Acme Builders')"
        )
    )
    await session.commit()
    staff = await sign_in(client, "staff@acme.test")
    res = await client.get(f"{BASE}/attendance/me", headers=staff)
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "module_not_enabled"
    assert await calls(staff) == [403, 403, 403, 403]
    assert (await client.get(f"{BASE}/leave/policies", headers=staff)).status_code == 403


async def test_team_lead_creates_only_for_reports_and_never_company_config(
    client: AsyncClient,
) -> None:
    admin = dict(client.headers)
    lead_uid = await user_id(client, "lead@acme.test")
    report_uid = await user_id(client, "report@acme.test")
    outsider_uid = await user_id(client, "outsider@acme.test")
    client.headers.update(admin)
    lead_emp = await add_employee(client, "Lena Lead", user_id=lead_uid)
    report = await add_employee(
        client, "Ravi Report", user_id=report_uid, manager_id=lead_emp["id"]
    )
    outsider = await add_employee(client, "Omar Outsider", user_id=outsider_uid)
    project = await client.post("/api/v1/projects", json={"name": "Cedar", "status": "active"})
    assert project.status_code == 201, project.text
    policy = await client.post(
        f"{BASE}/leave/policies",
        json={"name": "Casual Leave", "code": "CL", "annual_quota_days": "12.0"},
    )
    assert policy.status_code == 201, policy.text
    shift = await client.post(
        f"{BASE}/shifts", json={"name": "General", "start_time": "09:00", "end_time": "18:00"}
    )
    assert shift.status_code == 201, shift.text
    outsider_roster = await client.post(
        f"{BASE}/rosters",
        json={
            "project_id": project.json()["id"],
            "shift_id": shift.json()["id"],
            "start_date": "2026-12-01",
            "end_date": "2026-12-05",
            **person(outsider, outsider_uid),
        },
    )
    assert outsider_roster.status_code == 201, outsider_roster.text

    lead = await sign_in(client, "lead@acme.test")
    bodies = {
        "leave/requests": {
            "policy_id": policy.json()["id"],
            "start_date": "2026-12-10",
            "end_date": "2026-12-10",
        },
        "timesheets": {
            "project_id": project.json()["id"],
            "work_date": "2026-12-03",
            "task_category": "Rebar tying",
            "regular_hours": "8.00",
        },
        "rosters": {
            "project_id": project.json()["id"],
            "shift_id": shift.json()["id"],
            "start_date": "2026-12-01",
            "end_date": "2026-12-05",
        },
    }
    mixed = {**person(report, report_uid), "employee_code": outsider["employee_code"]}
    not_named = {k: v for k, v in person(report).items() if k != "employee_id"}
    for path, body in bodies.items():
        # Anyone outside the team, themselves, or a report's id under someone else's code or
        # login: not found.
        for target in (
            person(outsider, outsider_uid),
            person(lead_emp, lead_uid),
            mixed,
            {**person(report), "user_id": outsider_uid},
            not_named,
        ):
            res = await client.post(f"{BASE}/{path}", json={**body, **target}, headers=lead)
            assert res.status_code == 404, (path, target, res.text)
        made = await client.post(
            f"{BASE}/{path}", json={**body, **person(report, report_uid)}, headers=lead
        )
        assert made.status_code == 201, (path, made.text)
        if path == "rosters":
            report_roster = made.json()["id"]

    # Roster changes: their report's, yes; anyone else's, not found.
    assert (
        await client.patch(
            f"{BASE}/rosters/{report_roster}", json={"status": "active"}, headers=lead
        )
    ).status_code == 200
    assert (
        await client.patch(
            f"{BASE}/rosters/{outsider_roster.json()['id']}",
            json={"status": "active"},
            headers=lead,
        )
    ).status_code == 404

    # Company-wide configuration is not theirs to change.
    assert (
        await client.post(
            f"{BASE}/shifts",
            json={"name": "Night", "start_time": "21:00", "end_time": "06:00"},
            headers=lead,
        )
    ).status_code == 403
    assert (
        await client.patch(
            f"{BASE}/shifts/{shift.json()['id']}", json={"name": "Renamed"}, headers=lead
        )
    ).status_code == 403
    assert (
        await client.post(
            f"{BASE}/leave/policies", json={"name": "Extra", "code": "EX"}, headers=lead
        )
    ).status_code == 403
