"""Attendance corrections end to end: a contractor disputes a worker's day, an employee asks for a
regularisation of their own, and HR approves or rejects each from the corrections queue."""

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tenancy import bind_tenant, clear_bindings
from app.modules.auth.models import ModuleMembership, ModuleRole, User
from app.modules.auth.service import IdentityService
from app.modules.hrms.models import AttendanceRecord, Employee
from app.modules.hrms.site_models import WorkerAttendanceChange
from app.modules.hrms.workforce_models import ContractorUser
from tests.conftest import AppRole
from tests.hrms_support import (
    BASE,
    SITE,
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

CONTRACTOR = f"{BASE}/contractor"
CORRECTIONS = f"{BASE}/corrections"
ME = f"{BASE}/me"


@pytest.fixture(params=["superuser", "restricted"])
async def client(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    identity: IdentityService,
) -> AsyncClient:
    return await make_client(request.param, client, session, app_role, identity)


def at(day: date, hour: int) -> str:
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC).isoformat()


async def switch_to(client: AsyncClient, email: str) -> dict[str, str]:
    """Sign the client in as ``email``; returns the headers to switch back with."""
    before = dict(client.headers)
    client.headers.clear()
    client.headers.update(await sign_in(client, email))
    return before


def back_to(client: AsyncClient, headers: dict[str, str]) -> None:
    client.headers.clear()
    client.headers.update(headers)


async def link_contractor(client: AsyncClient, session: AsyncSession, contractor_id: str) -> None:
    session.add(
        ContractorUser(
            contractor_id=uuid.UUID(contractor_id),
            account_id=client.contractor_account_id,  # type: ignore[attr-defined]
            organization_id=client.acme_id,  # type: ignore[attr-defined]
        )
    )
    await session.commit()


async def submitted_day(client: AsyncClient, world: World, day: date) -> dict[str, Any]:
    """Record the worker's day and submit its muster roll, so the contractor can see and dispute it."""
    await post(
        client,
        f"{SITE}/attendance",
        {
            "worker_id": world.worker["id"],
            "work_date": day.isoformat(),
            "shift_id": world.shift["id"],
            "status": "present",
            "overtime_hours": "0",
        },
    )
    roll: dict[str, Any] = await post(
        client,
        f"{SITE}/muster-rolls/generate",
        {
            "work_order_id": world.work_order["id"],
            "work_date": day.isoformat(),
            "shift_id": world.shift["id"],
        },
    )
    await post(client, f"{SITE}/muster-rolls/{roll['id']}/submit", {}, 200)
    return roll


async def worker_world(client: AsyncClient) -> World:
    world = await build_world(client, allocate=False)
    await allocate_to(client, world, await make_site(client, world))
    return world


async def contractor_attendance(client: AsyncClient) -> list[dict[str, Any]]:
    response = await client.get(f"{CONTRACTOR}/attendance")
    assert response.status_code == 200, response.text
    items: list[dict[str, Any]] = response.json()["items"]
    return items


async def test_a_login_not_linked_to_a_contractor_is_refused(client: AsyncClient) -> None:
    admin = await switch_to(client, "contractor@acme.test")
    for path in ("dashboard", "profile", "trades", "workers", "attendance", "disputes"):
        response = await client.get(f"{CONTRACTOR}/{path}")
        assert response.status_code == 403, (path, response.text)
    back_to(client, admin)


