# ruff: noqa: PT018  (compound asserts, as in the finance tests)
"""HRMS, the first six areas: dashboard, employees, departments, recruitment, attendance (QR and
GPS) and biometrics.

The API tests run as the superuser and as a plain role, where row level security really applies.
"""

import uuid
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tenancy import clear_bindings
from app.modules.auth.models import ModuleMembership, ModuleRole, ModuleRolePermission, User
from app.modules.hrms.attendance import WORK_TZ, distance_m, summarise
from app.modules.hrms.schemas import DailyRow
from tests import test_inventory_api as inv
from tests.conftest import AppRole

world = inv.world
ADMIN, PM, SALES, VIEWER, BETA = inv.ADMIN, inv.PM, inv.SALES, inv.VIEWER, inv.BETA
call, ok = inv.call, inv.ok

SITE_LAT, SITE_LON = "12.971600", "77.594600"


@pytest.fixture(params=["superuser", "restricted"])
async def api(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    world: None,
) -> AsyncClient:
    """Grant HRMS module roles explicitly; organization roles do not grant HRMS access."""
    inv._TOKENS.clear()
    for email, role_key, permissions in (
        (PM, "hr_manager", None),
        (VIEWER, None, ("hrms:view",)),
    ):
        person = await session.scalar(select(User).where(User.email == email))
        assert person is not None
        if role_key:
            module_role = await session.scalar(
                select(ModuleRole).where(
                    ModuleRole.organization_id == person.organization_id,
                    ModuleRole.module_id == "hrms",
                    ModuleRole.key == role_key,
                )
            )
            assert module_role is not None
        else:
            module_role = ModuleRole(
                organization_id=person.organization_id,
                module_id="hrms",
                name="Test HRMS viewer",
                description="Read-only HRMS test role",
            )
            session.add(module_role)
            await session.flush()
            session.add_all(
                ModuleRolePermission(role_id=module_role.id, permission=permission)
                for permission in permissions or ()
            )
        session.add(
            ModuleMembership(
                account_id=person.account_id,
                organization_id=person.organization_id,
                module_id="hrms",
                role_id=module_role.id,
                status="active",
            )
        )
    await session.flush()
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    return client


def yesterday() -> Any:
    return datetime.now(WORK_TZ).date() - timedelta(days=1)


def at(day: Any, hour: int, minute: int = 0) -> str:
    return datetime.combine(day, time(hour, minute), tzinfo=WORK_TZ).isoformat()


async def department(
    api: AsyncClient, name: str = "Engineering", who: str = ADMIN, **extra: Any
) -> Any:
    return await ok(
        await call(api, "POST", "/hrms/departments", who, json={"name": name, **extra}), 201
    )


async def employee(api: AsyncClient, name: str = "Asha Rao", who: str = ADMIN, **extra: Any) -> Any:
    body = {"full_name": name, "joined_on": str(yesterday() - timedelta(days=30)), **extra}
    return await ok(await call(api, "POST", "/hrms/employees", who, json=body), 201)


async def a_site(api: AsyncClient, who: str = ADMIN, radius: int = 100) -> Any:
    project = await ok(
        await call(api, "POST", "/projects", who, json={"code": "cedar", "name": "Cedar"}), 201
    )
    return await ok(
        await call(
            api,
            "POST",
            "/hrms/work-sites",
            who,
            json={
                "project_id": project["id"],
                "name": "Main gate",
                "latitude": SITE_LAT,
                "longitude": SITE_LON,
                "radius_m": radius,
            },
        ),
        201,
    )


async def a_project(api: AsyncClient, name: str, who: str = ADMIN) -> Any:
    code = name.lower().replace(" ", "-")
    return await ok(
        await call(api, "POST", "/projects", who, json={"code": code, "name": name}), 201
    )


async def user_id(api: AsyncClient, email: str) -> str:
    return str((await ok(await call(api, "GET", "/auth/me", email)))["id"])


# --- pure rules -----------------------------------------------------------------------------


def test_distance_between_two_points_is_in_metres() -> None:
    assert distance_m(12.9716, 77.5946, 12.9716, 77.5946) == 0
    one_degree = distance_m(0.0, 0.0, 1.0, 0.0)
    assert 111_000 < one_degree < 111_400  # a degree of latitude
    assert 90 < distance_m(12.9716, 77.5946, 12.9716, 77.5955) < 110  # about 100 m east


def test_a_day_is_summarised_by_how_people_were_marked() -> None:
    def row(status: str, hours: str | None) -> DailyRow:
        return DailyRow(
            employee_id="00000000-0000-0000-0000-000000000001",
            employee_code="EMP-0001",
            full_name="X",
            designation=None,
            department_name=None,
            status=status,
            record_id=None,
            work_site_name=None,
            check_in_at=None,
            check_out_at=None,
            hours=Decimal(hours) if hours else None,
            source=None,
            corrected=False,
        )

    summary = summarise(
        [row("present", "8.00"), row("present", "4.50"), row("working", None), row("absent", None)]
    )
    assert (summary.total, summary.present, summary.working, summary.absent) == (4, 2, 1, 1)
    assert summary.total_hours == Decimal("12.50")


# --- access ---------------------------------------------------------------------------------


async def test_only_people_with_the_permission_may_read_or_change(api: AsyncClient) -> None:
    await department(api)
    await ok(await call(api, "GET", "/hrms/departments", VIEWER))  # hrms:view
    assert (
        await call(api, "POST", "/hrms/departments", VIEWER, json={"name": "X"})
    ).status_code == 403
    assert (await call(api, "GET", "/hrms/departments", SALES)).status_code == 403  # no hrms at all
    assert (await call(api, "GET", "/hrms/dashboard", SALES)).status_code == 403
    assert (await call(api, "GET", "/hrms/departments", None)).status_code == 401
    await department(api, "Finance", PM)  # the Project manager role holds all of HRMS


async def test_another_organization_sees_nothing(api: AsyncClient) -> None:
    dept = await department(api)
    emp = await employee(api, department_id=dept["id"])
    assert (await ok(await call(api, "GET", "/hrms/employees", BETA)))["total"] == 0
    assert (await ok(await call(api, "GET", "/hrms/departments", BETA))) == []
    assert (await call(api, "GET", f"/hrms/employees/{emp['id']}", BETA)).status_code == 404
    assert (
        await call(api, "PATCH", f"/hrms/departments/{dept['id']}", BETA, json={"name": "Mine"})
    ).status_code == 404
    # Nor can it put its people under our department.
    other = await call(api, "POST", "/hrms/employees", BETA, json={
        "full_name": "Intruder", "joined_on": "2026-01-01", "department_id": dept["id"],
    })  # fmt: skip
    assert other.status_code == 422


