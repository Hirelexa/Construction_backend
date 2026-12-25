"""Safety clearances, QR gate passes and daily zone safety checklists (spec 5.7, 5.14, SITE-011,
SITE-013): what HR and the site manager record, what the contractor sees, and the rules."""

import uuid
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import today_in
from app.modules.auth.service import IdentityService
from app.modules.hrms.attendance import today
from app.modules.hrms.clearance_models import WorkerGatePass, WorkerSafetyClearance
from app.modules.hrms.site_models import SiteLocation
from app.modules.hrms.workforce_models import ContractorUser, ContractorWorkerDocument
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

PASSES = f"{WF}/gate-passes"
CHECKLISTS = f"{BASE}/safety/checklists"


@pytest.fixture(params=["superuser", "restricted"])
async def client(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    identity: IdentityService,
) -> AsyncClient:
    return await make_client(request.param, client, session, app_role, identity)


def clearance_url(world: World) -> str:
    return f"{WF}/workers/{world.worker['id']}/clearance"


async def put(client: AsyncClient, url: str, body: dict[str, Any], code: int = 200) -> Any:
    response = await client.put(url, json=body)
    assert response.status_code == code, response.text
    return response.json()


async def get(client: AsyncClient, url: str, code: int = 200, **params: Any) -> Any:
    response = await client.get(url, params=params)
    assert response.status_code == code, response.text
    return response.json()


async def verified_document(client: AsyncClient, world: World) -> None:
    doc = await post(
        client,
        f"{WF}/workers/{world.worker['id']}/documents",
        {"document_type": "Identity proof", "document_number": "XXXX-1234"},
    )
    await post(
        client,
        f"{WF}/workers/{world.worker['id']}/documents/{doc['id']}/decision",
        {"approve": True},
        200,
    )


def full_clearance(world: World) -> dict[str, Any]:
    on = today()
    return {
        "project_id": world.project["id"],
        "induction_status": "passed",
        "induction_date": on.isoformat(),
        "medical_fitness": "fit",
        "medical_valid_to": (on + timedelta(days=180)).isoformat(),
        "ppe_issued": True,
        "ppe_items": ["Helmet", "Safety shoes", "Harness"],
    }


def pass_body(world: World, **extra: Any) -> dict[str, Any]:
    return {
        "worker_id": world.worker["id"],
        "project_id": world.project["id"],
        "valid_to": (today() + timedelta(days=30)).isoformat(),
        **extra,
    }


async def switch_to(client: AsyncClient, email: str) -> dict[str, str]:
    admin = dict(client.headers)
    client.headers.clear()
    client.headers.update(await sign_in(client, email))
    return admin


def back_to(client: AsyncClient, headers: dict[str, str]) -> None:
    client.headers.clear()
    client.headers.update(headers)


async def assign_manager(client: AsyncClient, project_id: str, site_id: str | None = None) -> None:
    await post(
        client,
        f"{SITE}/assignments",
        {
            "account_id": str(client.manager_account_id),  # type: ignore[attr-defined]
            "project_id": project_id,
            "work_site_id": site_id,
        },
    )


# ---- clearance ----------------------------------------------------------------------------------


async def test_a_new_worker_is_not_cleared_and_says_what_is_missing(client: AsyncClient) -> None:
    world = await build_world(client)
    # Without a project it is the project the worker is deployed on today.
    clearance = await get(client, clearance_url(world))
    assert clearance["project_id"] == world.project["id"]
    assert clearance["project_name"] == "Cedar"
    assert clearance["contractor_name"] == "Apex Masonry"
    assert clearance["readiness"] == "warning"
    assert clearance["warnings"] == [
        "documents_missing",
        "induction_pending",
        "medical_pending",
        "ppe_not_issued",
    ]
    assert clearance["gate_pass"] is None
    assert clearance["ppe_items"] == []


