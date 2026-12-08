"""HR assigns Site Managers to projects, and an Employee asks for their own leave."""

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.service import IdentityService
from tests.hrms_support import sign_in
from tests.test_module_head import _company, _hrms_member

HRMS = "/api/v1/hrms"
SITE = f"{HRMS}/site"


async def _as(client: AsyncClient, email: str) -> None:
    client.headers.clear()
    client.headers.update(await sign_in(client, email))


async def test_hr_assigns_a_site_manager_to_a_project_and_takes_it_back(
    client: AsyncClient, identity: IdentityService, session: AsyncSession
) -> None:
    org = await _company(identity, session)
    await _hrms_member(identity, session, org, "hr@split.test", "hr_manager")
    await _hrms_member(identity, session, org, "sm@split.test", "site_manager")
    await _hrms_member(identity, session, org, "emp@split.test", "employee")
    await _as(client, "admin@split.test")
    project = (
        await client.post("/api/v1/projects", json={"name": "Cedar", "status": "active"})
    ).json()
    await _as(client, "hr@split.test")
    site = await client.post(
        f"{HRMS}/work-sites",
        json={"project_id": project["id"], "name": "Gate", "latitude": 12.9, "longitude": 77.5},
    )
    assert site.status_code == 201, site.text

    # The form offers people whose role records attendance, the projects and the sites.
    options = (await client.get(f"{SITE}/assignment-options")).json()
    offered = {p["email"]: p["account_id"] for p in options["people"]}
    assert "sm@split.test" in offered
    assert "emp@split.test" not in offered  # an Employee records no attendance
    assert [p["name"] for p in options["projects"]] == ["Cedar"]
    assert [s["name"] for s in options["sites"]] == ["Gate"]

    body = {"account_id": offered["sm@split.test"], "project_id": project["id"]}
    created = await client.post(f"{SITE}/assignments", json=body)
    assert created.status_code == 201, created.text
    assert created.json()["project_name"] == "Cedar"
    assert created.json()["work_site_name"] is None  # every site of the project
    assert (await client.post(f"{SITE}/assignments", json=body)).status_code == 409

    listed = (await client.get(f"{SITE}/assignments")).json()
    assert [(a["person_email"], a["project_name"]) for a in listed] == [("sm@split.test", "Cedar")]

    # Not just anyone, and not a project or site that is not there.
    refused = await client.post(
        f"{SITE}/assignments",
        json={**body, "account_id": "00000000-0000-4000-8000-000000000001"},
    )
    assert refused.status_code == 422
    missing = await client.post(
        f"{SITE}/assignments", json={**body, "project_id": "00000000-0000-4000-8000-000000000000"}
    )
    assert missing.status_code == 404

    # Assignments are HR's to give: the Site Manager cannot read or change them.
    await _as(client, "sm@split.test")
    assert (await client.get(f"{SITE}/assignments")).status_code == 403
    assert (await client.post(f"{SITE}/assignments", json=body)).status_code == 403

    await _as(client, "hr@split.test")
    assert (
        await client.post(f"{SITE}/assignments/{created.json()['id']}/revoke")
    ).status_code == 204
    assert (await client.get(f"{SITE}/assignments")).json() == []
    assert (
        await client.post(f"{SITE}/assignments/{created.json()['id']}/revoke")
    ).status_code == 404


async def test_an_employee_asks_for_their_own_leave_and_sees_only_that(
    client: AsyncClient, identity: IdentityService, session: AsyncSession
) -> None:
    org = await _company(identity, session)
    await _hrms_member(identity, session, org, "hr@split.test", "hr_manager")
    await _hrms_member(identity, session, org, "emp@split.test", "employee")
    await _as(client, "emp@split.test")
    me = (await client.get("/api/v1/auth/me")).json()
    assert "hrms:leave_own" in me["module_permissions"]["hrms"]
    assert "hrms:view" not in me["module_permissions"]["hrms"]

    await _as(client, "hr@split.test")
    employee = await client.post(
        f"{HRMS}/employees",
        json={
            "full_name": "Esha Nair",
            "email": "emp@split.test",
            "joined_on": "2026-01-05",
            "user_id": me["id"],
        },
    )
    assert employee.status_code == 201, employee.text
    policy = await client.post(
        f"{HRMS}/leave/policies", json={"name": "Casual", "code": "CL", "annual_quota_days": "12"}
    )
    assert policy.status_code == 201, policy.text

    await _as(client, "emp@split.test")
    policies = await client.get(f"{HRMS}/leave/policies")
    assert policies.status_code == 200
    asked = await client.post(
        f"{HRMS}/leave/my-requests",
        json={
            "policy_id": policy.json()["id"],
            "start_date": "2026-12-21",
            "end_date": "2026-12-22",
        },
    )
    assert asked.status_code == 201, asked.text
    own = (await client.get(f"{HRMS}/leave/requests")).json()
    assert [r["employee_name"] for r in own["items"]] == ["Esha Nair"]
    # Nothing else of HR's opens up for them.
    assert (await client.get(f"{HRMS}/employees")).status_code == 403
    assert (
        await client.post(
            f"{HRMS}/leave/policies", json={"name": "X", "code": "X", "annual_quota_days": "1"}
        )
    ).status_code == 403

    # The HR Manager, whose rights come from the HRMS role, sees everyone's leave.
    await _as(client, "hr@split.test")
    everyone = (await client.get(f"{HRMS}/leave/requests")).json()
    assert everyone["total"] == 1