# --- departments ----------------------------------------------------------------------------


async def test_departments_are_named_once_and_never_loop(api: AsyncClient) -> None:
    eng = await department(api, "Engineering", code="ENG")
    assert (
        await call(api, "POST", "/hrms/departments", ADMIN, json={"name": "engineering"})
    ).status_code == 409
    ops = await department(api, "Site Ops", parent_id=eng["id"])
    assert ops["parent_name"] == "Engineering"
    loop = await call(
        api, "PATCH", f"/hrms/departments/{eng['id']}", ADMIN, json={"parent_id": ops["id"]}
    )
    assert loop.status_code == 422 and "sub-departments" in loop.text
    itself = await call(
        api, "PATCH", f"/hrms/departments/{eng['id']}", ADMIN, json={"parent_id": eng["id"]}
    )
    assert itself.status_code == 422
    renamed = await ok(
        await call(
            api,
            "PATCH",
            f"/hrms/departments/{ops['id']}",
            ADMIN,
            json={"name": "Operations", "parent_id": None},
        )
    )
    assert renamed["name"] == "Operations" and renamed["parent_id"] is None


async def test_a_department_with_people_cannot_be_closed(api: AsyncClient) -> None:
    dept = await department(api)
    emp = await employee(api, department_id=dept["id"])
    shown = (await ok(await call(api, "GET", "/hrms/departments", ADMIN)))[0]
    assert shown["headcount"] == 1
    blocked = await call(
        api, "PATCH", f"/hrms/departments/{dept['id']}", ADMIN, json={"is_active": False}
    )
    assert blocked.status_code == 409 and "people" in blocked.text
    await ok(
        await call(
            api, "POST", f"/hrms/employees/{emp['id']}/status", ADMIN, json={"status": "exited"}
        )
    )
    closed = await ok(
        await call(
            api, "PATCH", f"/hrms/departments/{dept['id']}", ADMIN, json={"is_active": False}
        )
    )
    assert closed["is_active"] is False
    assert await ok(await call(api, "GET", "/hrms/departments", ADMIN)) == []  # hidden by default
    assert (
        len(await ok(await call(api, "GET", "/hrms/departments?include_inactive=true", ADMIN))) == 1
    )


async def test_department_delete_requires_no_mapped_employees(api: AsyncClient) -> None:
    dept = await department(api, "Support Team")
    emp = await employee(api, department_id=dept["id"])

    assert (await call(api, "DELETE", f"/hrms/departments/{dept['id']}", VIEWER)).status_code == 403
    assert (await call(api, "DELETE", f"/hrms/departments/{dept['id']}", BETA)).status_code == 404

    blocked = await call(api, "DELETE", f"/hrms/departments/{dept['id']}", ADMIN)
    assert blocked.status_code == 409 and "mapped" in blocked.text

    # Exited employee still mapped to department must still block delete cleanly
    await ok(
        await call(
            api, "POST", f"/hrms/employees/{emp['id']}/status", ADMIN, json={"status": "exited"}
        )
    )
    still_blocked = await call(api, "DELETE", f"/hrms/departments/{dept['id']}", ADMIN)
    assert still_blocked.status_code == 409 and "mapped" in still_blocked.text

    # Once employee is unassigned from the department, deletion succeeds cleanly
    await ok(
        await call(
            api, "PATCH", f"/hrms/employees/{emp['id']}", ADMIN, json={"department_id": None}
        )
    )
    deleted = await call(api, "DELETE", f"/hrms/departments/{dept['id']}", ADMIN)
    assert deleted.status_code == 204
    assert await ok(await call(api, "GET", "/hrms/departments?include_inactive=true", ADMIN)) == []
    assert (await call(api, "DELETE", f"/hrms/departments/{dept['id']}", ADMIN)).status_code == 404


# --- employees ------------------------------------------------------------------------------


async def test_an_employee_can_work_in_the_office_on_site_or_both(api: AsyncClient) -> None:
    meera = await employee(api, "Meera Nair", worker_kind="both")
    assert meera["worker_kind"] == "both"
    await employee(api, "Ravi Kumar", worker_kind="site")

    both = await ok(await call(api, "GET", "/hrms/employees?worker_kind=both", ADMIN))
    assert [e["full_name"] for e in both["items"]] == ["Meera Nair"]
    site = await ok(await call(api, "GET", "/hrms/employees?worker_kind=site", ADMIN))
    assert [e["full_name"] for e in site["items"]] == ["Ravi Kumar"]

    changed = await ok(
        await call(
            api, "PATCH", f"/hrms/employees/{meera['id']}", ADMIN, json={"worker_kind": "office"}
        )
    )
    assert changed["worker_kind"] == "office"
    unknown = await call(api, "GET", "/hrms/employees?worker_kind=remote", ADMIN)
    assert unknown.status_code == 422


async def test_an_employee_can_work_on_several_projects(api: AsyncClient) -> None:
    cedar = await a_project(api, "Cedar")
    maple = await a_project(api, "Maple")
    meera = await employee(api, "Meera Nair", project_ids=[maple["id"], cedar["id"], cedar["id"]])
    assert [p["name"] for p in meera["projects"]] == ["Cedar", "Maple"]  # by name, no repeats
    ravi = await employee(api, "Ravi Kumar", project_ids=[maple["id"]])
    await employee(api, "Asha Rao")
    assert (await employee(api, "Nobody"))["projects"] == []

    on_cedar = await ok(await call(api, "GET", f"/hrms/employees?project_id={cedar['id']}", ADMIN))
    assert [e["full_name"] for e in on_cedar["items"]] == ["Meera Nair"]
    on_maple = await ok(await call(api, "GET", f"/hrms/employees?project_id={maple['id']}", ADMIN))
    assert sorted(e["full_name"] for e in on_maple["items"]) == ["Meera Nair", "Ravi Kumar"]
    listed = await ok(await call(api, "GET", "/hrms/employees?q=meera", ADMIN))
    assert [p["name"] for p in listed["items"][0]["projects"]] == ["Cedar", "Maple"]

    fewer = await ok(
        await call(
            api,
            "PATCH",
            f"/hrms/employees/{meera['id']}",
            ADMIN,
            json={"project_ids": [cedar["id"]]},
        )
    )
    assert [p["name"] for p in fewer["projects"]] == ["Cedar"]
    untouched = await ok(
        await call(
            api, "PATCH", f"/hrms/employees/{meera['id']}", ADMIN, json={"designation": "QA"}
        )
    )
    assert [p["name"] for p in untouched["projects"]] == ["Cedar"]  # not sent, not changed
    cleared = await ok(
        await call(api, "PATCH", f"/hrms/employees/{ravi['id']}", ADMIN, json={"project_ids": []})
    )
    assert cleared["projects"] == []

    missing = await call(
        api,
        "POST",
        "/hrms/employees",
        ADMIN,
        json={
            "full_name": "X",
            "joined_on": str(yesterday()),
            "project_ids": ["00000000-0000-0000-0000-000000000001"],
        },
    )
    assert missing.status_code == 422
    # Another organization cannot put its people on our project.
    foreign = await call(
        api,
        "POST",
        "/hrms/employees",
        BETA,
        json={"full_name": "Intruder", "joined_on": "2026-01-01", "project_ids": [cedar["id"]]},
    )
    assert foreign.status_code == 422