async def test_recording_induction_medical_ppe_and_documents_clears_the_worker(
    client: AsyncClient,
) -> None:
    world = await build_world(client)
    await verified_document(client, world)
    cleared = await put(client, clearance_url(world), full_clearance(world))
    assert cleared["readiness"] == "cleared"
    assert cleared["warnings"] == []
    assert cleared["document_compliance"] == "compliant"
    assert cleared["ppe_items"] == ["Helmet", "Safety shoes", "Harness"]
    assert cleared["ppe_issued_at"] is not None
    assert cleared["verified_by"] is not None
    first_issue = cleared["ppe_issued_at"]

    # A partial update keeps the rest; changing the items re-stamps when PPE was issued.
    more = await put(
        client,
        clearance_url(world),
        {"project_id": world.project["id"], "ppe_items": ["Helmet", "Gloves"]},
    )
    assert more["induction_status"] == "passed"
    assert more["ppe_items"] == ["Helmet", "Gloves"]
    assert more["ppe_issued_at"] >= first_issue

    # Taking PPE back clears the items, and the worker has a warning again.
    returned = await put(
        client, clearance_url(world), {"project_id": world.project["id"], "ppe_issued": False}
    )
    assert returned["ppe_items"] == []
    assert returned["ppe_issued_at"] is None
    assert returned["warnings"] == ["ppe_not_issued"]

    unfit = await put(
        client,
        clearance_url(world),
        {"project_id": world.project["id"], "medical_fitness": "unfit"},
    )
    assert "medical_unfit" in unfit["warnings"]


async def test_clearance_values_must_make_sense(client: AsyncClient) -> None:
    world = await build_world(client)
    url = clearance_url(world)
    project = world.project["id"]
    on = today()
    await put(client, url, {"project_id": project}, 422)
    await put(client, url, {"project_id": project, "induction_status": "passed"}, 422)
    await put(
        client,
        url,
        {
            "project_id": project,
            "induction_status": "passed",
            "induction_date": (on + timedelta(days=1)).isoformat(),
        },
        422,
    )
    await put(client, url, {"project_id": project, "medical_fitness": "fit"}, 422)
    await put(
        client,
        url,
        {
            "project_id": project,
            "medical_fitness": "fit",
            "medical_valid_to": (on - timedelta(days=1)).isoformat(),
        },
        422,
    )
    await put(client, url, {"project_id": project, "ppe_issued": True}, 422)
    await put(client, url, {"project_id": project, "ppe_issued": True, "ppe_items": []}, 422)
    # A project the worker was never allocated to.
    other = await post(client, PROJECTS, {"name": "Birch", "status": "active"})
    await put(client, url, {"project_id": other["id"], "induction_status": "pending"}, 422)
    # An unknown worker.
    await put(
        client,
        f"{WF}/workers/{uuid.uuid4()}/clearance",
        {"project_id": project, "induction_status": "pending"},
        404,
    )
    await get(client, f"{WF}/workers/{uuid.uuid4()}/clearance", 404)


async def test_a_worker_who_is_not_deployed_needs_a_project(client: AsyncClient) -> None:
    world = await build_world(client, allocate=False)
    await get(client, clearance_url(world), 422)
    # With a project named, the clearance is shown (all pending).
    named = await get(client, clearance_url(world), project_id=world.project["id"])
    assert named["readiness"] == "warning"


