"""API tests for Phase 2 Part C: allocation defaults, daily progress, productivity, and handovers."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import today_in
from app.db.tenancy import bind_tenant, clear_bindings
from app.modules.auth.models import ModuleMembership, ModuleRole, ModuleRolePermission
from app.modules.auth.service import IdentityService
from app.modules.hrms.site_models import ConstructionActivity, SiteLocation
from tests.conftest import AppRole
from tests.hrms_support import (
    BASE,
    PROJECTS,
    SITE,
    WF,
    WORK_DAY,
    World,
    build_world,
    make_client,
    make_site,
    post,
    sign_in,
)
from tests.support import GOOD_PASSWORD, SYSTEM

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


@pytest.fixture(params=["superuser", "restricted"])
async def client(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    identity: IdentityService,
) -> AsyncClient:
    return await make_client(request.param, client, session, app_role, identity)


async def _grant_part_c_permissions(session: AsyncSession, client: AsyncClient) -> uuid.UUID:
    """Grant Part C verbs to the test site manager role and create a second site supervisor."""
    org_id: uuid.UUID = client.acme_id  # type: ignore[attr-defined]
    role = await session.scalar(
        select(ModuleRole).where(
            ModuleRole.organization_id == org_id,
            ModuleRole.name == "Test site manager",
        )
    )
    assert role is not None
    existing = set(
        (
            await session.scalars(
                select(ModuleRolePermission.permission).where(
                    ModuleRolePermission.role_id == role.id
                )
            )
        ).all()
    )
    for perm in ("hrms:progress_record", "hrms:handover_manage"):
        if perm not in existing:
            session.add(ModuleRolePermission(role_id=role.id, permission=perm))
    await session.flush()

    await clear_bindings(session)
    await session.commit()
    return role.id


async def _setup_part_c_world(
    client: AsyncClient,
    session: AsyncSession,
    identity: IdentityService,
    *,
    with_second_supervisor: bool = False,
) -> dict[str, Any]:
    """Create a world, site, two activities, two locations, and Part C permissions."""
    role_id = await _grant_part_c_permissions(session, client)
    supervisor2_account_id: uuid.UUID | None = None
    if with_second_supervisor:
        user2 = await identity.create_user(
            client.acme_id,  # type: ignore[attr-defined]
            role_name="Viewer",
            email="supervisor2@acme.test",
            name="Incoming Supervisor",
            password=GOOD_PASSWORD,
            context=SYSTEM,
        )
        session.add(
            ModuleMembership(
                account_id=user2.account_id,
                organization_id=client.acme_id,  # type: ignore[attr-defined]
                module_id="hrms",
                role_id=role_id,
                status="active",
            )
        )
        await session.commit()
        await clear_bindings(session)
        supervisor2_account_id = user2.account_id

    world: World = await build_world(client, allocate=False)
    site_id = await make_site(client, world)
    site2_id = await make_site(client, world, name="South Yard")
    other_project = await post(client, PROJECTS, {"name": "Oakbridge", "status": "active"})

    await bind_tenant(session, client.acme_id)  # type: ignore[attr-defined]
    act1 = ConstructionActivity(
        organization_id=client.acme_id,  # type: ignore[attr-defined]
        project_id=uuid.UUID(world.project["id"]),
        code="EXC-01",
        name="Foundation Excavation",
        uom="m3",
    )
    act2 = ConstructionActivity(
        organization_id=client.acme_id,  # type: ignore[attr-defined]
        project_id=uuid.UUID(world.project["id"]),
        code="CON-01",
        name="Footing Concreting",
        uom="m3",
    )
    other_act = ConstructionActivity(
        organization_id=client.acme_id,  # type: ignore[attr-defined]
        project_id=uuid.UUID(other_project["id"]),
        code="OTH-01",
        name="Other Project Activity",
        uom="m2",
    )
    loc1 = SiteLocation(
        organization_id=client.acme_id,  # type: ignore[attr-defined]
        work_site_id=uuid.UUID(site_id),
        tower="Tower A",
        floor="Ground",
        zone="North",
    )
    loc2 = SiteLocation(
        organization_id=client.acme_id,  # type: ignore[attr-defined]
        work_site_id=uuid.UUID(site_id),
        tower="Tower B",
        floor="First",
        zone="South",
    )
    other_site_loc = SiteLocation(
        organization_id=client.acme_id,  # type: ignore[attr-defined]
        work_site_id=uuid.UUID(site2_id),
        tower="Yard 1",
    )
    session.add_all([act1, act2, other_act, loc1, loc2, other_site_loc])
    await session.commit()
    await clear_bindings(session)

    await post(
        client,
        f"{SITE}/assignments",
        {"account_id": str(client.manager_account_id), "project_id": world.project["id"]},  # type: ignore[attr-defined]
    )
    if supervisor2_account_id is not None:
        await post(
            client,
            f"{SITE}/assignments",
            {"account_id": str(supervisor2_account_id), "project_id": world.project["id"]},
        )

    return {
        "world": world,
        "site_id": site_id,
        "other_project": other_project,
        "act1_id": str(act1.id),
        "act2_id": str(act2.id),
        "other_act_id": str(other_act.id),
        "loc1_id": str(loc1.id),
        "loc2_id": str(loc2.id),
        "other_site_loc_id": str(other_site_loc.id),
    }


async def test_allocation_defaults_update_and_attendance_options(
    client: AsyncClient, session: AsyncSession, identity: IdentityService
) -> None:
    ctx = await _setup_part_c_world(client, session, identity)
    world: World = ctx["world"]
    site_id: str = ctx["site_id"]

    # Allocate worker with initial default activity and location
    alloc = await post(
        client,
        f"{WF}/allocations",
        {
            "worker_id": world.worker["id"],
            "work_order_id": world.work_order["id"],
            "work_site_id": site_id,
            "start_date": (WORK_DAY - timedelta(days=5)).isoformat(),
            "default_activity_id": ctx["act1_id"],
            "default_location_id": ctx["loc1_id"],
        },
    )
    assert alloc["default_activity_id"] == ctx["act1_id"]
    assert alloc["default_location_id"] == ctx["loc1_id"]

    # Reject activity from another project / location from another site
    bad_act = await client.post(
        f"{WF}/allocations",
        json={
            "worker_id": world.worker["id"],
            "work_order_id": world.work_order["id"],
            "work_site_id": site_id,
            "start_date": WORK_DAY.isoformat(),
            "default_activity_id": ctx["other_act_id"],
        },
    )
    assert bad_act.status_code == 422

    # Manager sees defaults in attendance-options and can update them via PATCH
    client.headers.clear()
    client.headers.update(await sign_in(client, "manager@acme.test"))

    opts = await client.get(
        f"{SITE}/attendance-options",
        params={
            "project_id": world.project["id"],
            "work_date": WORK_DAY.isoformat(),
            "work_site_id": site_id,
        },
    )
    assert opts.status_code == 200, opts.text
    worker_opt = opts.json()["workers"][0]
    assert worker_opt["allocation_id"] == alloc["id"]
    assert worker_opt["default_activity_id"] == ctx["act1_id"]
    assert worker_opt["default_activity_name"] == "EXC-01 · Foundation Excavation"
    assert worker_opt["default_location_id"] == ctx["loc1_id"]
    assert worker_opt["default_location_label"] == "Tower A / Ground / North"

    bad_patch = await client.patch(
        f"{WF}/allocations/{alloc['id']}",
        json={"default_location_id": ctx["other_site_loc_id"]},
    )
    assert bad_patch.status_code == 422

    patched = await client.patch(
        f"{WF}/allocations/{alloc['id']}",
        json={"default_activity_id": ctx["act2_id"], "default_location_id": ctx["loc2_id"]},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["default_activity_id"] == ctx["act2_id"]
    assert patched.json()["default_location_id"] == ctx["loc2_id"]

    opts2 = await client.get(
        f"{SITE}/attendance-options",
        params={
            "project_id": world.project["id"],
            "work_date": WORK_DAY.isoformat(),
            "work_site_id": site_id,
        },
    )
    assert opts2.status_code == 200
    worker_opt2 = opts2.json()["workers"][0]
    assert worker_opt2["default_activity_id"] == ctx["act2_id"]
    assert worker_opt2["default_location_id"] == ctx["loc2_id"]


async def test_daily_progress_photos_and_labour_productivity(
    client: AsyncClient, session: AsyncSession, identity: IdentityService
) -> None:
    ctx = await _setup_part_c_world(client, session, identity)
    world: World = ctx["world"]
    site_id: str = ctx["site_id"]
    admin_headers = dict(client.headers)

    await post(
        client,
        f"{WF}/allocations",
        {
            "worker_id": world.worker["id"],
            "work_order_id": world.work_order["id"],
            "work_site_id": site_id,
            "start_date": (WORK_DAY - timedelta(days=5)).isoformat(),
            "default_activity_id": ctx["act1_id"],
            "default_location_id": ctx["loc1_id"],
        },
    )

    client.headers.clear()
    client.headers.update(await sign_in(client, "manager@acme.test"))

    # Mark attendance on act1 for WORK_DAY
    start_dt = datetime.combine(WORK_DAY, datetime.min.time(), tzinfo=UTC) + timedelta(hours=8)
    end_dt = start_dt + timedelta(hours=9)
    await post(
        client,
        f"{BASE}/site-attendance",
        {
            "client_ref": str(uuid.uuid4()),
            "work_date": WORK_DAY.isoformat(),
            "project_id": world.project["id"],
            "work_site_id": site_id,
            "location_id": ctx["loc1_id"],
            "activity_id": ctx["act1_id"],
            "contractor_id": world.contractor["id"],
            "work_order_id": world.work_order["id"],
            "worker_id": world.worker["id"],
            "shift_id": world.shift["id"],
            "status": "present",
            "check_in_at": start_dt.isoformat(),
            "check_out_at": end_dt.isoformat(),
            "break_minutes": 60,
            "overtime_hours": "2.00",
        },
    )

    # Future date rejected
    future_res = await client.post(
        f"{SITE}/progress",
        json={
            "project_id": world.project["id"],
            "work_site_id": site_id,
            "location_id": ctx["loc1_id"],
            "activity_id": ctx["act1_id"],
            "work_date": (today_in("Asia/Kolkata") + timedelta(days=2)).isoformat(),
            "planned_qty": "25.000",
            "completed_qty": "20.000",
        },
    )
    assert future_res.status_code == 422

    # Out-of-scope project rejected
    oos_res = await client.post(
        f"{SITE}/progress",
        json={
            "project_id": ctx["other_project"]["id"],
            "work_site_id": site_id,
            "activity_id": ctx["other_act_id"],
            "work_date": WORK_DAY.isoformat(),
            "planned_qty": "10.000",
            "completed_qty": "10.000",
        },
    )
    assert oos_res.status_code == 403

    # Create valid daily progress log
    created = await post(
        client,
        f"{SITE}/progress",
        {
            "project_id": world.project["id"],
            "work_site_id": site_id,
            "location_id": ctx["loc1_id"],
            "activity_id": ctx["act1_id"],
            "work_date": WORK_DAY.isoformat(),
            "planned_qty": "25.000",
            "completed_qty": "20.000",
            "delay_reason": "Morning rain",
            "notes": "East bay paused 1 hour",
        },
    )
    assert created["uom"] == "m3"
    assert Decimal(created["labour_hours_snapshot"]) == Decimal("10.00")
    assert created["photo_keys"] == []

    # Duplicate entry blocked
    dup = await client.post(
        f"{SITE}/progress",
        json={
            "project_id": world.project["id"],
            "work_site_id": site_id,
            "location_id": ctx["loc1_id"],
            "activity_id": ctx["act1_id"],
            "work_date": WORK_DAY.isoformat(),
            "planned_qty": "25.000",
            "completed_qty": "20.000",
        },
    )
    assert dup.status_code == 409

    # Photo validation & 5-photo cap
    bad_mime = await client.post(
        f"{SITE}/progress/{created['id']}/photos",
        files={"file": ("note.txt", b"plain text", "text/plain")},
    )
    assert bad_mime.status_code == 415

    uploaded_keys: list[str] = []
    for idx in range(5):
        up = await client.post(
            f"{SITE}/progress/{created['id']}/photos",
            files={"file": (f"site_{idx}.png", PNG_BYTES, "image/png")},
        )
        assert up.status_code == 200, up.text
        uploaded_keys = up.json()["photo_keys"]
    assert len(uploaded_keys) == 5

    over_cap = await client.post(
        f"{SITE}/progress/{created['id']}/photos",
        files={"file": ("extra.png", PNG_BYTES, "image/png")},
    )
    assert over_cap.status_code == 409

    dl = await client.get(
        f"{SITE}/progress/{created['id']}/photos",
        params={"key": uploaded_keys[0]},
    )
    assert dl.status_code == 200
    assert dl.content == PNG_BYTES

    listed = await client.get(
        f"{SITE}/progress",
        params={"project_id": world.project["id"], "activity_id": ctx["act1_id"]},
    )
    assert listed.status_code == 200
    assert listed.json()["total"] == 1

    # Labour productivity: Site Manager gets hours metrics but masked wages/cost_per_unit
    prod_mgr = await client.get(
        f"{BASE}/labour-productivity",
        params={"project_id": world.project["id"]},
    )
    assert prod_mgr.status_code == 200, prod_mgr.text
    row_mgr = prod_mgr.json()[0]
    assert Decimal(row_mgr["completed_qty"]) == Decimal("20.000")
    assert row_mgr["worker_days"] == 1
    assert Decimal(row_mgr["total_hours"]) == Decimal("10.00")
    assert Decimal(row_mgr["hours_per_unit"]) == Decimal("0.500")
    assert row_mgr["total_wage"] is None
    assert row_mgr["cost_per_unit"] is None

    # Admin/HR with wage permission sees total_wage and cost_per_unit
    client.headers.clear()
    client.headers.update(admin_headers)
    prod_admin = await client.get(
        f"{BASE}/labour-productivity",
        params={"project_id": world.project["id"]},
    )
    assert prod_admin.status_code == 200
    row_admin = prod_admin.json()[0]
    assert row_admin["total_wage"] is not None
    assert row_admin["cost_per_unit"] is not None


async def test_shift_handover_create_list_and_acknowledge(
    client: AsyncClient, session: AsyncSession, identity: IdentityService
) -> None:
    ctx = await _setup_part_c_world(client, session, identity, with_second_supervisor=True)
    world: World = ctx["world"]
    site_id: str = ctx["site_id"]

    await post(
        client,
        f"{WF}/allocations",
        {
            "worker_id": world.worker["id"],
            "work_order_id": world.work_order["id"],
            "work_site_id": site_id,
            "start_date": (WORK_DAY - timedelta(days=5)).isoformat(),
        },
    )

    client.headers.clear()
    client.headers.update(await sign_in(client, "manager@acme.test"))

    # Mark 1 worker present so auto manpower summary reflects today's headcount
    await post(
        client,
        f"{BASE}/site-attendance",
        {
            "client_ref": str(uuid.uuid4()),
            "work_date": WORK_DAY.isoformat(),
            "project_id": world.project["id"],
            "work_site_id": site_id,
            "contractor_id": world.contractor["id"],
            "work_order_id": world.work_order["id"],
            "worker_id": world.worker["id"],
            "shift_id": world.shift["id"],
            "status": "present",
        },
    )

    # Future handover date rejected
    fut = await client.post(
        f"{SITE}/handovers",
        json={
            "project_id": world.project["id"],
            "work_site_id": site_id,
            "shift_id": world.shift["id"],
            "handover_date": (today_in("Asia/Kolkata") + timedelta(days=1)).isoformat(),
            "active_activities_summary": "Footing formwork in progress",
        },
    )
    assert fut.status_code == 422

    # Create shift handover with auto manpower summary
    handover = await post(
        client,
        f"{SITE}/handovers",
        {
            "project_id": world.project["id"],
            "work_site_id": site_id,
            "shift_id": world.shift["id"],
            "handover_date": WORK_DAY.isoformat(),
            "active_activities_summary": "North zone excavation 80% complete",
            "open_issues": "Dewatering pump #2 awaits spare hose",
        },
    )
    assert handover["status"] == "submitted"
    assert "1 present" in handover["manpower_summary"]

    # Duplicate handover blocked
    dup = await client.post(
        f"{SITE}/handovers",
        json={
            "project_id": world.project["id"],
            "work_site_id": site_id,
            "shift_id": world.shift["id"],
            "handover_date": WORK_DAY.isoformat(),
            "active_activities_summary": "Duplicate",
        },
    )
    assert dup.status_code == 409

    # Self-acknowledgement blocked
    self_ack = await client.post(
        f"{SITE}/handovers/{handover['id']}/acknowledge",
        json={"note": "Self ack"},
    )
    assert self_ack.status_code == 409

    # Incoming supervisor signs in and acknowledges
    client.headers.clear()
    client.headers.update(await sign_in(client, "supervisor2@acme.test"))

    acked = await client.post(
        f"{SITE}/handovers/{handover['id']}/acknowledge",
        json={"note": "Night crew briefed and pump scheduled"},
    )
    assert acked.status_code == 200, acked.text
    ack_data = acked.json()
    assert ack_data["status"] == "acknowledged"
    assert ack_data["incoming_name"] == "Incoming Supervisor"
    assert ack_data["acknowledgement_note"] == "Night crew briefed and pump scheduled"

    # Double acknowledge blocked
    twice = await client.post(
        f"{SITE}/handovers/{handover['id']}/acknowledge",
        json={"note": "Again"},
    )
    assert twice.status_code == 409

    listed = await client.get(
        f"{SITE}/handovers",
        params={"project_id": world.project["id"], "status": "acknowledged"},
    )
    assert listed.status_code == 200
    assert listed.json()["total"] == 1


async def test_site_locations_and_activities_crud(
    client: AsyncClient, session: AsyncSession, identity: IdentityService
) -> None:
    ctx = await _setup_part_c_world(client, session, identity)
    world: World = ctx["world"]
    site_id: str = ctx["site_id"]

    # Switch to site manager (holds hrms:allocation_manage + active assignment on Cedar)
    client.headers.clear()
    client.headers.update(await sign_in(client, "manager@acme.test"))

    # Empty location rejected (422)
    empty_loc = await client.post(
        f"{SITE}/locations",
        json={"work_site_id": site_id, "tower": "   ", "floor": None, "zone": ""},
    )
    assert empty_loc.status_code == 422

    loc = await post(
        client,
        f"{SITE}/locations",
        {"work_site_id": site_id, "tower": "Tower C", "floor": "3", "zone": "West"},
    )
    assert loc["label"] == "Tower C / 3 / West"

    dup_loc = await client.post(
        f"{SITE}/locations",
        json={"work_site_id": site_id, "tower": "Tower C", "floor": "3", "zone": "West"},
    )
    assert dup_loc.status_code == 409

    patched_loc = await client.patch(
        f"{SITE}/locations/{loc['id']}",
        json={"zone": "East"},
    )
    assert patched_loc.status_code == 200
    assert patched_loc.json()["label"] == "Tower C / 3 / East"

    listed_locs = await client.get(f"{SITE}/locations", params={"work_site_id": site_id})
    assert listed_locs.status_code == 200
    assert any(item["id"] == loc["id"] for item in listed_locs.json())

    # Out-of-scope project blocked for activities
    oos_act = await client.post(
        f"{SITE}/activities",
        json={
            "project_id": ctx["other_project"]["id"],
            "code": "PLB-01",
            "name": "Plumbing",
            "wbs_ref": "WBS-9.1",
            "uom": "m",
            "parent_id": None,
        },
    )
    assert oos_act.status_code == 403

    act = await post(
        client,
        f"{SITE}/activities",
        {
            "project_id": world.project["id"],
            "code": "MAS-01",
            "name": "Block Masonry",
            "wbs_ref": "WBS-2.1",
            "uom": "sqm",
            "parent_id": None,
        },
    )
    assert act["status"] == "active"

    dup_act = await client.post(
        f"{SITE}/activities",
        json={
            "project_id": world.project["id"],
            "code": "MAS-01",
            "name": "Duplicate",
            "wbs_ref": None,
            "uom": "sqm",
            "parent_id": None,
        },
    )
    assert dup_act.status_code == 409

    # Cycle/self-parent rejected
    self_parent = await client.patch(
        f"{SITE}/activities/{act['id']}",
        json={"parent_id": act["id"]},
    )
    assert self_parent.status_code == 422

    child_act = await post(
        client,
        f"{SITE}/activities",
        {
            "project_id": world.project["id"],
            "code": "MAS-02",
            "name": "Internal Plastering",
            "wbs_ref": "WBS-2.2",
            "uom": "sqm",
            "parent_id": act["id"],
        },
    )
    cycle = await client.patch(
        f"{SITE}/activities/{act['id']}",
        json={"parent_id": child_act["id"]},
    )
    assert cycle.status_code == 422

    listed_acts = await client.get(f"{SITE}/activities", params={"project_id": world.project["id"]})
    assert listed_acts.status_code == 200
    assert any(item["id"] == child_act["id"] for item in listed_acts.json())