async def test_a_position_can_be_open_for_several_projects_and_a_hire_joins_them_all(
    api: AsyncClient,
) -> None:
    cedar = await a_project(api, "Cedar")
    maple = await a_project(api, "Maple")
    dept = await department(api)
    position = await ok(
        await call(
            api,
            "POST",
            "/hrms/positions",
            ADMIN,
            json={
                "department_id": dept["id"],
                "title": "Site Engineer",
                "project_ids": [maple["id"], cedar["id"]],
            },
        ),
        201,
    )
    assert [p["name"] for p in position["projects"]] == ["Cedar", "Maple"]
    narrowed = await ok(
        await call(
            api,
            "PATCH",
            f"/hrms/positions/{position['id']}",
            ADMIN,
            json={"project_ids": [maple["id"]]},
        )
    )
    assert [p["name"] for p in narrowed["projects"]] == ["Maple"]
    widened = await ok(
        await call(
            api,
            "PATCH",
            f"/hrms/positions/{position['id']}",
            ADMIN,
            json={"project_ids": [cedar["id"], maple["id"]]},
        )
    )
    assert [p["name"] for p in widened["projects"]] == ["Cedar", "Maple"]

    candidate = await ok(
        await call(
            api,
            "POST",
            "/hrms/candidates",
            ADMIN,
            json={"position_id": position["id"], "full_name": "Ravi Kumar"},
        ),
        201,
    )
    for stage in ("screening", "interview", "offer"):
        await ok(
            await call(
                api,
                "POST",
                f"/hrms/candidates/{candidate['id']}/stage",
                ADMIN,
                json={"stage": stage},
            )
        )
    hired = await ok(
        await call(
            api,
            "POST",
            f"/hrms/candidates/{candidate['id']}/hire",
            ADMIN,
            json={"joined_on": "2026-12-10"},
        )
    )
    person = await ok(await call(api, "GET", f"/hrms/employees/{hired['employee_id']}", ADMIN))
    assert [p["name"] for p in person["projects"]] == ["Cedar", "Maple"]


async def test_employees_get_codes_and_leave_with_a_date(api: AsyncClient) -> None:
    dept = await department(api)
    asha = await employee(
        api, department_id=dept["id"], designation="Engineer", phone="+91 98765 43210"
    )
    ravi = await employee(api, "Ravi Kumar", worker_kind="site", manager_id=asha["id"])
    assert (asha["employee_code"], ravi["employee_code"]) == ("EMP-0001", "EMP-0002")
    assert ravi["manager_name"] == "Asha Rao" and ravi["worker_kind"] == "site"

    found = await ok(await call(api, "GET", "/hrms/employees?q=asha", ADMIN))
    assert [e["full_name"] for e in found["items"]] == ["Asha Rao"]
    by_dept = await ok(await call(api, "GET", f"/hrms/employees?department_id={dept['id']}", ADMIN))
    assert by_dept["total"] == 1
    assert (await ok(await call(api, "GET", "/hrms/employees", ADMIN)))["counts"] == {
        "active": 2, "on_notice": 0, "exited": 0,
    }  # fmt: skip

    await ok(
        await call(
            api, "POST", f"/hrms/employees/{ravi['id']}/status", ADMIN, json={"status": "on_notice"}
        )
    )
    left = await ok(
        await call(api, "POST", f"/hrms/employees/{ravi['id']}/status", ADMIN,
                   json={"status": "exited", "exited_on": str(yesterday())})
    )  # fmt: skip
    assert left["status"] == "exited" and left["exited_on"] == str(yesterday())
    again = await call(
        api, "POST", f"/hrms/employees/{ravi['id']}/status", ADMIN, json={"status": "exited"}
    )
    assert again.status_code == 409
    before = await call(api, "POST", f"/hrms/employees/{asha['id']}/status", ADMIN,
                        json={"status": "exited", "exited_on": "2000-01-01"})  # fmt: skip
    assert before.status_code == 422  # before the joining date
    back = await ok(
        await call(
            api, "POST", f"/hrms/employees/{ravi['id']}/status", ADMIN, json={"status": "active"}
        )
    )
    assert back["exited_on"] is None
    # An exit date goes only with 'exited'.
    stray = await call(api, "POST", f"/hrms/employees/{asha['id']}/status", ADMIN,
                       json={"status": "on_notice", "exited_on": str(yesterday())})  # fmt: skip
    assert stray.status_code == 422


async def test_an_employee_is_edited_field_by_field(api: AsyncClient) -> None:
    emp = await employee(api, designation="Engineer", email="asha@example.com")
    changed = await ok(
        await call(api, "PATCH", f"/hrms/employees/{emp['id']}", ADMIN,
                   json={"designation": None, "phone": "+91 99999 11111"})
    )  # fmt: skip
    assert changed["designation"] is None and changed["phone"] == "+91 99999 11111"
    assert changed["email"] == "asha@example.com"  # not sent, not changed
    assert (
        await call(api, "PATCH", f"/hrms/employees/{emp['id']}", ADMIN, json={"full_name": None})
    ).status_code == 422
    assert (
        await call(
            api, "PATCH", f"/hrms/employees/{emp['id']}", ADMIN, json={"manager_id": emp["id"]}
        )
    ).status_code == 422
    assert (
        await call(api, "PATCH", f"/hrms/employees/{emp['id']}", ADMIN, json={"unknown": 1})
    ).status_code == 422


async def test_reporting_lines_cannot_loop(api: AsyncClient) -> None:
    boss = await employee(api, "Boss")
    worker = await employee(api, "Worker", manager_id=boss["id"])
    loop = await call(
        api, "PATCH", f"/hrms/employees/{boss['id']}", ADMIN, json={"manager_id": worker["id"]}
    )
    assert loop.status_code == 422 and "report to each other" in loop.text