async def test_an_expired_medical_certificate_shows_as_expired(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await build_world(client)
    await put(client, clearance_url(world), full_clearance(world))
    await session.execute(
        update(WorkerSafetyClearance).values(medical_valid_to=today() - timedelta(days=1))
    )
    await session.commit()
    clearance = await get(client, clearance_url(world))
    assert clearance["medical_fitness"] == "expired"
    assert "medical_expired" in clearance["warnings"]


async def test_missing_clearance_never_blocks_allocation_or_attendance(client: AsyncClient) -> None:
    """The rule from the spec: a warning badge, not a hard block."""
    world = await build_world(client, allocate=False)
    site = await make_site(client, world)
    allocation = await post(
        client,
        f"{WF}/allocations",
        {
            "worker_id": world.worker["id"],
            "work_order_id": world.work_order["id"],
            "work_site_id": site,
            "start_date": (WORK_DAY - timedelta(days=5)).isoformat(),
        },
    )
    assert allocation["worker_id"] == world.worker["id"]
    await post(
        client,
        f"{SITE}/attendance",
        {
            "worker_id": world.worker["id"],
            "work_date": WORK_DAY.isoformat(),
            "shift_id": world.shift["id"],
            "status": "present",
        },
    )
    clearance = await get(client, clearance_url(world))
    assert clearance["readiness"] == "warning"


# ---- the readiness matrix -----------------------------------------------------------------------


async def test_the_matrix_lists_deployed_workers_and_filters(client: AsyncClient) -> None:
    world = await build_world(client)
    matrix = await get(client, f"{WF}/clearances")
    assert matrix["total"] == 1
    assert matrix["items"][0]["worker_code"] == world.worker["worker_code"]

    await verified_document(client, world)
    await put(client, clearance_url(world), full_clearance(world))
    assert (await get(client, f"{WF}/clearances", only_warnings=True))["total"] == 0
    assert (await get(client, f"{WF}/clearances", project_id=str(uuid.uuid4())))["total"] == 0
    assert (await get(client, f"{WF}/clearances", contractor_id=world.contractor["id"]))["items"][
        0
    ]["readiness"] == "cleared"


async def deployed_worker(
    client: AsyncClient, world: World, name: str, mobile: str, site: str | None = None
) -> dict[str, Any]:
    """Another verified worker of the world's contractor, deployed on its work order today."""
    worker: dict[str, Any] = await post(
        client,
        f"{WF}/workers",
        {
            "contractor_id": world.contractor["id"],
            "full_name": name,
            "trade_id": world.trade["id"],
            "mobile": mobile,
        },
    )
    await post(client, f"{WF}/workers/{worker['id']}/verify", {}, 200)
    await post(
        client,
        f"{WF}/allocations",
        {
            "worker_id": worker["id"],
            "work_order_id": world.work_order["id"],
            "work_site_id": site,
            "start_date": (WORK_DAY - timedelta(days=5)).isoformat(),
            "override_reason": "Test crew beyond the authorised manpower.",
        },
    )
    return worker


async def test_the_matrix_counts_and_pages_in_the_database(
    client: AsyncClient, session: AsyncSession
) -> None:
    """The database's idea of "cleared" must match the warnings each row shows, in every state."""
    world = await build_world(client)
    project = world.project["id"]

    async def clear(worker_id: str, **fields: Any) -> None:
        await put(
            client,
            f"{WF}/workers/{worker_id}/clearance",
            {**full_clearance(world), **fields, "project_id": project},
        )

    async def document(
        worker_id: str, *, approve: bool | None = True, expiry: str | None = None
    ) -> None:
        doc = await post(
            client,
            f"{WF}/workers/{worker_id}/documents",
            {"document_type": "Identity proof", "expiry_date": expiry},
        )
        if approve is not None:
            await post(
                client,
                f"{WF}/workers/{worker_id}/documents/{doc['id']}/decision",
                {"approve": approve},
                200,
            )

    # Ravi (the world's worker): fully cleared.
    await document(world.worker["id"])
    await clear(world.worker["id"])
    # Arun: cleared except PPE. Bala: a document waiting for HR. Chetan: no documents.
    arun = await deployed_worker(client, world, "Arun", "9000000101")
    await document(arun["id"])
    await clear(arun["id"], ppe_issued=False)
    bala = await deployed_worker(client, world, "Bala", "9000000102")
    await document(bala["id"], approve=None)
    await clear(bala["id"])
    chetan = await deployed_worker(client, world, "Chetan", "9000000103")
    await clear(chetan["id"])
    # Divya: cleared, but her document ran out yesterday.
    divya = await deployed_worker(client, world, "Divya", "9000000104")
    await document(divya["id"], expiry=(today() + timedelta(days=30)).isoformat())
    await clear(divya["id"])
    await session.execute(
        update(ContractorWorkerDocument)
        .where(ContractorWorkerDocument.worker_id == uuid.UUID(divya["id"]))
        .values(expiry_date=today_in("Asia/Kolkata") - timedelta(days=1))
    )
    # Esha: cleared, but her medical certificate ran out yesterday.
    esha = await deployed_worker(client, world, "Esha", "9000000105")
    await document(esha["id"])
    await clear(esha["id"])
    await session.execute(
        update(WorkerSafetyClearance)
        .where(WorkerSafetyClearance.worker_id == uuid.UUID(esha["id"]))
        .values(medical_valid_to=today() - timedelta(days=1))
    )
    await session.commit()

    everyone = await get(client, f"{WF}/clearances")
    assert (everyone["total"], everyone["deployed"], everyone["cleared"]) == (6, 6, 1)
    by_name = {r["worker_name"]: r["warnings"] for r in everyone["items"]}
    assert by_name == {
        "Arun": ["ppe_not_issued"],
        "Bala": ["documents_pending"],
        "Chetan": ["documents_missing"],
        "Divya": ["documents_expired"],
        "Esha": ["medical_expired"],
        "Ravi Kumar": [],
    }
    # Only the warnings: the counts of everyone stay, so "1 of 6 cleared" is still right.
    warned = await get(client, f"{WF}/clearances", only_warnings=True)
    assert (warned["total"], warned["deployed"], warned["cleared"]) == (5, 6, 1)
    names = [r["worker_name"] for r in warned["items"]]
    assert names == ["Arun", "Bala", "Chetan", "Divya", "Esha"]
    # Pages come from the database, in name order.
    second = await get(client, f"{WF}/clearances", only_warnings=True, limit=2, offset=2)
    assert [r["worker_name"] for r in second["items"]] == ["Chetan", "Divya"]
    assert second["total"] == 5
    first = await get(client, f"{WF}/clearances", limit=1)
    assert [r["worker_name"] for r in first["items"]] == ["Arun"]
    assert first["total"] == 6


async def test_a_site_manager_sees_and_changes_only_workers_at_their_sites(
    client: AsyncClient,
) -> None:
    world = await build_world(client, allocate=False)
    gate_1 = await make_site(client, world, "Gate 1")
    gate_2 = await make_site(client, world, "Gate 2")
    near = await deployed_worker(client, world, "Near", "9000000201", gate_1)
    far = await deployed_worker(client, world, "Far", "9000000202", gate_2)
    await assign_manager(client, world.project["id"], gate_1)
    admin = await switch_to(client, "manager@acme.test")
    body = {"project_id": world.project["id"], "induction_status": "pending"}

    assert (await get(client, f"{WF}/workers/{near['id']}/clearance"))["worker_name"] == "Near"
    await put(client, f"{WF}/workers/{near['id']}/clearance", body)
    # Same project, another site: not theirs.
    await get(client, f"{WF}/workers/{far['id']}/clearance", 403)
    await get(client, f"{WF}/workers/{far['id']}/clearance", 403, project_id=world.project["id"])
    await put(client, f"{WF}/workers/{far['id']}/clearance", body, 403)
    assert [r["worker_name"] for r in (await get(client, f"{WF}/clearances"))["items"]] == ["Near"]
    back_to(client, admin)
    # HR sees both.
    assert (await get(client, f"{WF}/workers/{far['id']}/clearance"))["worker_name"] == "Far"


async def test_a_medical_that_is_no_longer_fit_drops_its_valid_to_date(
    client: AsyncClient,
) -> None:
    world = await build_world(client)
    fit = await put(client, clearance_url(world), full_clearance(world))
    assert fit["medical_valid_to"] is not None
    for status in ("unfit", "pending"):
        row = await put(
            client,
            clearance_url(world),
            {
                "project_id": world.project["id"],
                "medical_fitness": status,
                "medical_valid_to": fit["medical_valid_to"],
            },
        )
        assert row["medical_fitness"] == status
        assert row["medical_valid_to"] is None
    # An expired certificate keeps the date it ran out on.
    await put(client, clearance_url(world), full_clearance(world))
    expired = await put(
        client,
        clearance_url(world),
        {"project_id": world.project["id"], "medical_fitness": "expired"},
    )
    assert expired["medical_valid_to"] is not None


# ---- gate passes --------------------------------------------------------------------------------


async def test_a_gate_pass_is_issued_scanned_and_revoked(client: AsyncClient) -> None:
    world = await build_world(client)
    issued = await post(client, PASSES, pass_body(world))
    assert issued["pass_number"].startswith("GP-")
    assert issued["status"] == "active"
    assert issued["valid_from"] == today().isoformat()
    assert len(issued["qr_token"]) >= 30
    assert issued["worker_name"] == "Ravi Kumar"
    assert issued["trade_name"] == "Mason"
    # Missing clearances do not stop the pass; they travel with it as warnings.
    assert issued["readiness"] == "warning"
    assert "induction_pending" in issued["warnings"]

    await post(client, PASSES, pass_body(world), 409)

    scanned = await get(client, f"{PASSES}/scan/{issued['qr_token']}")
    assert scanned["id"] == issued["id"]
    await get(client, f"{PASSES}/scan/not-a-token", 404)
    assert (await get(client, f"{PASSES}/{issued['id']}"))["pass_number"] == issued["pass_number"]
    await get(client, f"{PASSES}/{uuid.uuid4()}", 404)

    clearance = await get(client, clearance_url(world))
    assert clearance["gate_pass"]["pass_number"] == issued["pass_number"]

    await post(client, f"{PASSES}/{issued['id']}/revoke", {"reason": "no"}, 422)
    revoked = await post(
        client, f"{PASSES}/{issued['id']}/revoke", {"reason": "Left the site."}, 200
    )
    assert revoked["status"] == "revoked"
    assert revoked["revoke_reason"] == "Left the site."
    assert revoked["revoked_at"] is not None
    await post(client, f"{PASSES}/{issued['id']}/revoke", {"reason": "Again please."}, 409)
    await post(client, f"{PASSES}/{uuid.uuid4()}/revoke", {"reason": "Unknown one."}, 404)

    # Once revoked, a new pass can be issued.
    again = await post(client, PASSES, pass_body(world))
    assert again["pass_number"] != issued["pass_number"]


async def test_gate_pass_rules(client: AsyncClient) -> None:
    world = await build_world(client)
    on = today()
    await post(
        client, PASSES, pass_body(world, valid_from=(on - timedelta(days=1)).isoformat()), 422
    )
    await post(
        client,
        PASSES,
        pass_body(
            world,
            valid_from=(on + timedelta(days=5)).isoformat(),
            valid_to=(on + timedelta(days=1)).isoformat(),
        ),
        422,
    )
    await post(
        client, PASSES, pass_body(world, valid_to=(on + timedelta(days=400)).isoformat()), 422
    )
    await post(client, PASSES, pass_body(world, worker_id=str(uuid.uuid4())), 404)
    await post(client, PASSES, pass_body(world, work_site_id=str(uuid.uuid4())), 404)
    other = await post(client, PROJECTS, {"name": "Birch", "status": "active"})
    # Not allocated to that project.
    await post(client, PASSES, pass_body(world, project_id=other["id"]), 422)
    # A site of another project.
    birch_site = await client.post(
        f"{BASE}/work-sites",
        json={"project_id": other["id"], "name": "Birch gate", "latitude": 12.9, "longitude": 77.5},
    )
    assert birch_site.status_code == 201, birch_site.text
    await post(client, PASSES, pass_body(world, work_site_id=birch_site.json()["id"]), 404)
    # A blocked worker gets no pass.
    await post(
        client,
        f"{WF}/workers/{world.worker['id']}/block",
        {"reason": "Fake documents found."},
        200,
    )
    await post(client, PASSES, pass_body(world), 422)


async def test_a_pass_on_a_named_site_and_the_list_filters(client: AsyncClient) -> None:
    world = await build_world(client)
    site = await make_site(client, world)
    issued = await post(client, PASSES, pass_body(world, work_site_id=site))
    assert issued["work_site_name"] == "Gate 1"

    everything = await get(client, PASSES)
    assert [p["id"] for p in everything["items"]] == [issued["id"]]
    for params, expected in (
        ({"pass_status": "active"}, 1),
        ({"pass_status": "revoked"}, 0),
        ({"pass_status": "expired"}, 0),
        ({"worker_id": world.worker["id"]}, 1),
        ({"contractor_id": world.contractor["id"]}, 1),
        ({"contractor_id": str(uuid.uuid4())}, 0),
        ({"project_id": world.project["id"]}, 1),
    ):
        assert (await get(client, PASSES, **params))["total"] == expected, params


async def test_a_lapsed_pass_shows_as_expired_and_makes_room_for_a_new_one(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await build_world(client)
    issued = await post(client, PASSES, pass_body(world))
    await session.execute(
        update(WorkerGatePass).values(
            valid_from=today() - timedelta(days=10), valid_to=today() - timedelta(days=1)
        )
    )
    await session.commit()
    assert (await get(client, f"{PASSES}/{issued['id']}"))["status"] == "expired"
    assert (await get(client, PASSES, pass_status="expired"))["total"] == 1
    assert (await get(client, PASSES, pass_status="active"))["total"] == 0
    assert (await get(client, clearance_url(world)))["gate_pass"]["status"] == "expired"
    await post(client, f"{PASSES}/{issued['id']}/revoke", {"reason": "Already over."}, 409)
    renewed = await post(client, PASSES, pass_body(world))
    assert renewed["status"] == "active"
    assert (await get(client, f"{PASSES}/{issued['id']}"))["status"] == "expired"


# ---- the site manager's scope -------------------------------------------------------------------


async def test_a_site_manager_works_only_on_their_projects(client: AsyncClient) -> None:
    world = await build_world(client)
    site = await make_site(client, world)
    other = await post(client, PROJECTS, {"name": "Birch", "status": "active"})
    other_site = await client.post(
        f"{BASE}/work-sites",
        json={"project_id": other["id"], "name": "Birch gate", "latitude": 12.9, "longitude": 77.5},
    )
    birch_site = other_site.json()["id"]
    hr_checklist = await post(
        client,
        CHECKLISTS,
        {
            "project_id": other["id"],
            "work_site_id": birch_site,
            "check_date": today().isoformat(),
            "checklist_title": "Birch scaffolding",
            "items": [{"item": "Toe boards fixed", "status": "pass"}],
        },
    )
    await assign_manager(client, world.project["id"])
    admin = await switch_to(client, "manager@acme.test")

    cleared = await put(client, clearance_url(world), full_clearance(world))
    assert cleared["induction_status"] == "passed"
    issued = await post(client, PASSES, pass_body(world, work_site_id=site))
    assert (await get(client, f"{WF}/clearances"))["total"] == 1
    assert (await get(client, PASSES))["total"] == 1

    # Another project is out of reach.
    await put(
        client,
        clearance_url(world),
        {"project_id": other["id"], "induction_status": "pending"},
        403,
    )
    await post(
        client,
        CHECKLISTS,
        {
            "project_id": other["id"],
            "work_site_id": birch_site,
            "check_date": today().isoformat(),
            "checklist_title": "Not mine",
            "items": [{"item": "Barricades", "status": "pass"}],
        },
        403,
    )
    listed = await get(client, CHECKLISTS)
    assert hr_checklist["id"] not in [c["id"] for c in listed["items"]]

    back_to(client, admin)
    # HR sees both projects' checklists and the manager's pass.
    assert (await get(client, CHECKLISTS))["total"] == 1
    assert (await get(client, f"{PASSES}/{issued['id']}"))["issued_by"] is not None


async def test_a_site_scoped_manager_does_not_see_other_sites(client: AsyncClient) -> None:
    world = await build_world(client)
    gate_1 = await make_site(client, world, "Gate 1")
    gate_2 = await make_site(client, world, "Gate 2")
    pass_2 = await post(client, PASSES, pass_body(world, work_site_id=gate_2))
    await assign_manager(client, world.project["id"], gate_1)
    admin = await switch_to(client, "manager@acme.test")
    assert (await get(client, PASSES))["total"] == 0
    await get(client, f"{PASSES}/{pass_2['id']}", 404)
    await get(client, f"{PASSES}/scan/{pass_2['qr_token']}", 404)
    await post(client, f"{PASSES}/{pass_2['id']}/revoke", {"reason": "Not my gate."}, 404)
    back_to(client, admin)


async def test_people_without_the_permission_cannot_manage_clearances(
    client: AsyncClient,
) -> None:
    world = await build_world(client)
    admin = await switch_to(client, "viewer@acme.test")
    await put(client, clearance_url(world), full_clearance(world), 403)
    await post(client, PASSES, pass_body(world), 403)
    back_to(client, admin)


# ---- the contractor's view ----------------------------------------------------------------------


async def test_the_contractor_sees_its_own_passes_and_clearances(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await build_world(client)
    issued = await post(client, PASSES, pass_body(world))
    # HR is not a contractor login.
    await get(client, f"{BASE}/contractor/gate-passes", 403)

    admin = await switch_to(client, "contractor@acme.test")
    # Not linked to a contractor yet.
    await get(client, f"{BASE}/contractor/gate-passes", 403)
    back_to(client, admin)
    session.add(
        ContractorUser(
            contractor_id=uuid.UUID(world.contractor["id"]),
            account_id=client.contractor_account_id,  # type: ignore[attr-defined]
            organization_id=client.acme_id,  # type: ignore[attr-defined]
        )
    )
    await session.commit()
    other = await post(
        client, f"{BASE}/labour/contractors", {"name": "Other Works", "trade": "Shuttering"}
    )
    admin = await switch_to(client, "contractor@acme.test")

    passes = await get(client, f"{BASE}/contractor/gate-passes")
    assert [p["pass_number"] for p in passes["items"]] == [issued["pass_number"]]
    assert passes["items"][0]["qr_token"] == issued["qr_token"]
    assert (await get(client, f"{BASE}/contractor/gate-passes", pass_status="revoked"))[
        "total"
    ] == 0
    clearances = await get(client, f"{BASE}/contractor/clearances")
    assert clearances["items"][0]["gate_pass"]["pass_number"] == issued["pass_number"]
    assert clearances["items"][0]["readiness"] == "warning"
    # Read only.
    await post(client, PASSES, pass_body(world), 403)
    await put(client, clearance_url(world), full_clearance(world), 403)
    assert other["id"] != world.contractor["id"]
    back_to(client, admin)


async def add_location(session: AsyncSession, client: AsyncClient, site: str, **place: str) -> str:
    row = SiteLocation(
        organization_id=client.acme_id,  # type: ignore[attr-defined]
        work_site_id=uuid.UUID(site),
        **place,
    )
    session.add(row)
    await session.commit()
    return str(row.id)


# ---- locations and zone checklists --------------------------------------------------------------


async def test_a_checklist_with_a_failure_needs_action_and_names_its_owner(
    client: AsyncClient, session: AsyncSession
) -> None:
    world = await build_world(client)
    site = await make_site(client, world)
    tower = {"id": await add_location(session, client, site, tower="B")}
    on = today().isoformat()
    body = {
        "project_id": world.project["id"],
        "work_site_id": site,
        "location_id": tower["id"],
        "check_date": on,
        "checklist_title": "Tower B daily safety walk",
        "items": [
            {"item": "Edge protection in place", "status": "pass"},
            {
                "item": "Lift shaft covered",
                "status": "fail",
                "owner": "Suresh (Apex Masonry)",
                "corrective_action": "Fix plywood cover before noon.",
            },
        ],
    }
    checklist = await post(client, CHECKLISTS, body)
    assert checklist["overall_status"] == "action_required"
    assert checklist["failed_items"] == 1
    assert checklist["location_label"] == "B"
    assert checklist["work_site_name"] == "Gate 1"
    assert checklist["project_name"] == "Cedar"
    assert checklist["submitted_by_name"] == "Workforce Test User"
    assert checklist["items"][1]["owner"] == "Suresh (Apex Masonry)"

    all_clear = await post(
        client,
        CHECKLISTS,
        {
            **body,
            "location_id": None,
            "checklist_title": "Site entry",
            "items": [{"item": "Gate register kept", "status": "pass"}],
        },
    )
    assert all_clear["overall_status"] == "pass"
    assert all_clear["location_label"] is None

    for params, expected in (
        ({}, 2),
        ({"overall_status": "action_required"}, 1),
        ({"overall_status": "pass"}, 1),
        ({"project_id": world.project["id"]}, 2),
        ({"work_site_id": site}, 2),
        ({"date_from": on, "date_to": on}, 2),
        ({"date_to": (today() - timedelta(days=1)).isoformat()}, 0),
    ):
        assert (await get(client, CHECKLISTS, **params))["total"] == expected, params


async def test_checklist_rules(client: AsyncClient, session: AsyncSession) -> None:
    world = await build_world(client)
    site = await make_site(client, world)
    other_site = await make_site(client, world, "Gate 2")
    elsewhere = {"id": await add_location(session, client, other_site, zone="Ramp")}
    good = {
        "project_id": world.project["id"],
        "work_site_id": site,
        "check_date": today().isoformat(),
        "checklist_title": "Daily walk",
        "items": [{"item": "Housekeeping", "status": "pass"}],
    }
    # A failure without an owner and a corrective action.
    await post(
        client, CHECKLISTS, {**good, "items": [{"item": "Housekeeping", "status": "fail"}]}, 422
    )
    await post(client, CHECKLISTS, {**good, "items": []}, 422)
    await post(
        client,
        CHECKLISTS,
        {**good, "check_date": (today() + timedelta(days=1)).isoformat()},
        422,
    )
    await post(client, CHECKLISTS, {**good, "work_site_id": str(uuid.uuid4())}, 404)
    await post(client, CHECKLISTS, {**good, "location_id": elsewhere["id"]}, 404)
    other = await post(client, PROJECTS, {"name": "Birch", "status": "active"})
    await post(client, CHECKLISTS, {**good, "project_id": other["id"]}, 404)


async def test_the_matrix_and_gate_passes_can_be_searched(client: AsyncClient) -> None:
    world = await build_world(client)
    other = await deployed_worker(client, world, "Mohan Lal", "9123400011")
    ravi_pass = await post(client, PASSES, pass_body(world))
    await post(client, PASSES, pass_body(world, worker_id=other["id"]))

    async def names(url: str, q: str) -> list[str]:
        return [r["worker_name"] for r in (await get(client, url, q=q))["items"]]

    matrix = f"{WF}/clearances"
    assert await names(matrix, "ravi") == ["Ravi Kumar"]
    assert await names(matrix, other["worker_code"]) == ["Mohan Lal"]
    assert await names(matrix, "91234 00011") == ["Mohan Lal"]
    found = await get(client, matrix, q="mohan")
    # The counts follow the search, so "N of M cleared" is about what is listed.
    assert (found["total"], found["deployed"]) == (1, 1)
    assert await names(matrix, "nobody") == []

    assert await names(PASSES, ravi_pass["pass_number"]) == ["Ravi Kumar"]
    assert await names(PASSES, "mohan") == ["Mohan Lal"]
    assert await names(PASSES, "nobody") == []
    assert (await get(client, PASSES, 422, q="x" * 61))["error"]["code"] == "validation_error"
