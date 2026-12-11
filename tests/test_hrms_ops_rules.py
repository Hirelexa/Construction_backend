# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""The rules around shifts, rosters, leave, timesheets and payroll runs: what is refused, and the
records that can no longer change once they are done."""

import uuid

from httpx import AsyncClient

from tests.test_hrms_ops_api import (  # noqa: F401  (fixtures)
    BASE,
    client,
    create_project,
)


async def shift(client: AsyncClient, name: str = "Night") -> str:
    response = await client.post(
        f"{BASE}/shifts",
        json={"name": name, "start_time": "20:00", "end_time": "05:00", "break_minutes": 30},
    )
    assert response.status_code == 201, response.text
    shift_id: str = response.json()["id"]
    return shift_id


async def test_shifts_and_rosters_refuse_what_cannot_be(client: AsyncClient) -> None:
    project = await create_project(client)
    night = await shift(client)
    duplicate = await client.post(
        f"{BASE}/shifts",
        json={"name": "Night", "start_time": "21:00", "end_time": "06:00", "break_minutes": 30},
    )
    assert duplicate.status_code == 409
    missing = await client.patch(f"{BASE}/shifts/{uuid.uuid4()}", json={"break_minutes": 45})
    assert missing.status_code == 404
    longer = await client.patch(f"{BASE}/shifts/{night}", json={"break_minutes": 45})
    assert longer.status_code == 200
    assert longer.json()["break_minutes"] == 45

    roster = {
        "project_id": project["id"],
        "shift_id": str(uuid.uuid4()),
        "employee_code": "EMP-501",
        "employee_name": "Meena Iyer",
        "start_date": "2026-12-01",
        "end_date": "2026-12-10",
    }
    unknown_shift = await client.post(f"{BASE}/rosters", json=roster)
    assert unknown_shift.status_code == 404

    retired = await client.patch(f"{BASE}/shifts/{night}", json={"status": "inactive"})
    assert retired.status_code == 200
    inactive = await client.post(f"{BASE}/rosters", json={**roster, "shift_id": night})
    assert inactive.status_code == 422

    day = await shift(client, "Morning")
    created = await client.post(f"{BASE}/rosters", json={**roster, "shift_id": day})
    assert created.status_code == 201, created.text
    roster_id = created.json()["id"]
    done = await client.patch(f"{BASE}/rosters/{roster_id}", json={"status": "completed"})
    assert done.status_code == 200
    reopened = await client.patch(f"{BASE}/rosters/{roster_id}", json={"status": "active"})
    assert reopened.status_code == 422
    unknown = await client.patch(f"{BASE}/rosters/{uuid.uuid4()}", json={"status": "active"})
    assert unknown.status_code == 404


async def test_leave_is_reviewed_once(client: AsyncClient) -> None:
    policy = await client.post(
        f"{BASE}/leave/policies",
        json={"name": "Casual", "code": "CL", "annual_quota_days": "12.0", "is_paid": True},
    )
    assert policy.status_code == 201, policy.text
    again = await client.post(
        f"{BASE}/leave/policies",
        json={"name": "Casual", "code": "CL2", "annual_quota_days": "6.0", "is_paid": True},
    )
    assert again.status_code == 409

    body = {
        "policy_id": str(uuid.uuid4()),
        "employee_code": "EMP-601",
        "employee_name": "Kavya S",
        "start_date": "2026-12-14",
        "end_date": "2026-12-15",
        "reason": "Wedding",
    }
    unknown_policy = await client.post(f"{BASE}/leave/requests", json=body)
    assert unknown_policy.status_code == 404
    request = await client.post(
        f"{BASE}/leave/requests", json={**body, "policy_id": policy.json()["id"]}
    )
    assert request.status_code == 201, request.text
    request_id = request.json()["id"]
    approved = await client.patch(
        f"{BASE}/leave/requests/{request_id}", json={"status": "approved"}
    )
    assert approved.status_code == 200
    twice = await client.patch(f"{BASE}/leave/requests/{request_id}", json={"status": "rejected"})
    assert twice.status_code == 422
    unknown = await client.patch(
        f"{BASE}/leave/requests/{uuid.uuid4()}", json={"status": "approved"}
    )
    assert unknown.status_code == 404


async def test_an_approved_timesheet_is_final(client: AsyncClient) -> None:
    project = await create_project(client)
    sheet = await client.post(
        f"{BASE}/timesheets",
        json={
            "project_id": project["id"],
            "employee_code": "EMP-701",
            "employee_name": "Rahul P",
            "work_date": "2026-12-02",
            "task_category": "Shuttering",
            "regular_hours": "8.00",
            "submit": True,
        },
    )
    assert sheet.status_code == 201, sheet.text
    sheet_id = sheet.json()["id"]
    approved = await client.patch(f"{BASE}/timesheets/{sheet_id}", json={"status": "approved"})
    assert approved.status_code == 200
    changed = await client.patch(f"{BASE}/timesheets/{sheet_id}", json={"status": "rejected"})
    assert changed.status_code == 422
    unknown = await client.patch(f"{BASE}/timesheets/{uuid.uuid4()}", json={"status": "approved"})
    assert unknown.status_code == 404


async def test_a_pay_run_moves_from_approved_to_paid_and_then_stops(client: AsyncClient) -> None:
    runs = f"{BASE}/payroll/runs"
    nobody = await client.post(runs, json={"pay_month": "2026-11-01"})
    assert nobody.status_code == 422

    structure = {
        "employee_code": "EMP-801",
        "employee_name": "Leela M",
        "basic_pay": "25000.00",
        "allowances": "2000.00",
        "deductions": "500.00",
        "overtime_hourly_rate": "150.00",
        "effective_from": "2026-11-01",
    }
    first = await client.post(f"{BASE}/payroll/structures", json=structure)
    assert first.status_code == 201, first.text
    # The same employee again updates their structure in place.
    raised = await client.post(
        f"{BASE}/payroll/structures", json={**structure, "basic_pay": "27000.00"}
    )
    assert raised.status_code in (200, 201), raised.text
    assert raised.json()["id"] == first.json()["id"]

    run = await client.post(runs, json={"pay_month": "2026-11-01"})
    assert run.status_code == 201, run.text
    run_id = run.json()["id"]
    duplicate = await client.post(runs, json={"pay_month": "2026-11-01"})
    assert duplicate.status_code == 409

    early = await client.patch(f"{runs}/{run_id}", json={"status": "paid"})
    assert early.status_code == 422
    approved = await client.patch(f"{runs}/{run_id}", json={"status": "approved"})
    assert approved.status_code == 200
    paid = await client.patch(f"{runs}/{run_id}", json={"status": "paid"})
    assert paid.status_code == 200
    after = await client.patch(f"{runs}/{run_id}", json={"status": "approved"})
    assert after.status_code == 422

    slips = await client.get(f"{runs}/{run_id}/payslips")
    assert slips.status_code == 200
    assert slips.json()["total"] == 1
    missing_run = await client.get(f"{runs}/{uuid.uuid4()}/payslips")
    assert missing_run.status_code == 404
    missing_patch = await client.patch(f"{runs}/{uuid.uuid4()}", json={"status": "approved"})
    assert missing_patch.status_code == 404