async def test_a_login_belongs_to_one_employee(api: AsyncClient) -> None:
    pm = await user_id(api, PM)
    first = await employee(api, "Linked", user_id=pm)
    assert first["has_login"] and first["user_email"] == PM
    clash = await call(api, "POST", "/hrms/employees", ADMIN, json={
        "full_name": "Other", "joined_on": "2026-01-01", "user_id": pm,
    })  # fmt: skip
    assert clash.status_code == 409
    free = await ok(await call(api, "GET", "/hrms/linkable-users", ADMIN))
    assert PM not in {u["email"] for u in free} and VIEWER in {u["email"] for u in free}
    mine = await ok(
        await call(api, "GET", f"/hrms/linkable-users?employee_id={first['id']}", ADMIN)
    )
    assert PM in {u["email"] for u in mine}  # the one being edited stays on offer


async def test_a_head_who_leaves_stops_heading_the_department(api: AsyncClient) -> None:
    head = await employee(api, "Head")
    dept = await department(api, head_id=head["id"])
    assert dept["head_name"] == "Head"
    await ok(
        await call(
            api, "POST", f"/hrms/employees/{head['id']}/status", ADMIN, json={"status": "exited"}
        )
    )
    shown = (await ok(await call(api, "GET", "/hrms/departments", ADMIN)))[0]
    assert shown["head_id"] is None


# --- recruitment ----------------------------------------------------------------------------


async def test_a_hire_makes_an_employee_and_closes_the_last_opening(api: AsyncClient) -> None:
    dept = await department(api)
    position = await ok(
        await call(api, "POST", "/hrms/positions", ADMIN,
                   json={"department_id": dept["id"], "title": "Site Engineer", "openings": 1})
    , 201)  # fmt: skip
    assert position["status"] == "open" and position["hired"] == 0
    candidate = await ok(
        await call(api, "POST", "/hrms/candidates", ADMIN,
                   json={"position_id": position["id"], "full_name": "Ravi Kumar", "email": "ravi@example.com"})
    , 201)  # fmt: skip
    assert candidate["stage"] == "applied" and candidate["position_title"] == "Site Engineer"

    early = await call(
        api,
        "POST",
        f"/hrms/candidates/{candidate['id']}/hire",
        ADMIN,
        json={"joined_on": "2026-12-10"},
    )
    assert early.status_code == 422 and "offer" in early.text
    for stage in ("screening", "interview", "offer"):
        moved = await ok(
            await call(
                api,
                "POST",
                f"/hrms/candidates/{candidate['id']}/stage",
                ADMIN,
                json={"stage": stage},
            )
        )
        assert moved["stage"] == stage
    hired = await ok(
        await call(
            api,
            "POST",
            f"/hrms/candidates/{candidate['id']}/hire",
            ADMIN,
            json={"joined_on": "2026-12-10"},
        )
    )
    assert hired["stage"] == "hired" and hired["employee_id"]
    person = await ok(await call(api, "GET", f"/hrms/employees/{hired['employee_id']}", ADMIN))
    assert person["full_name"] == "Ravi Kumar" and person["designation"] == "Site Engineer"
    assert person["department_id"] == dept["id"] and person["email"] == "ravi@example.com"

    shown = (await ok(await call(api, "GET", "/hrms/positions", ADMIN)))[0]
    assert shown["status"] == "closed" and shown["hired"] == 1 and shown["closed_on"]
    late = await call(
        api,
        "POST",
        "/hrms/candidates",
        ADMIN,
        json={"position_id": position["id"], "full_name": "Late"},
    )
    assert late.status_code == 409  # closed
    assert (
        await call(
            api,
            "POST",
            f"/hrms/candidates/{candidate['id']}/stage",
            ADMIN,
            json={"stage": "applied"},
        )
    ).status_code == 409


async def test_a_rejection_needs_a_reason_and_a_position_can_be_reopened(api: AsyncClient) -> None:
    dept = await department(api)
    position = await ok(
        await call(
            api,
            "POST",
            "/hrms/positions",
            ADMIN,
            json={"department_id": dept["id"], "title": "Mason", "openings": 2},
        ),
        201,
    )
    one = await ok(
        await call(
            api,
            "POST",
            "/hrms/candidates",
            ADMIN,
            json={"position_id": position["id"], "full_name": "One"},
        ),
        201,
    )
    bare = await call(
        api, "POST", f"/hrms/candidates/{one['id']}/stage", ADMIN, json={"stage": "rejected"}
    )
    assert bare.status_code == 422
    rejected = await ok(
        await call(
            api,
            "POST",
            f"/hrms/candidates/{one['id']}/stage",
            ADMIN,
            json={"stage": "rejected", "rejected_reason": "No site experience"},
        )
    )
    assert rejected["rejected_reason"] == "No site experience"
    page = await ok(await call(api, "GET", f"/hrms/candidates?position_id={position['id']}", ADMIN))
    assert page["by_stage"]["rejected"] == 1 and page["total"] == 1
    shown = (await ok(await call(api, "GET", "/hrms/positions", ADMIN)))[0]
    assert (
        shown["in_pipeline"] == 0 and shown["candidates"] == 1
    )  # a rejected candidate is not in play

    held = await ok(
        await call(
            api, "PATCH", f"/hrms/positions/{position['id']}", ADMIN, json={"status": "on_hold"}
        )
    )
    assert held["status"] == "on_hold"
    closed = await ok(
        await call(
            api, "PATCH", f"/hrms/positions/{position['id']}", ADMIN, json={"status": "closed"}
        )
    )
    assert closed["closed_on"]
    reopened = await ok(
        await call(
            api, "PATCH", f"/hrms/positions/{position['id']}", ADMIN, json={"status": "open"}
        )
    )
    assert reopened["closed_on"] is None
    assert (
        await call(
            api, "PATCH", f"/hrms/positions/{position['id']}", ADMIN, json={"openings": None}
        )
    ).status_code == 422


async def test_a_recruiter_needs_the_recruit_permission(api: AsyncClient) -> None:
    dept = await department(api)
    body = {"department_id": dept["id"], "title": "Mason"}
    assert (await call(api, "POST", "/hrms/positions", VIEWER, json=body)).status_code == 403
    await ok(await call(api, "POST", "/hrms/positions", PM, json=body), 201)


# --- work sites and attendance --------------------------------------------------------------


async def test_a_site_has_a_geofence_and_only_managers_see_its_qr_code(api: AsyncClient) -> None:
    site = await a_site(api)
    assert site["qr_token"] and len(site["qr_token"]) >= 20 and site["radius_m"] == 100
    seen_by_viewer = (await ok(await call(api, "GET", "/hrms/work-sites", VIEWER)))[0]
    assert seen_by_viewer["qr_token"] is None and seen_by_viewer["name"] == "Main gate"
    duplicate = await call(api, "POST", "/hrms/work-sites", ADMIN, json={
        "project_id": site["project_id"], "name": "main GATE", "latitude": SITE_LAT, "longitude": SITE_LON,
    })  # fmt: skip
    assert duplicate.status_code == 409
    bad = await call(api, "POST", "/hrms/work-sites", ADMIN, json={
        "project_id": site["project_id"], "name": "Back", "latitude": "95", "longitude": SITE_LON,
    })  # fmt: skip
    assert bad.status_code == 422
    rotated = await ok(await call(api, "POST", f"/hrms/work-sites/{site['id']}/rotate-qr", ADMIN))
    assert rotated["qr_token"] != site["qr_token"]


