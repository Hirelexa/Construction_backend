"""Shared setup for the HRMS API tests: a company, its people, and a ready-to-use work order."""

from datetime import date, timedelta
from typing import Any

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
WF = f"{BASE}/workforce"
SITE = f"{BASE}/site"
PROJECTS = "/api/v1/projects"
LOGIN = "/api/v1/auth/login"

SITE_MANAGER_PERMISSIONS = (
    "hrms:leave_own",
    "hrms:worker_initiate",
    "hrms:allocation_manage",
    "hrms:attendance_record",
    "hrms:muster_generate",
    "hrms:muster_view",
    "hrms:clearance_manage",
)

CONTRACTOR_PERMISSIONS = (
    "hrms:worker_submit",
    "hrms:invoice_submit",
    "hrms:payment_track",
    "hrms:wage_view",
    "hrms:muster_view",
)

WORK_DAY = today_in("Asia/Kolkata") - timedelta(days=1)


async def sign_in(client: AsyncClient, email: str) -> dict[str, str]:
    client.cookies.clear()
    response = await client.post(LOGIN, json={"email": email, "password": GOOD_PASSWORD})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def make_client(
    mode: str,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    identity: IdentityService,
) -> AsyncClient:
    acme = await identity.create_organization("Acme Builders", SYSTEM)
    beta = await identity.create_organization("Beta Builders", SYSTEM)
    for org, role, email in (
        (acme, "Administrator", "admin@acme.test"),
        (acme, "Viewer", "viewer@acme.test"),
        (acme, "Viewer", "manager@acme.test"),
        (acme, "Viewer", "contractor@acme.test"),
        (beta, "Administrator", "admin@beta.test"),
    ):
        await identity.create_user(
            org.id,
            role_name=role,
            email=email,
            name="Workforce Test User",
            password=GOOD_PASSWORD,
            context=SYSTEM,
        )
    # Two limited people: a site manager and a contractor user, each with only their own verbs.
    accounts = {}
    for email, role_name, permissions in (
        ("manager@acme.test", "Test site manager", SITE_MANAGER_PERMISSIONS),
        ("contractor@acme.test", "Test contractor", CONTRACTOR_PERMISSIONS),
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
        membership = await session.scalar(
            select(ModuleMembership).where(
                ModuleMembership.account_id == person.account_id,
                ModuleMembership.module_id == "hrms",
            )
        )
        if membership is None:
            session.add(
                ModuleMembership(
                    account_id=person.account_id,
                    organization_id=acme.id,
                    module_id="hrms",
                    role_id=module_role.id,
                    status="active",
                )
            )
        else:
            membership.role_id = module_role.id
        accounts[email] = person.account_id
    await session.commit()
    await clear_bindings(session)
    if mode == "restricted":
        await app_role.on()
    client.headers.update(await sign_in(client, "admin@acme.test"))
    client.manager_account_id = accounts["manager@acme.test"]  # type: ignore[attr-defined]
    client.contractor_account_id = accounts["contractor@acme.test"]  # type: ignore[attr-defined]
    client.acme_id = acme.id  # type: ignore[attr-defined]
    return client


async def post(client: AsyncClient, url: str, body: dict[str, Any], code: int = 201) -> Any:
    response = await client.post(url, json=body)
    assert response.status_code == code, response.text
    return response.json()


class World:
    """One project with an active contractor, trade, shift, verified worker, work order and rate."""

    project: dict[str, Any]
    contractor: dict[str, Any]
    trade: dict[str, Any]
    shift: dict[str, Any]
    worker: dict[str, Any]
    work_order: dict[str, Any]


async def build_world(client: AsyncClient, *, allocate: bool = True) -> World:
    w = World()
    w.project = await post(client, PROJECTS, {"name": "Cedar", "status": "active"})
    w.contractor = await post(
        client, f"{BASE}/labour/contractors", {"name": "Apex Masonry", "trade": "Masonry"}
    )
    w.trade = await post(client, f"{WF}/trades", {"code": "MASON", "name": "Mason"})
    w.shift = await post(
        client,
        f"{BASE}/shifts",
        {"name": "Day", "start_time": "08:00", "end_time": "17:00", "break_minutes": 60},
    )
    worker = await post(
        client,
        f"{WF}/workers",
        {
            "contractor_id": w.contractor["id"],
            "full_name": "Ravi Kumar",
            "trade_id": w.trade["id"],
            "mobile": "9876543210",
        },
    )
    assert worker["status"] == "pending_verification"
    assert worker["worker_code"].startswith("W-")
    w.worker = await post(client, f"{WF}/workers/{worker['id']}/verify", {}, 200)
    w.work_order = await post(
        client,
        f"{WF}/work-orders",
        {
            "work_order_no": "WO-001",
            "contractor_id": w.contractor["id"],
            "project_id": w.project["id"],
            "authorised_manpower": 5,
            "start_date": (WORK_DAY - timedelta(days=30)).isoformat(),
            "max_overtime_hours_per_day": "4.0",
        },
    )
    await post(client, f"{WF}/work-orders/{w.work_order['id']}/activate", {}, 200)
    await post(
        client,
        f"{WF}/work-orders/{w.work_order['id']}/rates",
        {
            "trade_id": w.trade["id"],
            "daily_rate": "800.00",
            "overtime_rate": "120.00",
            "effective_from": (WORK_DAY - timedelta(days=30)).isoformat(),
        },
    )
    if allocate:
        site = None
        w.allocation = await post(  # type: ignore[attr-defined]
            client,
            f"{WF}/allocations",
            {
                "worker_id": w.worker["id"],
                "work_order_id": w.work_order["id"],
                "work_site_id": site,
                "start_date": (WORK_DAY - timedelta(days=10)).isoformat(),
            },
        )
    return w


async def make_site(client: AsyncClient, world: World, name: str = "Gate 1") -> str:
    response = await client.post(
        f"{BASE}/work-sites",
        json={"project_id": world.project["id"], "name": name, "latitude": 12.9, "longitude": 77.5},
    )
    assert response.status_code == 201, response.text
    site_id: str = response.json()["id"]
    return site_id


async def allocate_to(client: AsyncClient, world: World, site_id: str) -> dict[str, Any]:
    allocation: dict[str, Any] = await post(
        client,
        f"{WF}/allocations",
        {
            "worker_id": world.worker["id"],
            "work_order_id": world.work_order["id"],
            "work_site_id": site_id,
            "start_date": (WORK_DAY - timedelta(days=10)).isoformat(),
        },
    )
    return allocation


async def lock_day(
    client: AsyncClient, world: World, day: date, *, overtime: str = "0", status: str = "present"
) -> dict[str, Any]:
    """Record the worker's day, then take the muster roll through submit, verify and lock."""
    await post(
        client,
        f"{SITE}/attendance",
        {
            "worker_id": world.worker["id"],
            "work_date": day.isoformat(),
            "shift_id": world.shift["id"],
            "status": status,
            "overtime_hours": overtime,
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
    for step in ("submit", "verify", "lock"):
        roll = await post(client, f"{SITE}/muster-rolls/{roll['id']}/{step}", {}, 200)
    assert roll["status"] == "locked"
    return roll