async def test_a_contractor_disputes_a_day_and_hr_approves_it(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await worker_world(client)
    await submitted_day(client, world, WORK_DAY)
    await link_contractor(client, session, world.contractor["id"])

    admin = await switch_to(client, "contractor@acme.test")
    dashboard = (await client.get(f"{CONTRACTOR}/dashboard")).json()
    assert dashboard["workers"] == 1
    assert dashboard["active_workers"] == 1
    assert dashboard["deployed_workers"] == 1
    assert dashboard["projects"] == 1
    days = await contractor_attendance(client)
    assert len(days) == 1
    assert days[0]["regular_hours"] == "8.00"
    assert days[0]["state"] == "submitted"
    attendance_id = days[0]["id"]

    body = {
        "target_attendance_id": attendance_id,
        "proposed_changes": {"check_in_at": at(WORK_DAY, 7), "check_out_at": at(WORK_DAY, 18)},
        "reason": "The gang started an hour early to pour the slab.",
    }
    dispute = await post(client, f"{CONTRACTOR}/disputes", body)
    assert dispute["status"] == "pending"
    # One open dispute per day.
    await post(client, f"{CONTRACTOR}/disputes", body, 409)
    # Only a day of their own workers, and only once it has been submitted.
    await post(
        client, f"{CONTRACTOR}/disputes", {**body, "target_attendance_id": str(uuid.uuid4())}, 404
    )
    listed = (await client.get(f"{CONTRACTOR}/disputes")).json()
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == dispute["id"]
    back_to(client, admin)

    queue = (await client.get(CORRECTIONS, params={"correction_status": "pending"})).json()
    assert queue["total"] == 1
    item = queue["items"][0]
    assert item["subject_kind"] == "worker"
    assert item["raised_as"] == "contractor_dispute"
    assert item["subject_name"] == world.worker["full_name"]

    decided = await post(
        client,
        f"{CORRECTIONS}/{dispute['id']}/decision",
        {"approve": True, "note": "Checked."},
        200,
    )
    assert decided["status"] == "approved"
    assert decided["current_check_in_at"].startswith(f"{WORK_DAY.isoformat()}T07:00")
    # Decided once.
    await post(client, f"{CORRECTIONS}/{dispute['id']}/decision", {"approve": True}, 409)
    await post(client, f"{CORRECTIONS}/{uuid.uuid4()}/decision", {"approve": True}, 404)

    await bind_tenant(session, client.acme_id)  # type: ignore[attr-defined]
    history = (
        await session.scalars(
            select(WorkerAttendanceChange).where(
                WorkerAttendanceChange.attendance_id == uuid.UUID(attendance_id)
            )
        )
    ).all()
    await clear_bindings(session)
    assert {change.field for change in history} == {"check_in_at", "check_out_at"}
    assert all(str(change.correction_request_id) == dispute["id"] for change in history)


async def test_hr_rejects_a_dispute_with_a_reason_and_nothing_changes(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await worker_world(client)
    await submitted_day(client, world, WORK_DAY)
    await link_contractor(client, session, world.contractor["id"])
    admin = await switch_to(client, "contractor@acme.test")
    attendance = (await contractor_attendance(client))[0]
    dispute = await post(
        client,
        f"{CONTRACTOR}/disputes",
        {
            "target_attendance_id": attendance["id"],
            "proposed_changes": {"check_out_at": at(WORK_DAY, 20)},
            "reason": "Overtime was not counted.",
        },
    )
    back_to(client, admin)
    before = (await client.get(CORRECTIONS)).json()["items"][0]["current_check_out_at"]

    # A rejection must say why.
    await post(client, f"{CORRECTIONS}/{dispute['id']}/decision", {"approve": False}, 422)
    rejected = await post(
        client,
        f"{CORRECTIONS}/{dispute['id']}/decision",
        {"approve": False, "note": "No overtime was approved for that day."},
        200,
    )
    assert rejected["status"] == "rejected"
    assert rejected["decision_note"] == "No overtime was approved for that day."
    assert rejected["current_check_out_at"] == before
    assert (await client.get(CORRECTIONS, params={"correction_status": "rejected"})).json()[
        "total"
    ] == 1


async def test_a_locked_day_is_never_changed_by_a_correction(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await worker_world(client)
    await lock_day(client, world, WORK_DAY)
    await link_contractor(client, session, world.contractor["id"])
    admin = await switch_to(client, "contractor@acme.test")
    attendance = (await contractor_attendance(client))[0]
    assert attendance["state"] == "locked"
    dispute = await post(
        client,
        f"{CONTRACTOR}/disputes",
        {
            "target_attendance_id": attendance["id"],
            "proposed_changes": {"check_in_at": at(WORK_DAY, 6)},
            "reason": "Wrong start time.",
        },
    )
    back_to(client, admin)
    await post(client, f"{CORRECTIONS}/{dispute['id']}/decision", {"approve": True}, 409)


async def test_a_correction_cannot_end_a_day_before_it_starts(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await worker_world(client)
    await submitted_day(client, world, WORK_DAY)
    await link_contractor(client, session, world.contractor["id"])
    admin = await switch_to(client, "contractor@acme.test")
    attendance = (await contractor_attendance(client))[0]
    dispute = await post(
        client,
        f"{CONTRACTOR}/disputes",
        {
            "target_attendance_id": attendance["id"],
            "proposed_changes": {"check_in_at": at(WORK_DAY, 18), "check_out_at": at(WORK_DAY, 9)},
            "reason": "Swapped times.",
        },
    )
    back_to(client, admin)
    await post(client, f"{CORRECTIONS}/{dispute['id']}/decision", {"approve": True}, 422)


async def test_a_contractor_keeps_its_profile_and_registers_workers(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await worker_world(client)
    await link_contractor(client, session, world.contractor["id"])
    admin = await switch_to(client, "contractor@acme.test")

    profiles = (await client.get(f"{CONTRACTOR}/profile")).json()
    assert [p["name"] for p in profiles] == ["Apex Masonry"]
    updated = (
        await client.patch(
            f"{CONTRACTOR}/profile",
            json={
                "contractor_id": world.contractor["id"],
                "contact_person": "Suresh",
                "phone": "9000000001",
            },
        )
    ).json()
    assert updated["contact_person"] == "Suresh"
    assert updated["phone"] == "9000000001"
    missing = await client.patch(
        f"{CONTRACTOR}/profile", json={"contractor_id": str(uuid.uuid4()), "phone": "9000000009"}
    )
    assert missing.status_code == 404
    trades_response = await client.get(f"{CONTRACTOR}/trades")
    assert trades_response.status_code == 200, trades_response.text
    trades = trades_response.json()
    assert [t["name"] for t in trades] == ["Mason"]

    worker = await post(
        client,
        f"{CONTRACTOR}/workers",
        {
            "contractor_id": world.contractor["id"],
            "full_name": "Kiran Das",
            "trade_id": world.trade["id"],
            "skill_level": "skilled",
            "mobile": "9000000002",
            "experience_years": 3,
        },
    )
    assert worker["status"] == "pending_verification"
    assert worker["trade_name"] == "Mason"
    await post(
        client,
        f"{CONTRACTOR}/workers",
        {
            "contractor_id": str(uuid.uuid4()),
            "full_name": "X",
            "trade_id": world.trade["id"],
            "skill_level": "skilled",
        },
        404,
    )
    await post(
        client,
        f"{CONTRACTOR}/workers",
        {
            "contractor_id": world.contractor["id"],
            "full_name": "Y",
            "trade_id": str(uuid.uuid4()),
            "skill_level": "skilled",
        },
        404,
    )
    edited = await client.patch(
        f"{CONTRACTOR}/workers/{worker['id']}", json={"full_name": "Kiran Kumar Das"}
    )
    assert edited.status_code == 200
    assert edited.json()["full_name"] == "Kiran Kumar Das"
    retraded = await client.patch(
        f"{CONTRACTOR}/workers/{worker['id']}", json={"trade_id": world.trade["id"]}
    )
    assert retraded.status_code == 200
    assert retraded.json()["trade_name"] == "Mason"
    bad_trade = await client.patch(
        f"{CONTRACTOR}/workers/{worker['id']}", json={"trade_id": str(uuid.uuid4())}
    )
    assert bad_trade.status_code == 404
    unknown = await client.patch(f"{CONTRACTOR}/workers/{uuid.uuid4()}", json={"full_name": "Z"})
    assert unknown.status_code == 404
    # A verified worker is HR's record now: the contractor can no longer edit it.
    verified = await client.patch(
        f"{CONTRACTOR}/workers/{world.worker['id']}", json={"full_name": "Changed"}
    )
    assert verified.status_code == 409

    listed_response = await client.get(f"{CONTRACTOR}/workers")
    assert listed_response.status_code == 200, listed_response.text
    listed = listed_response.json()
    assert listed["total"] == 2
    one = (
        await client.get(f"{CONTRACTOR}/workers", params={"contractor_id": world.contractor["id"]})
    ).json()
    assert one["total"] == 2
    other = await client.get(f"{CONTRACTOR}/workers", params={"contractor_id": str(uuid.uuid4())})
    assert other.status_code == 404
    back_to(client, admin)


async def make_employee(
    client: AsyncClient, session: AsyncSession, email: str = "viewer@acme.test"
) -> tuple[Employee, AttendanceRecord]:
    """Link ``email`` to an employee record with the HRMS Employee role and one day at work."""
    org = client.acme_id  # type: ignore[attr-defined]
    await bind_tenant(session, org)
    user = await session.scalar(select(User).where(User.email == email))
    assert user is not None
    role = await session.scalar(
        select(ModuleRole).where(
            ModuleRole.organization_id == org,
            ModuleRole.module_id == "hrms",
            ModuleRole.key == "employee",
        )
    )
    assert role is not None
    membership = await session.scalar(
        select(ModuleMembership).where(
            ModuleMembership.account_id == user.account_id,
            ModuleMembership.organization_id == org,
            ModuleMembership.module_id == "hrms",
        )
    )
    if membership is None:
        session.add(
            ModuleMembership(
                account_id=user.account_id,
                organization_id=org,
                module_id="hrms",
                role_id=role.id,
                status="active",
            )
        )
    else:
        membership.role_id = role.id
    employee = Employee(
        organization_id=org,
        employee_code=f"EMP-T{uuid.uuid4().hex[:4].upper()}",
        user_id=user.id,
        full_name="Asha Rao",
        email=email,
        joined_on=WORK_DAY - timedelta(days=60),
    )
    session.add(employee)
    await session.flush()
    record = AttendanceRecord(
        organization_id=org,
        employee_id=employee.id,
        work_date=WORK_DAY,
        check_in_at=datetime(WORK_DAY.year, WORK_DAY.month, WORK_DAY.day, 10, tzinfo=UTC),
        check_out_at=datetime(WORK_DAY.year, WORK_DAY.month, WORK_DAY.day, 17, tzinfo=UTC),
        source="manual",
    )
    session.add(record)
    await session.commit()
    await clear_bindings(session)
    return employee, record


async def test_an_employee_asks_for_a_regularisation_and_hr_approves_it(
    client: AsyncClient, session: AsyncSession
) -> None:
    employee, record = await make_employee(client, session)
    admin = await switch_to(client, "viewer@acme.test")

    profile = (await client.get(f"{ME}/profile")).json()
    assert profile["employee_code"] == employee.employee_code
    assert (await client.get(f"{ME}/leave")).status_code == 200
    payslips = (await client.get(f"{ME}/payslips")).json()
    assert payslips["total"] == 0

    body = {
        "target_record_id": str(record.id),
        "proposed_changes": {"check_in_at": at(WORK_DAY, 9)},
        "reason": "Forgot to scan in at the gate.",
    }
    asked = await post(client, f"{ME}/regularisation", body)
    assert asked["status"] == "pending"
    await post(client, f"{ME}/regularisation", body, 409)
    await post(client, f"{ME}/regularisation", {**body, "target_record_id": str(uuid.uuid4())}, 404)
    # Times without a timezone are refused.
    naive = {**body, "proposed_changes": {"check_in_at": "2026-01-01T09:00:00"}}
    await post(client, f"{ME}/regularisation", naive, 422)
    mine = (await client.get(f"{ME}/regularisation")).json()
    assert mine["total"] == 1
    assert mine["items"][0]["id"] == asked["id"]
    back_to(client, admin)

    queue = (await client.get(CORRECTIONS)).json()
    item = next(i for i in queue["items"] if i["id"] == asked["id"])
    assert item["subject_kind"] == "employee"
    assert item["subject_code"] == employee.employee_code
    decided = await post(client, f"{CORRECTIONS}/{asked['id']}/decision", {"approve": True}, 200)
    assert decided["status"] == "approved"
    assert decided["current_check_in_at"].startswith(f"{WORK_DAY.isoformat()}T09:00")


async def test_a_regularisation_that_overlaps_another_day_is_refused(
    client: AsyncClient, session: AsyncSession
) -> None:
    employee, record = await make_employee(client, session)
    org = client.acme_id  # type: ignore[attr-defined]
    await bind_tenant(session, org)
    session.add(
        AttendanceRecord(
            organization_id=org,
            employee_id=employee.id,
            work_date=WORK_DAY,
            check_in_at=datetime(WORK_DAY.year, WORK_DAY.month, WORK_DAY.day, 18, tzinfo=UTC),
            check_out_at=datetime(WORK_DAY.year, WORK_DAY.month, WORK_DAY.day, 20, tzinfo=UTC),
            source="manual",
        )
    )
    await session.commit()
    await clear_bindings(session)
    admin = await switch_to(client, "viewer@acme.test")
    asked = await post(
        client,
        f"{ME}/regularisation",
        {
            "target_record_id": str(record.id),
            "proposed_changes": {"check_out_at": at(WORK_DAY, 19)},
            "reason": "Stayed late.",
        },
    )
    back_to(client, admin)
    await post(client, f"{CORRECTIONS}/{asked['id']}/decision", {"approve": True}, 409)

    admin = await switch_to(client, "viewer@acme.test")
    backwards = await post(
        client,
        f"{ME}/regularisation",
        {
            "target_record_id": str(record.id),
            "proposed_changes": {"check_out_at": at(WORK_DAY, 8)},
            "reason": "Typo.",
        },
        409,
    )
    assert backwards["error"]["code"] == "conflict"
    back_to(client, admin)


async def test_a_login_without_an_employee_record_gets_a_clear_answer(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_employee(client, session)
    # A second login with the Employee role but no employee record of its own.
    org = client.acme_id  # type: ignore[attr-defined]
    await bind_tenant(session, org)
    user = await session.scalar(select(User).where(User.email == "manager@acme.test"))
    assert user is not None
    role = await session.scalar(
        select(ModuleRole).where(
            ModuleRole.organization_id == org,
            ModuleRole.module_id == "hrms",
            ModuleRole.key == "employee",
        )
    )
    assert role is not None
    membership = await session.scalar(
        select(ModuleMembership).where(
            ModuleMembership.account_id == user.account_id,
            ModuleMembership.module_id == "hrms",
        )
    )
    assert membership is not None
    membership.role_id = role.id
    await session.commit()
    await clear_bindings(session)

    admin = await switch_to(client, "manager@acme.test")
    for path in ("profile", "leave", "payslips"):
        response = await client.get(f"{ME}/{path}")
        assert response.status_code == 404, (path, response.text)
    response = await client.post(
        f"{ME}/regularisation",
        json={
            "target_record_id": str(uuid.uuid4()),
            "proposed_changes": {"check_in_at": at(WORK_DAY, 9)},
            "reason": "Missing scan.",
        },
    )
    assert response.status_code == 404
    back_to(client, admin)