async def test_a_scan_checks_in_then_out_and_the_server_checks_the_place(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    site = await a_site(api)
    pm = await user_id(api, PM)
    emp = await employee(api, "Priya", user_id=pm)
    here = {"qr_token": site["qr_token"], "latitude": SITE_LAT, "longitude": SITE_LON}

    # Not linked to an employee: the sales user cannot check in.
    assert (await call(api, "POST", "/hrms/attendance/punch", SALES, json=here)).status_code == 422
    # A code that is not a site's.
    wrong = await call(
        api, "POST", "/hrms/attendance/punch", PM, json={**here, "qr_token": "x" * 24}
    )
    assert wrong.status_code == 404
    # Too far: about 1 km north.
    far = await call(
        api, "POST", "/hrms/attendance/punch", PM, json={**here, "latitude": "12.980600"}
    )
    assert far.status_code == 422 and "from Main gate" in far.text
    # A fix too coarse to prove anything.
    blurry = await call(
        api, "POST", "/hrms/attendance/punch", PM, json={**here, "accuracy_m": "500"}
    )
    assert blurry.status_code == 422 and "accurate" in blurry.text

    first = await ok(
        await call(api, "POST", "/hrms/attendance/punch", PM, json={**here, "accuracy_m": "12"})
    )
    assert first["action"] == "check_in" and first["site_name"] == "Main gate"
    assert first["distance_m"] == 0 and first["record"]["check_out_at"] is None
    mine = await ok(await call(api, "GET", "/hrms/attendance/me", PM))
    assert mine["employee_id"] == emp["id"] and mine["open_record"]["id"] == first["record"]["id"]
    # A double scan is not a check-out.
    assert (await call(api, "POST", "/hrms/attendance/punch", PM, json=here)).status_code == 409

    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "update attendance_records set check_in_at = check_in_at - interval '2 hours' where id = :i"
            ),
            {"i": first["record"]["id"]},
        )
    second = await ok(await call(api, "POST", "/hrms/attendance/punch", PM, json=here))
    assert second["action"] == "check_out" and second["record"]["id"] == first["record"]["id"]
    assert Decimal("2.00") <= Decimal(second["record"]["hours"]) <= Decimal("2.05")
    assert (await ok(await call(api, "GET", "/hrms/attendance/me", PM)))["open_record"] is None

    # The next scan opens a new record, once the minute is up.
    async with inv.tamper(session, app_role):
        await session.execute(
            text("update attendance_records set check_in_at = check_in_at - interval '3 hours', "
                 "check_out_at = check_out_at - interval '3 hours' where id = :i"),
            {"i": first["record"]["id"]},
        )  # fmt: skip
    third = await ok(await call(api, "POST", "/hrms/attendance/punch", PM, json=here))
    assert third["action"] == "check_in" and third["record"]["id"] != first["record"]["id"]


async def test_an_old_open_record_is_closed_with_no_hours_by_the_next_check_in(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    site = await a_site(api)
    await employee(api, "Priya", user_id=await user_id(api, PM))
    here = {"qr_token": site["qr_token"], "latitude": SITE_LAT, "longitude": SITE_LON}
    first = await ok(await call(api, "POST", "/hrms/attendance/punch", PM, json=here))
    async with inv.tamper(session, app_role):
        await session.execute(
            text(
                "update attendance_records set check_in_at = check_in_at - interval '30 hours' where id = :i"
            ),
            {"i": first["record"]["id"]},
        )
    again = await ok(await call(api, "POST", "/hrms/attendance/punch", PM, json=here))
    assert again["action"] == "check_in" and again["record"]["id"] != first["record"]["id"]
    old = (await ok(await call(api, "GET", "/hrms/attendance/records?limit=10", ADMIN)))["items"]
    closed = next(r for r in old if r["id"] == first["record"]["id"])
    assert Decimal(closed["hours"]) == 0 and "No check-out" in closed["note"]


async def test_a_supervisor_enters_and_corrects_attendance_with_a_reason(api: AsyncClient) -> None:
    day = yesterday()
    asha = await employee(api, "Asha Rao")
    body = {
        "employee_id": asha["id"],
        "check_in_at": at(day, 9),
        "check_out_at": at(day, 17, 30),
        "reason": "Forgot to scan",
    }
    record = await ok(await call(api, "POST", "/hrms/attendance/manual", ADMIN, json=body), 201)
    assert (
        record["source"] == "manual"
        and Decimal(record["hours"]) == Decimal("8.50")
        and record["corrected"]
    )
    assert record["work_date"] == str(day)
    # Overlaps, the future, and a missing reason are refused; so is someone without the permission.
    assert (
        await call(
            api,
            "POST",
            "/hrms/attendance/manual",
            ADMIN,
            json={**body, "check_in_at": at(day, 16), "check_out_at": at(day, 18)},
        )
    ).status_code == 409
    assert (
        await call(
            api,
            "POST",
            "/hrms/attendance/manual",
            ADMIN,
            json={
                **body,
                "check_in_at": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
                "check_out_at": None,
            },
        )
    ).status_code == 422
    assert (
        await call(api, "POST", "/hrms/attendance/manual", ADMIN, json={**body, "reason": ""})
    ).status_code == 422
    assert (
        await call(api, "POST", "/hrms/attendance/manual", VIEWER, json=body)
    ).status_code == 403

    fixed = await ok(
        await call(api, "PATCH", f"/hrms/attendance/records/{record['id']}", ADMIN,
                   json={"check_out_at": at(day, 18), "reason": "Left at six"})
    )  # fmt: skip
    assert Decimal(fixed["hours"]) == Decimal("9.00") and fixed["corrected_reason"] == "Left at six"
    assert (
        await call(
            api,
            "PATCH",
            f"/hrms/attendance/records/{record['id']}",
            ADMIN,
            json={"reason": "No change"},
        )
    ).status_code == 422
    assert (
        await call(
            api,
            "PATCH",
            f"/hrms/attendance/records/{record['id']}",
            ADMIN,
            json={"check_out_at": at(day, 8), "reason": "Wrong"},
        )
    ).status_code == 422


async def test_a_supervisor_bulk_enters_attendance_atomically(api: AsyncClient) -> None:
    day = yesterday()
    asha = await employee(api, "Asha Rao")
    ravi = await employee(api, "Ravi Kumar")
    sita = await employee(api, "Sita Rao")
    body = {
        "employee_ids": [asha["id"], ravi["id"]],
        "check_in_at": at(day, 9),
        "check_out_at": at(day, 17),
        "reason": "Phones unavailable",
    }
    await ok(
        await call(
            api,
            "POST",
            "/hrms/attendance/manual",
            ADMIN,
            json={
                "employee_id": asha["id"],
                "check_in_at": at(day, 9),
                "check_out_at": at(day, 17),
                "reason": "Forgot to scan",
            },
        ),
        201,
    )

    conflict = await call(api, "POST", "/hrms/attendance/manual/bulk", ADMIN, json=body)
    assert conflict.status_code == 409
    board = await ok(await call(api, "GET", f"/hrms/attendance/daily?date={day}", ADMIN))
    by_name = {row["full_name"]: row for row in board["items"]}
    assert by_name["Ravi Kumar"]["record_id"] is None

    created = await ok(
        await call(
            api,
            "POST",
            "/hrms/attendance/manual/bulk",
            ADMIN,
            json={**body, "employee_ids": [ravi["id"], sita["id"]]},
        ),
        201,
    )
    assert len(created) == 2
    assert {record["employee_id"] for record in created} == {ravi["id"], sita["id"]}
    assert all(
        record["source"] == "manual" and record["work_date"] == str(day) for record in created
    )

    assert (
        await call(
            api,
            "POST",
            "/hrms/attendance/manual/bulk",
            VIEWER,
            json={**body, "employee_ids": [ravi["id"], sita["id"]]},
        )
    ).status_code == 403
    assert (
        await call(
            api,
            "POST",
            "/hrms/attendance/manual/bulk",
            ADMIN,
            json={**body, "employee_ids": [ravi["id"], ravi["id"]]},
        )
    ).status_code == 422


async def test_the_daily_board_marks_everyone_including_the_absent(api: AsyncClient) -> None:
    day = yesterday()
    dept = await department(api)
    asha = await employee(api, "Asha Rao", department_id=dept["id"])
    await employee(api, "Ravi Kumar", department_id=dept["id"])
    await employee(api, "Sita Rao")
    await ok(
        await call(api, "POST", "/hrms/attendance/manual", ADMIN,
                   json={"employee_id": asha["id"], "check_in_at": at(day, 9), "check_out_at": at(day, 17), "reason": "Entered"})
    , 201)  # fmt: skip
    board = await ok(await call(api, "GET", f"/hrms/attendance/daily?date={day}", ADMIN))
    assert board["date"] == str(day)
    summary = board["summary"]
    assert (summary["total"], summary["present"], summary["working"], summary["absent"]) == (
        3,
        1,
        0,
        2,
    )
    assert Decimal(summary["total_hours"]) == Decimal("8.00")
    by_name = {r["full_name"]: r for r in board["items"]}
    assert (
        by_name["Asha Rao"]["status"] == "present" and by_name["Ravi Kumar"]["status"] == "absent"
    )
    only_absent = await ok(
        await call(api, "GET", f"/hrms/attendance/daily?date={day}&status=absent", ADMIN)
    )
    assert {r["full_name"] for r in only_absent["items"]} == {"Ravi Kumar", "Sita Rao"}
    assert only_absent["summary"]["total"] == 3  # the tiles are not narrowed by the filter
    in_dept = await ok(
        await call(
            api, "GET", f"/hrms/attendance/daily?date={day}&department_id={dept['id']}", ADMIN
        )
    )
    assert in_dept["summary"]["total"] == 2
    # Someone who had not joined yet, or had already left, is not on the board.
    long_ago = await ok(
        await call(api, "GET", f"/hrms/attendance/daily?date={day - timedelta(days=90)}", ADMIN)
    )
    assert long_ago["summary"]["total"] == 0
    history = await ok(
        await call(api, "GET", f"/hrms/attendance/records?from={day}&to={day}", ADMIN)
    )
    assert history["total"] == 1 and history["items"][0]["employee_name"] == "Asha Rao"
    assert (
        await call(
            api, "GET", f"/hrms/attendance/records?from={day}&to={day - timedelta(days=1)}", ADMIN
        )
    ).status_code == 422


# --- biometrics -----------------------------------------------------------------------------


async def test_a_device_pushes_punches_with_its_key(api: AsyncClient) -> None:
    site = await a_site(api)
    asha = await employee(api, "Asha Rao")
    device = await ok(
        await call(api, "POST", "/hrms/biometric/devices", ADMIN,
                   json={"work_site_id": site["id"], "name": "Gate reader", "serial_number": "SN-0001", "vendor": "ZK"})
    , 201)  # fmt: skip
    key = device["api_key"]
    assert key.startswith("hbk_") and device["key_last4"] == key[-4:] and device["online"] is False
    listed = (await ok(await call(api, "GET", "/hrms/biometric/devices", ADMIN)))[0]
    assert "api_key" not in listed  # shown once
    dup = await call(
        api,
        "POST",
        "/hrms/biometric/devices",
        ADMIN,
        json={"work_site_id": site["id"], "name": "Other", "serial_number": "sn-0001"},
    )
    assert dup.status_code == 409

    enrol = {"device_id": device["id"], "employee_id": asha["id"], "device_user_code": "17"}
    enrolment = await ok(
        await call(api, "POST", "/hrms/biometric/enrolments", ADMIN, json=enrol), 201
    )
    assert enrolment["employee_name"] == "Asha Rao"
    assert (
        await call(api, "POST", "/hrms/biometric/enrolments", ADMIN, json=enrol)
    ).status_code == 409
    assert (
        await call(api, "POST", "/hrms/biometric/enrolments", VIEWER, json=enrol)
    ).status_code == 403
    assert (
        len(
            await ok(
                await call(api, "GET", f"/hrms/biometric/devices/{device['id']}/enrolments", VIEWER)
            )
        )
        == 1
    )

    url = f"{inv.API}/hrms/device/punches"
    moment = datetime.now(UTC) - timedelta(hours=10)
    sent = {"punches": [
        {"device_user_code": "17", "punched_at": moment.isoformat()},
        {"device_user_code": "99", "punched_at": moment.isoformat()},
    ]}  # fmt: skip
    api.cookies.clear()
    first = await api.post(url, json=sent, headers={"X-Device-Key": key})
    assert first.status_code == 200, first.text
    outcomes = {r["device_user_code"]: r["outcome"] for r in first.json()["results"]}
    assert outcomes == {"17": "check_in", "99": "unknown_user"}
    # The device retries: nothing changes.
    retry = await api.post(url, json=sent, headers={"X-Device-Key": key})
    assert {r["outcome"] for r in retry.json()["results"]} == {"duplicate", "unknown_user"}
    # Later it sends the check-out, and a punch from the future is refused.
    out = {
        "punches": [
            {"device_user_code": "17", "punched_at": (moment + timedelta(hours=8)).isoformat()}
        ]
    }
    leaving = await api.post(url, json=out, headers={"X-Device-Key": key})
    assert leaving.json()["results"][0]["outcome"] == "check_out"
    future = {
        "punches": [
            {
                "device_user_code": "17",
                "punched_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
            }
        ]
    }
    assert (await api.post(url, json=future, headers={"X-Device-Key": key})).json()["results"][0][
        "outcome"
    ] == "rejected"

    record = (await ok(await call(api, "GET", "/hrms/attendance/records?limit=10", ADMIN)))[
        "items"
    ][0]
    assert record["source"] == "biometric" and record["work_site_name"] == "Main gate"
    assert Decimal(record["hours"]) == Decimal("8.00")
    seen = (await ok(await call(api, "GET", "/hrms/biometric/devices", ADMIN)))[0]
    assert seen["online"] is True and seen["enrolled"] == 1


async def test_a_wrong_replaced_or_disabled_key_is_refused(api: AsyncClient) -> None:
    site = await a_site(api)
    device = await ok(
        await call(api, "POST", "/hrms/biometric/devices", ADMIN, json={"work_site_id": site["id"], "name": "Reader", "serial_number": "SN-9"})
    , 201)  # fmt: skip
    url = f"{inv.API}/hrms/device/punches"
    body = {"punches": [{"device_user_code": "1", "punched_at": datetime.now(UTC).isoformat()}]}
    api.cookies.clear()
    assert (await api.post(url, json=body)).status_code == 401
    assert (await api.post(url, json=body, headers={"X-Device-Key": "hbk_nope"})).status_code == 401
    assert (
        await api.post(url, json=body, headers={"X-Device-Key": device["api_key"]})
    ).status_code == 200
    naive = {"punches": [{"device_user_code": "1", "punched_at": "2026-12-01T10:00:00"}]}
    assert (
        await api.post(url, json=naive, headers={"X-Device-Key": device["api_key"]})
    ).status_code == 422

    new = await ok(
        await call(api, "POST", f"/hrms/biometric/devices/{device['id']}/rotate-key", ADMIN)
    )
    assert new["api_key"] != device["api_key"]
    assert (
        await api.post(url, json=body, headers={"X-Device-Key": device["api_key"]})
    ).status_code == 401
    assert (
        await api.post(url, json=body, headers={"X-Device-Key": new["api_key"]})
    ).status_code == 200
    await ok(
        await call(
            api,
            "PATCH",
            f"/hrms/biometric/devices/{device['id']}",
            ADMIN,
            json={"status": "disabled"},
        )
    )
    assert (
        await api.post(url, json=body, headers={"X-Device-Key": new["api_key"]})
    ).status_code == 401


async def test_a_person_who_left_cannot_be_enrolled_or_punched(api: AsyncClient) -> None:
    site = await a_site(api)
    asha = await employee(api, "Asha Rao")
    device = await ok(
        await call(api, "POST", "/hrms/biometric/devices", ADMIN, json={"work_site_id": site["id"], "name": "Reader", "serial_number": "SN-5"})
    , 201)  # fmt: skip
    enrol = {"device_id": device["id"], "employee_id": asha["id"], "device_user_code": "5"}
    await ok(await call(api, "POST", "/hrms/biometric/enrolments", ADMIN, json=enrol), 201)
    await ok(
        await call(
            api, "POST", f"/hrms/employees/{asha['id']}/status", ADMIN, json={"status": "exited"}
        )
    )
    api.cookies.clear()
    body = {"punches": [{"device_user_code": "5", "punched_at": datetime.now(UTC).isoformat()}]}
    pushed = await api.post(
        f"{inv.API}/hrms/device/punches", json=body, headers={"X-Device-Key": device["api_key"]}
    )
    assert pushed.json()["results"][0]["outcome"] == "inactive_employee"
    other = await employee(api, "Ravi Kumar")
    other_status = await call(
        api, "POST", f"/hrms/employees/{other['id']}/status", ADMIN, json={"status": "exited"}
    )
    await ok(other_status)
    gone = await call(
        api,
        "POST",
        "/hrms/biometric/enrolments",
        ADMIN,
        json={**enrol, "employee_id": other["id"], "device_user_code": "6"},
    )
    assert gone.status_code == 422


# --- dashboard ------------------------------------------------------------------------------


async def test_the_dashboard_adds_up_what_the_pages_show(api: AsyncClient) -> None:
    day = yesterday()
    eng = await department(api, "Engineering")
    ops = await department(api, "Operations")
    asha = await employee(api, "Asha Rao", department_id=eng["id"])
    ravi = await employee(api, "Ravi Kumar", department_id=ops["id"], worker_kind="site")
    await employee(api, "Sita Rao", department_id=ops["id"], user_id=await user_id(api, PM))
    await ok(
        await call(
            api, "POST", f"/hrms/employees/{ravi['id']}/status", ADMIN, json={"status": "on_notice"}
        )
    )
    await ok(
        await call(api, "POST", "/hrms/attendance/manual", ADMIN,
                   json={"employee_id": asha["id"], "check_in_at": at(day, 9), "check_out_at": at(day, 17), "reason": "Entered"})
    , 201)  # fmt: skip
    position = await ok(
        await call(
            api,
            "POST",
            "/hrms/positions",
            ADMIN,
            json={"department_id": eng["id"], "title": "Engineer", "openings": 3},
        ),
        201,
    )
    await ok(
        await call(
            api,
            "POST",
            "/hrms/candidates",
            ADMIN,
            json={"position_id": position["id"], "full_name": "C1"},
        ),
        201,
    )
    second = await ok(
        await call(
            api,
            "POST",
            "/hrms/candidates",
            ADMIN,
            json={"position_id": position["id"], "full_name": "C2"},
        ),
        201,
    )
    await ok(
        await call(
            api,
            "POST",
            f"/hrms/candidates/{second['id']}/stage",
            ADMIN,
            json={"stage": "interview"},
        )
    )

    board = await ok(await call(api, "GET", f"/hrms/dashboard?date={day}", ADMIN))
    assert board["headcount"] == 3 and board["active"] == 2 and board["on_notice"] == 1
    assert {d["label"]: d["count"] for d in board["by_department"]} == {
        "Operations": 2,
        "Engineering": 1,
    }
    assert {d["label"]: d["count"] for d in board["by_kind"]} == {"office": 2, "site": 1}
    assert board["attendance"]["present"] == 1 and board["attendance"]["absent"] == 2
    assert len(board["attendance_trend"]) == 7 and board["attendance_trend"][-1] == {
        "date": str(day),
        "present": 1,
    }
    assert (board["open_positions"], board["open_vacancies"], board["in_pipeline"]) == (1, 3, 2)
    assert {p["label"]: p["count"] for p in board["pipeline"]} == {
        "applied": 1,
        "screening": 0,
        "interview": 1,
        "offer": 0,
    }
    assert board["employees_without_login"] == 2 and board["devices_active"] == 0
    assert len(board["recent_hires"]) == 3


async def test_missing_records_and_bad_edits_are_refused_in_recruitment(api: AsyncClient) -> None:
    ghost = str(uuid.uuid4())
    for method, path, body in (
        ("PATCH", f"/hrms/candidates/{ghost}", {"full_name": "Nobody"}),
        ("POST", f"/hrms/candidates/{ghost}/stage", {"stage": "screening"}),
        ("POST", f"/hrms/candidates/{ghost}/hire", {"joined_on": "2026-12-10"}),
        ("PATCH", f"/hrms/positions/{ghost}", {"title": "Nobody"}),
        ("PATCH", f"/hrms/employees/{ghost}", {"designation": "Nobody"}),
        ("POST", f"/hrms/employees/{ghost}/status", {"status": "on_notice"}),
        ("PATCH", f"/hrms/departments/{ghost}", {"description": "Nobody"}),
    ):
        missing = await call(api, method, path, ADMIN, json=body)
        assert missing.status_code == 404, (path, missing.text)

    dept = await department(api)
    unknown_dept = await call(
        api, "POST", "/hrms/positions", ADMIN, json={"department_id": ghost, "title": "Ghost"}
    )
    assert unknown_dept.status_code == 422
    unknown_project = await call(
        api,
        "POST",
        "/hrms/positions",
        ADMIN,
        json={"department_id": dept["id"], "title": "Ghost", "project_ids": [ghost]},
    )
    assert unknown_project.status_code == 422
    position = await ok(
        await call(
            api,
            "POST",
            "/hrms/positions",
            ADMIN,
            json={"department_id": dept["id"], "title": "Foreman", "openings": 2},
        ),
        201,
    )
    pos = f"/hrms/positions/{position['id']}"
    assert (await call(api, "PATCH", pos, ADMIN, json={"project_ids": [ghost]})).status_code == 422
    blank = await call(api, "PATCH", pos, ADMIN, json={"employment_type": None})
    assert blank.status_code == 422
    renamed = await ok(
        await call(
            api,
            "PATCH",
            pos,
            ADMIN,
            json={"title": "Senior Foreman", "description": "Leads a crew"},
        )
    )
    assert renamed["title"] == "Senior Foreman"
    nobody = await call(
        api, "POST", "/hrms/candidates", ADMIN, json={"position_id": ghost, "full_name": "A B"}
    )
    assert nobody.status_code == 422

    candidate = await ok(
        await call(
            api,
            "POST",
            "/hrms/candidates",
            ADMIN,
            json={"position_id": position["id"], "full_name": "Meera Das"},
        ),
        201,
    )
    cand = f"/hrms/candidates/{candidate['id']}"
    assert (await call(api, "PATCH", cand, ADMIN, json={"full_name": None})).status_code == 422
    edited = await ok(await call(api, "PATCH", cand, ADMIN, json={"full_name": "Meera D"}))
    assert edited["full_name"] == "Meera D"
    same = await call(api, "POST", f"{cand}/stage", ADMIN, json={"stage": "applied"})
    assert same.status_code == 409

    for stage in ("screening", "interview", "offer"):
        await ok(await call(api, "POST", f"{cand}/stage", ADMIN, json={"stage": stage}))
    await ok(await call(api, "POST", f"{cand}/hire", ADMIN, json={"joined_on": "2026-12-10"}))
    again = await call(api, "POST", f"{cand}/hire", ADMIN, json={"joined_on": "2026-12-10"})
    assert again.status_code == 409
    too_few = await call(api, "PATCH", pos, ADMIN, json={"openings": 0})
    assert too_few.status_code == 422
    full = await call(api, "PATCH", pos, ADMIN, json={"openings": 1, "status": "open"})
    assert full.status_code == 422

    second = await ok(
        await call(
            api,
            "POST",
            "/hrms/candidates",
            ADMIN,
            json={"position_id": position["id"], "full_name": "Second Person"},
        ),
        201,
    )
    for stage in ("screening", "interview", "offer"):
        await ok(
            await call(
                api, "POST", f"/hrms/candidates/{second['id']}/stage", ADMIN, json={"stage": stage}
            )
        )
    await ok(await call(api, "PATCH", pos, ADMIN, json={"status": "closed"}))
    filled = await call(
        api,
        "POST",
        f"/hrms/candidates/{second['id']}/hire",
        ADMIN,
        json={"joined_on": "2026-12-10"},
    )
    assert filled.status_code == 409


async def test_department_and_employee_edits_check_the_people_they_name(api: AsyncClient) -> None:
    ghost = str(uuid.uuid4())
    dept = await department(api, "Plant")
    path = f"/hrms/departments/{dept['id']}"
    for body in ({"name": None}, {"is_active": None}, {"head_id": ghost}):
        assert (await call(api, "PATCH", path, ADMIN, json=body)).status_code == 422, body

    leaver = await employee(api, "Leaving Lata")
    await ok(await call(api, "POST", f"/hrms/employees/{leaver['id']}/status", ADMIN,
                        json={"status": "exited"}))  # fmt: skip
    gone = await call(api, "PATCH", path, ADMIN, json={"head_id": leaver["id"]})
    assert gone.status_code == 422
    described = await ok(
        await call(api, "PATCH", path, ADMIN, json={"description": "Plant ops", "code": "PLT"})
    )
    assert described["description"] == "Plant ops"
    await department(api, "Plant Two")
    clash = await call(api, "PATCH", path, ADMIN, json={"is_active": False})
    assert clash.status_code == 200
    reopened = await call(
        api,
        "POST",
        "/hrms/departments",
        ADMIN,
        json={"name": "Plant"},
    )
    assert reopened.status_code == 201
    reactivate = await call(api, "PATCH", path, ADMIN, json={"is_active": True})
    assert reactivate.status_code == 409

    far = await call(
        api,
        "POST",
        "/hrms/employees",
        ADMIN,
        json={"full_name": "Future Fatima", "joined_on": "2099-01-01"},
    )
    assert far.status_code == 422
    person = await employee(api, "Edited Esha")
    after_exit = await call(
        api,
        "PATCH",
        f"/hrms/employees/{leaver['id']}",
        ADMIN,
        json={"joined_on": "2999-01-01"},
    )
    assert after_exit.status_code == 422
    assert person["employee_code"]
