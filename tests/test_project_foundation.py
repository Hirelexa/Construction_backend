"""Project foundation: the land, legal and approval registers and the summary of the pages.

Each test runs as the superuser and as a plain role, where row level security really applies.
"""

from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tenancy import clear_bindings
from app.modules.auth.service import IdentityService
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.support import GOOD_PASSWORD, SYSTEM

ADMIN, PM, VIEWER, BETA = inv.ADMIN, inv.PM, inv.VIEWER, inv.BETA
call, ok = inv.call, inv.ok

PARCEL: dict[str, Any] = {
    "survey_number": "Survey 118/A",
    "village": "Kokapet",
    "area_sqm": "8500",
    "net_developable_sqm": "7350",
    "acquisition_type": "joint_development",
    "acquisition_date": "2025-08-10",
    "acquisition_cost": "45000000",
    "registration_number": "REG-118-A",
    "title_status": "verified",
    "encumbrance_status": "clear",
    "conversion_status": "approved",
    "boundary_north": "Internal access road",
}
APPROVAL: dict[str, Any] = {
    "name": "Land-use permission",
    "authority": "Revenue Department",
    "category": "land",
    "applicability": "required",
    "target_date": "2026-09-10",
    "status": "approved",
    "government_fee": "12500.50",
}


@pytest.fixture
async def world(identity: IdentityService) -> None:
    acme = await identity.create_organization("Acme Builders", SYSTEM)
    beta = await identity.create_organization("Beta Builders", SYSTEM)
    for org, role, email in (
        (acme, "Administrator", ADMIN),
        (acme, "Project manager", PM),
        (acme, "Viewer", VIEWER),
        (beta, "Administrator", BETA),
    ):
        await identity.create_user(
            org.id, role_name=role, email=email, name=email.split("@")[0].title() + " Person",
            password=GOOD_PASSWORD, context=SYSTEM,
        )  # fmt: skip


@pytest.fixture(params=["superuser", "restricted"])
async def api(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    world: None,
) -> AsyncClient:
    inv._TOKENS.clear()
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    return client


async def new_project(api: AsyncClient, name: str = "Fernet", who: str = ADMIN) -> str:
    created = await ok(await call(api, "POST", "/projects", who, json={"name": name}), 201)
    return str(created["id"])


async def add(
    api: AsyncClient, pid: str, path: str, body: dict[str, Any], who: str | None = ADMIN
) -> Response:
    return await call(api, "POST", f"/projects/{pid}/{path}", who, json=body)


async def parcel(api: AsyncClient, pid: str, **over: Any) -> dict[str, Any]:
    made: dict[str, Any] = await ok(await add(api, pid, "land-parcels", {**PARCEL, **over}), 201)
    return made


async def approval(api: AsyncClient, pid: str, **over: Any) -> dict[str, Any]:
    made: dict[str, Any] = await ok(await add(api, pid, "approvals", {**APPROVAL, **over}), 201)
    return made


def owner_body(parcel_id: str, **over: Any) -> dict[str, Any]:
    return {
        "parcel_id": parcel_id,
        "name": "William Parker",
        "ownership_type": "individual",
        "share_percent": "60",
        "settlement_status": "settled",
        "consideration_type": "area_share",
        **over,
    }


async def bodies(api: AsyncClient, pid: str) -> dict[str, tuple[dict[str, Any], str | None]]:
    """A valid body for every register and the code its records start with."""
    p = await parcel(api, pid)
    a = await approval(api, pid)
    t = await tower(api, pid)
    kind = await flat_type(api, pid)
    spec = await ok(await add(api, pid, "specification-items", SPEC), 201)
    return {
        "land-parcels": ({**PARCEL, "survey_number": "Survey 200"}, "LP-002"),
        "land-owners": (owner_body(p["id"]), "OW-001"),
        "land-documents": (
            {"category": "title_deed", "title": "Title deed", "parcel_id": p["id"]},
            None,
        ),
        "legal-records": (
            {"title": "Title due diligence", "category": "Title verification", "owner": "Sarah"},
            "LEG-001",
        ),
        "legal-risks": (
            {"title": "Mortgage on parcel", "risk_type": "mortgage", "parcel_id": p["id"]},
            "RISK-001",
        ),
        "legal-obligations": ({"title": "Registered JDA copy"}, "OBL-001"),
        "approvals": ({**APPROVAL, "name": "Fire safety", "category": "fire_safety"}, "APP-002"),
        "approval-follow-ups": ({"title": "Reply to query", "approval_id": a["id"]}, "FU-001"),
        "area-statement": ({"name": "Gross plot area", "proposed_sqm": "18500"}, "AR-001"),
        "floor-configuration": (
            {"tower_id": t["id"], "name": "Ground floor", "floor_type": "residential"},
            "FL-001",
        ),
        "design-deliverables": (
            {"name": "Architectural GFC set", "discipline": "Architectural", "revision": "R1"},
            "DES-001",
        ),
        "design-freezes": ({"name": "Architectural freeze", "scope": "All towers"}, "DF-001"),
        "specification-groups": ({"name": "Masonry", "default_uom": "cum"}, "SG-001"),
        "specification-items": ({**SPEC, "name": "Fly-ash bricks"}, "SPC-002"),
        "boq-mappings": (
            {"specification_id": spec["id"], "boq_reference": "BOQ-2.1", "status": "linked"},
            "BOQ-001",
        ),
        "room-schedules": ({"unit_type_id": kind["id"], "name": "Living room"}, "RM-001"),
        "unit-configurations": ({"unit_type_id": kind["id"], "bathrooms": 2}, "UC-001"),
        "opening-schedules": (
            {"name": "D1", "opening_type": "door", "width_mm": 900, "height_mm": 2100},
            "OP-001",
        ),
    }


REGISTERS = [
    "land-parcels",
    "land-owners",
    "land-documents",
    "legal-records",
    "legal-risks",
    "legal-obligations",
    "approvals",
    "approval-follow-ups",
    "area-statement",
    "floor-configuration",
    "design-deliverables",
    "design-freezes",
    "specification-groups",
    "specification-items",
    "boq-mappings",
    "room-schedules",
    "opening-schedules",
    "unit-configurations",
]

SPEC: dict[str, Any] = {
    "name": "M25 concrete",
    "spec_group": "Concrete",
    "grade_material": "M25",
    "standard": "IS 456",
    "uom": "cum",
}


async def flat_type(api: AsyncClient, pid: str, name: str = "2 BHK") -> dict[str, Any]:
    made: dict[str, Any] = await ok(
        await call(api, "POST", f"/projects/{pid}/unit-types", json={"name": name, "bedrooms": 2}),
        201,
    )
    return made


async def schedule(api: AsyncClient, pid: str, kind: dict[str, Any]) -> None:
    """A room and an opening for a flat type, which is what its configuration needs to be approved."""
    await ok(
        await add(
            api, pid, "room-schedules",
            {"unit_type_id": kind["id"], "name": "Living room", "floor_area_sqm": "20", "status": "approved"},
        ),
        201,
    )  # fmt: skip
    await ok(
        await add(
            api, pid, "opening-schedules",
            {"unit_type_id": kind["id"], "name": "D1", "opening_type": "door",
             "width_mm": 900, "height_mm": 2100, "status": "approved"},
        ),
        201,
    )  # fmt: skip


# --- every register: add, list, replace, remove --------------------------------------------------


@pytest.mark.parametrize("path", REGISTERS)
async def test_a_register_adds_lists_replaces_and_removes(api: AsyncClient, path: str) -> None:
    pid = await new_project(api)
    body, code = (await bodies(api, pid))[path]
    made = await ok(await add(api, pid, path, body), 201)
    assert made.get("code") == code
    url = f"/projects/{pid}/{path}"
    listed = await ok(await call(api, "GET", url))
    assert made["id"] in {row["id"] for row in listed["items"]}
    changed = {**body, "title": "Renamed"} if "title" in body else {**body, "name": "Renamed"}
    if path == "land-parcels":
        changed = {**body, "village": "Renamed"}
    if path == "boq-mappings":
        changed = {**body, "boq_reference": "Renamed"}
    if path == "unit-configurations":
        changed = {**body, "target_segment": "Renamed"}
    replaced = await ok(await call(api, "PUT", f"{url}/{made['id']}", json=changed))
    assert replaced["id"] == made["id"]
    assert "Renamed" in replaced.values()
    assert (await call(api, "DELETE", f"{url}/{made['id']}")).status_code == 204
    after = await ok(await call(api, "GET", url))
    assert made["id"] not in {row["id"] for row in after["items"]}
    assert (await call(api, "DELETE", f"{url}/{made['id']}")).status_code == 404


@pytest.mark.parametrize("path", REGISTERS)
async def test_a_register_is_for_those_who_manage_projects(api: AsyncClient, path: str) -> None:
    pid = await new_project(api)
    body, _ = (await bodies(api, pid))[path]
    url = f"/projects/{pid}/{path}"
    for who in (PM, VIEWER):
        assert (await call(api, "GET", url, who)).status_code == 403
        assert (await add(api, pid, path, body, who)).status_code == 403
        assert (await call(api, "PUT", f"{url}/{pid}", who, json=body)).status_code == 403
        assert (await call(api, "DELETE", f"{url}/{pid}", who)).status_code == 403
    assert (await call(api, "GET", url, None)).status_code == 401
    # Another organization's project is not found, whoever asks.
    assert (await call(api, "GET", url, BETA)).status_code == 404
    assert (await add(api, pid, path, body, BETA)).status_code == 404


async def test_records_of_one_project_stay_out_of_another(api: AsyncClient) -> None:
    first = await new_project(api, "Cedar")
    second = await new_project(api, "Maple")
    made = await parcel(api, first)
    assert (await ok(await call(api, "GET", f"/projects/{second}/land-parcels")))["total"] == 0
    other = f"/projects/{second}/land-parcels/{made['id']}"
    assert (await call(api, "PUT", other, json=PARCEL)).status_code == 404
    assert (await call(api, "DELETE", other)).status_code == 404


async def test_planning_cost_codes_seed_and_summary(api: AsyncClient) -> None:
    pid = await new_project(api)
    defaults = await ok(await call(api, "GET", f"/projects/{pid}/feasibility-scenarios/defaults"))
    assert Decimal(defaults["saleable_area_sqft"]) == 0
    cost_code = await ok(
        await add(
            api,
            pid,
            "cost-codes",
            {"code": "TEST01", "name": "Temporary works", "cost_type": "direct"},
        ),
        201,
    )
    seeded = await ok(await call(api, "POST", f"/projects/{pid}/cost-codes/seed-standard"))
    assert seeded["created"] > 0
    repeated = await ok(await call(api, "POST", f"/projects/{pid}/cost-codes/seed-standard"))
    listed = (await ok(await call(api, "GET", f"/projects/{pid}/cost-codes?limit=100")))["items"]
    order = [(row["sort_order"], row["code"]) for row in listed]
    assert order == sorted(order)
    assert repeated["created"] == 0
    assert repeated["skipped"] == seeded["created"]

    package = await ok(
        await add(
            api,
            pid,
            "wbs-packages",
            {"wbs_code": "1", "name": "Site preparation", "cost_code_id": cost_code["id"]},
        ),
        201,
    )
    assert package["cost_code_id"] == cost_code["id"]
    wbs = f"/projects/{pid}/wbs-packages"
    assert (await ok(await call(api, "GET", f"{wbs}?status=draft")))["total"] == 1
    assert (await ok(await call(api, "GET", f"{wbs}?status=approved")))["total"] == 0
    await ok(
        await add(
            api,
            pid,
            "schedule-activities",
            {
                "name": "Prepare the site",
                "wbs_package_id": package["id"],
                "planned_start": "2026-01-01",
                "planned_finish": "2026-01-02",
                "duration_days": 2,
            },
        ),
        201,
    )
    baseline = await ok(
        await call(
            api,
            "POST",
            f"/projects/{pid}/schedule-baselines",
            json={"version": "V1.0"},
        ),
        201,
    )
    baseline = await ok(
        await call(api, "POST", f"/projects/{pid}/schedule-baselines/{baseline['id']}/submit")
    )
    assert baseline["status"] == "awaiting_approval"
    approved = await ok(
        await call(api, "POST", f"/projects/{pid}/schedule-baselines/{baseline['id']}/approve")
    )
    assert approved["status"] == "approved"
    assert len(approved["snapshot"]["activities"]) == 1
    commercial_rule = await ok(
        await add(
            api,
            pid,
            "commercial-rules",
            {
                "base_rate_per_sqft": "5000.00",
                "components": [
                    {
                        "code": "GST",
                        "label": "GST",
                        "calc_type": "percent",
                        "rate_or_amount": "5.00",
                        "tax_applicability": "taxable",
                    }
                ],
            },
        ),
        201,
    )
    assert commercial_rule["components"][0]["number"] == 1
    summary = await ok(await call(api, "GET", f"/projects/{pid}/planning-summary"))
    assert summary["construction_planning"]["records"] == 2
    assert summary["construction_planning"]["status"] == "complete"
    assert summary["construction_planning"]["kpis"]["activities"] == 1
    assert summary["cost_codes_finance"]["records"] >= seeded["created"] + 1
    assert summary["cost_codes_finance"]["kpis"]["cost_codes"] == seeded["created"] + 1
    assert summary["property_inventory"]["status"] == "not_started"
    assert summary["commercial_mortgage"]["status"] == "in_progress"
    assert summary["commercial_mortgage"]["kpis"]["charge_types"] == 1


async def test_mortgage_partial_release_updates_unit_flags(api: AsyncClient) -> None:
    site = await inv.build_site(api, code="mortgage")
    unit_ids = [site.units["A-0101"], site.units["A-0102"]]
    mortgage = await ok(
        await add(
            api,
            site.project,
            "mortgages",
            {
                "purpose": "Construction finance",
                "lender": "Example Bank",
                "unit_ids": unit_ids,
                "release_condition": "Repayment of the associated loan",
                "status": "active",
            },
        ),
        201,
    )
    assert set(mortgage["unit_ids"]) == set(unit_ids)
    assert mortgage["unit_scope"] == "Tower A \u2022 2 units"
    summary = await ok(await call(api, "GET", site.path("/planning-summary")))
    assert summary["property_inventory"]["status"] != "not_started"
    assert summary["property_inventory"]["kpis"]["mortgaged_units"] == 2
    assert summary["commercial_mortgage"]["kpis"]["mortgage_blocks"] == 2
    for unit_id in unit_ids:
        detail = await ok(await call(api, "GET", site.path(f"/units/{unit_id}")))
        assert detail["is_mortgaged"] is True
        assert detail["inventory_number"] > 0
        assert detail["mortgage_state"] == "mortgaged"

    filtered = await ok(await call(api, "GET", site.path("/units?mortgage_state=mortgaged")))
    assert set(unit_ids) <= {row["id"] for row in filtered["items"]}

    released = await ok(
        await call(
            api,
            "POST",
            site.path(f"/mortgages/{mortgage['id']}/release"),
            json={"release_date": "2026-06-01", "unit_ids": [unit_ids[0]]},
        )
    )
    assert released["unit_ids"] == [unit_ids[1]]
    first = await ok(await call(api, "GET", site.path(f"/units/{unit_ids[0]}")))
    second = await ok(await call(api, "GET", site.path(f"/units/{unit_ids[1]}")))
    assert first["is_mortgaged"] is False
    assert second["is_mortgaged"] is True


async def test_ownership_allocation_counts_its_units(api: AsyncClient) -> None:
    site = await inv.build_site(api, code="owners")
    body = {"name": "Landowner share", "owner_type": "landowner", "share_percent": "40.00"}
    landowner = await ok(await add(api, site.project, "ownership-allocations", body), 201)
    assert landowner["unit_count"] == 0
    await ok(
        await call(
            api,
            "PATCH",
            site.path(f"/units/{site.units['A-0101']}/details"),
            json={"allocation": "landowner"},
        )
    )
    listed = await ok(await call(api, "GET", site.path("/ownership-allocations")))
    assert listed["items"][0]["unit_count"] == 1  # no unit links yet: counted by allocation
    unit = await ok(await call(api, "GET", site.path(f"/units/{site.units['A-0102']}")))
    await ok(
        await call(
            api,
            "PATCH",
            site.path(f"/units/{unit['id']}"),
            json={"ownership_allocation_id": landowner["id"], "version": unit["version"]},
        )
    )
    listed = await ok(await call(api, "GET", site.path("/ownership-allocations")))
    assert listed["items"][0]["unit_count"] == 1  # now only the linked unit


# --- numbers and money ---------------------------------------------------------------------------


async def test_numbers_count_up_in_each_project(api: AsyncClient) -> None:
    first = await new_project(api, "Cedar")
    second = await new_project(api, "Maple")
    codes = [(await parcel(api, first))["code"] for _ in range(3)]
    assert codes == ["LP-001", "LP-002", "LP-003"]
    assert (await parcel(api, second))["code"] == "LP-001"
    middle = (await ok(await call(api, "GET", f"/projects/{first}/land-parcels")))["items"][1]
    await call(api, "DELETE", f"/projects/{first}/land-parcels/{middle['id']}")
    assert (await parcel(api, first))["code"] == "LP-004"  # a number is never given twice


async def test_money_and_areas_are_exact_text(api: AsyncClient) -> None:
    pid = await new_project(api)
    made = await parcel(api, pid, acquisition_cost="45000000.10", area_sqm="8500.55")
    assert made["acquisition_cost"] == "45000000.10"
    assert made["area_sqm"] == "8500.55"
    assert (await approval(api, pid))["government_fee"] == "12500.50"


# --- rules ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "over",
    [
        {"area_sqm": "0"},
        {"area_sqm": "-5"},
        {"net_developable_sqm": "9000"},
        {"survey_number": "  "},
        {"acquisition_type": "gift"},
        {"title_status": "great"},
        {"acquisition_cost": "-1"},
        {"area_sqm": "12.345"},
        {"surprise": 1},
    ],
)
async def test_a_bad_parcel_is_refused(api: AsyncClient, over: dict[str, Any]) -> None:
    pid = await new_project(api)
    response = await add(api, pid, "land-parcels", {**PARCEL, **over})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "validation_error"


async def test_a_parcel_needs_its_area_and_kind_but_little_else(api: AsyncClient) -> None:
    pid = await new_project(api)
    minimal = {"survey_number": "S-1", "area_sqm": "100", "acquisition_type": "purchase"}
    made = await ok(await add(api, pid, "land-parcels", minimal), 201)
    assert made["title_status"] == "pending"
    assert made["village"] is None
    assert (await add(api, pid, "land-parcels", {"survey_number": "S-2"})).status_code == 422


async def test_owners_cannot_hold_more_than_the_whole_parcel(api: AsyncClient) -> None:
    pid = await new_project(api)
    p = await parcel(api, pid)
    first = await ok(await add(api, pid, "land-owners", owner_body(p["id"])), 201)
    second = await ok(
        await add(api, pid, "land-owners", owner_body(p["id"], name="Olivia", share_percent="40")),
        201,
    )
    refused = await add(
        api, pid, "land-owners", owner_body(p["id"], name="Third", share_percent="1")
    )
    assert refused.status_code == 422
    assert "100%" in refused.json()["error"]["message"]
    url = f"/projects/{pid}/land-owners/{first['id']}"
    # The owner's own share does not count against itself when the record is replaced.
    same = owner_body(p["id"], share_percent="60", contact="Ravi")
    assert (await call(api, "PUT", url, json=same)).status_code == 200
    more = owner_body(p["id"], share_percent="61")
    assert (await call(api, "PUT", url, json=more)).status_code == 422
    assert (
        await call(api, "DELETE", f"/projects/{pid}/land-owners/{second['id']}")
    ).status_code == 204
    assert (await call(api, "PUT", url, json=more)).status_code == 200


@pytest.mark.parametrize("share", ["0", "-1", "100.01", "abc"])
async def test_an_owner_share_is_a_percentage(api: AsyncClient, share: str) -> None:
    pid = await new_project(api)
    p = await parcel(api, pid)
    response = await add(api, pid, "land-owners", owner_body(p["id"], share_percent=share))
    assert response.status_code == 422


async def test_a_record_cannot_point_at_another_projects_parcel_or_approval(
    api: AsyncClient,
) -> None:
    first = await new_project(api, "Cedar")
    second = await new_project(api, "Maple")
    p = await parcel(api, first)
    a = await approval(api, first)
    for path, body in (
        ("land-owners", owner_body(p["id"])),
        ("land-documents", {"category": "survey_plan", "title": "Plan", "parcel_id": p["id"]}),
        ("legal-risks", {"title": "Case", "risk_type": "litigation", "parcel_id": p["id"]}),
        ("approval-follow-ups", {"title": "Chase", "approval_id": a["id"]}),
    ):
        response = await add(api, second, path, body)
        assert response.status_code == 422, path
        assert "not part of this project" in response.json()["error"]["message"]
    nothing = "00000000-0000-0000-0000-000000000000"
    assert (await add(api, first, "land-owners", owner_body(nothing))).status_code == 422


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (
            "land-documents",
            {
                "category": "title_deed",
                "title": "Deed",
                "effective_date": "2026-05-01",
                "expiry_date": "2026-01-01",
            },
        ),
        (
            "legal-records",
            {
                "title": "Opinion",
                "category": "Counsel",
                "effective_date": "2026-05-01",
                "expiry_date": "2026-01-01",
            },
        ),
        ("approvals", {**APPROVAL, "approval_date": "2026-05-01", "expiry_date": "2026-01-01"}),
        ("approvals", {**APPROVAL, "government_fee": "-1"}),
        ("approvals", {**APPROVAL, "category": "zoning"}),
        ("legal-risks", {"title": "Case", "risk_type": "litigation", "risk_level": "extreme"}),
        ("legal-obligations", {"title": "X", "priority": "urgent"}),
        ("legal-records", {"title": "X", "category": "Y", "confidentiality": "secret"}),
    ],
)
async def test_other_bad_records_are_refused(
    api: AsyncClient, path: str, body: dict[str, Any]
) -> None:
    pid = await new_project(api)
    assert (await add(api, pid, path, body)).status_code == 422


async def test_a_parcel_or_approval_in_use_cannot_be_removed(api: AsyncClient) -> None:
    pid = await new_project(api)
    p = await parcel(api, pid)
    a = await approval(api, pid)
    owner = await ok(await add(api, pid, "land-owners", owner_body(p["id"])), 201)
    follow = await ok(
        await add(api, pid, "approval-follow-ups", {"title": "Chase", "approval_id": a["id"]}), 201
    )
    parcel_url = f"/projects/{pid}/land-parcels/{p['id']}"
    approval_url = f"/projects/{pid}/approvals/{a['id']}"
    assert (await call(api, "DELETE", parcel_url)).status_code == 409
    assert (await call(api, "DELETE", approval_url)).status_code == 409
    await call(api, "DELETE", f"/projects/{pid}/land-owners/{owner['id']}")
    await call(api, "DELETE", f"/projects/{pid}/approval-follow-ups/{follow['id']}")
    assert (await call(api, "DELETE", parcel_url)).status_code == 204
    assert (await call(api, "DELETE", approval_url)).status_code == 204


# --- search, filter, paging ----------------------------------------------------------------------


async def test_a_register_is_searched_filtered_and_paged(api: AsyncClient) -> None:
    pid = await new_project(api)
    await parcel(api, pid, survey_number="Survey 118/A", village="Kokapet")
    await parcel(
        api, pid, survey_number="Survey 119/B", village="Gachibowli", title_status="pending"
    )
    await parcel(api, pid, survey_number="Plot 50%", village="Kokapet", title_status="pending")
    url = f"/projects/{pid}/land-parcels"

    everything = await ok(await call(api, "GET", url))
    assert everything["total"] == 3
    assert [row["code"] for row in everything["items"]] == ["LP-001", "LP-002", "LP-003"]
    assert (await ok(await call(api, "GET", f"{url}?q=kokapet")))["total"] == 2
    assert (await ok(await call(api, "GET", f"{url}?q=119")))["total"] == 1
    assert (await ok(await call(api, "GET", f"{url}?status=pending")))["total"] == 2
    assert (await ok(await call(api, "GET", f"{url}?status=pending&q=gachi")))["total"] == 1
    assert (await ok(await call(api, "GET", f"{url}?q=%25")))["total"] == 1  # a real "%"
    assert (await ok(await call(api, "GET", f"{url}?q=nothing")))["total"] == 0
    page = await ok(await call(api, "GET", f"{url}?limit=2&offset=2"))
    assert (page["total"], [r["code"] for r in page["items"]]) == (3, ["LP-003"])
    assert (await call(api, "GET", f"{url}?limit=101")).status_code == 422


async def test_documents_and_owners_can_be_listed_for_one_parcel(api: AsyncClient) -> None:
    pid = await new_project(api)
    one = await parcel(api, pid)
    two = await parcel(api, pid, survey_number="Survey 2")
    await ok(await add(api, pid, "land-owners", owner_body(one["id"])), 201)
    await ok(await add(api, pid, "land-owners", owner_body(two["id"], name="Other")), 201)
    listed = await ok(await call(api, "GET", f"/projects/{pid}/land-owners?parcel_id={one['id']}"))
    assert [row["name"] for row in listed["items"]] == ["William Parker"]


# --- land allocation and the summary -------------------------------------------------------------


async def test_the_landowner_share_is_set_and_changed(api: AsyncClient) -> None:
    pid = await new_project(api)
    url = f"/projects/{pid}/land-allocation"
    assert await ok(await call(api, "GET", url)) is None
    assert (await ok(await call(api, "PUT", url, json={"landowner_share_percent": "40"})))[
        "landowner_share_percent"
    ] == "40.00"
    assert (await ok(await call(api, "PUT", url, json={"landowner_share_percent": "35.5"})))[
        "landowner_share_percent"
    ] == "35.50"
    assert (await ok(await call(api, "GET", url)))["landowner_share_percent"] == "35.50"
    for bad in ("101", "-1", "x"):
        assert (
            await call(api, "PUT", url, json={"landowner_share_percent": bad})
        ).status_code == 422
    for who in (PM, VIEWER):
        assert (await call(api, "GET", url, who)).status_code == 403
        assert (
            await call(api, "PUT", url, who, json={"landowner_share_percent": "1"})
        ).status_code == 403
    assert (await call(api, "GET", url, BETA)).status_code == 404


async def test_a_new_project_has_nothing_started(api: AsyncClient) -> None:
    pid = await new_project(api)
    summary = await ok(await call(api, "GET", f"/projects/{pid}/foundation-summary"))
    assert summary["general"]["status"] == "not_started"
    assert summary["land"]["status"] == "not_started"
    assert summary["legal"]["status"] == "not_started"
    assert summary["approvals"]["status"] == "not_started"
    assert summary["land"]["parcels"] == 0
    assert summary["land"]["landowner_units"] is None
    assert summary["approvals"]["percent_complete"] == 0


async def test_the_land_page_status_follows_titles_and_shares(api: AsyncClient) -> None:
    pid = await new_project(api)
    url = f"/projects/{pid}/foundation-summary"
    p = await parcel(api, pid, title_status="under_review")
    land = (await ok(await call(api, "GET", url)))["land"]
    assert (land["status"], land["parcels"], land["unreconciled_parcels"]) == ("in_progress", 1, 1)
    assert land["total_area_sqm"] == "8500.00"
    assert land["developable_sqm"] == "7350.00"
    await ok(await add(api, pid, "land-owners", owner_body(p["id"], share_percent="60")), 201)
    second = await ok(
        await add(api, pid, "land-owners", owner_body(p["id"], name="Olivia", share_percent="40")),
        201,
    )
    land = (await ok(await call(api, "GET", url)))["land"]
    assert (land["owners"], land["ownership_groups"], land["unreconciled_parcels"]) == (2, 1, 0)
    assert land["status"] == "in_progress"  # the title is still under review
    verify = {**PARCEL, "title_status": "verified"}
    await ok(await call(api, "PUT", f"/projects/{pid}/land-parcels/{p['id']}", json=verify))
    assert (await ok(await call(api, "GET", url)))["land"]["status"] == "complete"
    await call(api, "DELETE", f"/projects/{pid}/land-owners/{second['id']}")
    assert (await ok(await call(api, "GET", url)))["land"]["status"] == "in_progress"


async def test_the_legal_page_counts_records_and_open_cases(api: AsyncClient) -> None:
    pid = await new_project(api)
    url = f"/projects/{pid}/foundation-summary"
    for title, status in (
        ("One", "verified"),
        ("Two", "approved"),
        ("Three", "under_review"),
        ("Four", "correction_required"),
        ("Five", "pending"),
    ):
        await ok(
            await add(
                api, pid, "legal-records", {"title": title, "category": "X", "status": status}
            ),
            201,
        )
    legal = (await ok(await call(api, "GET", url)))["legal"]
    assert legal == {
        "status": "in_progress",
        "records": 5,
        "verified": 2,
        "under_review": 1,
        "open_observations": 1,
        "open_risks": 0,
    }
    await ok(
        await add(
            api, pid, "legal-risks", {"title": "Case", "risk_type": "litigation", "status": "open"}
        ),
        201,
    )
    assert (await ok(await call(api, "GET", url)))["legal"]["open_risks"] == 1


async def test_the_legal_page_is_complete_when_all_records_are_cleared(api: AsyncClient) -> None:
    pid = await new_project(api)
    url = f"/projects/{pid}/foundation-summary"
    record = {"title": "Opinion", "category": "Counsel", "status": "verified"}
    await ok(await add(api, pid, "legal-records", record), 201)
    risk = await ok(
        await add(api, pid, "legal-risks", {"title": "Case", "risk_type": "litigation"}), 201
    )
    assert (await ok(await call(api, "GET", url)))["legal"]["status"] == "in_progress"
    closed = {"title": "Case", "risk_type": "litigation", "status": "resolved"}
    await ok(await call(api, "PUT", f"/projects/{pid}/legal-risks/{risk['id']}", json=closed))
    assert (await ok(await call(api, "GET", url)))["legal"]["status"] == "complete"


async def test_the_approvals_page_counts_only_what_is_required(api: AsyncClient) -> None:
    pid = await new_project(api)
    url = f"/projects/{pid}/foundation-summary"
    for name, status, applicability in (
        ("A", "approved", "required"),
        ("B", "approved", "required"),
        ("C", "approved", "required"),
        ("D", "approved", "required"),
        ("E", "under_review", "required"),
        ("F", "pending", "required"),
        ("G", "not_started", "under_assessment"),
        ("H", "pending", "not_required"),
    ):
        await approval(api, pid, name=name, status=status, applicability=applicability)
    summary = (await ok(await call(api, "GET", url)))["approvals"]
    assert summary == {
        "status": "in_progress",
        "applicable": 6,
        "approved": 4,
        "under_review": 1,
        "pending": 1,
        "percent_complete": 66,
    }


async def test_the_approvals_page_is_complete_when_all_required_are_approved(
    api: AsyncClient,
) -> None:
    pid = await new_project(api)
    first = await approval(api, pid, name="A")
    await approval(api, pid, name="B", applicability="under_assessment", status="not_started")
    summary = (await ok(await call(api, "GET", f"/projects/{pid}/foundation-summary")))["approvals"]
    assert (summary["status"], summary["percent_complete"]) == ("complete", 100)
    pending = {**APPROVAL, "status": "pending"}
    await ok(await call(api, "PUT", f"/projects/{pid}/approvals/{first['id']}", json=pending))
    summary = (await ok(await call(api, "GET", f"/projects/{pid}/foundation-summary")))["approvals"]
    assert summary["status"] == "in_progress"


async def test_the_general_page_status_reaches_the_summary(api: AsyncClient) -> None:
    pid = await new_project(api)
    summary = (await ok(await call(api, "GET", f"/projects/{pid}/foundation-summary")))["general"]
    assert summary["status"] == "not_started"
    assert "legal_name" in summary["missing"]
    await ok(await call(api, "PATCH", f"/projects/{pid}/general", json={"company": "Bonsai"}))
    summary = (await ok(await call(api, "GET", f"/projects/{pid}/foundation-summary")))["general"]
    assert summary["status"] == "in_progress"
    assert "company" not in summary["missing"]


async def test_the_summary_is_for_managers_and_unknown_projects_are_not_found(
    api: AsyncClient,
) -> None:
    pid = await new_project(api)
    url = f"/projects/{pid}/foundation-summary"
    for who in (PM, VIEWER):
        assert (await call(api, "GET", url, who)).status_code == 403
    assert (await call(api, "GET", url, BETA)).status_code == 404
    missing = "/projects/00000000-0000-0000-0000-000000000000/foundation-summary"
    assert (await call(api, "GET", missing)).status_code == 404


# --- Area & Building Configuration: the design on a tower and the area statement ---------------

DESIGN: dict[str, Any] = {
    "name": "Tower A",
    "floors": 10,
    "phase": "Phase 1",
    "podium_levels": 1,
    "commercial_floors": 1,
    "service_floors": 1,
    "refuge_floors": 1,
    "floor_height_m": "3.15",
    "building_height_m": "35",
    "structural_system": "rcc",
    "lift_configuration": "2 passenger + 1 service",
    "construction_sequence": 1,
    "design_status": "approved",
}


async def tower(api: AsyncClient, pid: str, **over: Any) -> dict[str, Any]:
    made: dict[str, Any] = await ok(
        await call(api, "POST", f"/projects/{pid}/towers", json={**DESIGN, **over}), 201
    )
    return made


async def test_a_tower_keeps_its_design_and_the_structure_shows_it(api: AsyncClient) -> None:
    pid = await new_project(api)
    made = await tower(api, pid)
    assert made["phase"] == "Phase 1"
    assert made["structural_system"] == "rcc"
    assert Decimal(made["floor_height_m"]) == Decimal("3.15")
    assert made["design_status"] == "approved"
    structure = await ok(await call(api, "GET", f"/projects/{pid}/structure"))
    assert structure["towers"][0]["lift_configuration"] == "2 passenger + 1 service"


async def test_a_plain_tower_starts_as_a_draft_with_no_design(api: AsyncClient) -> None:
    pid = await new_project(api)
    made = await ok(
        await call(api, "POST", f"/projects/{pid}/towers", json={"name": "B", "floors": 5}), 201
    )
    assert made["design_status"] == "draft"
    assert made["phase"] is None
    assert made["floor_height_m"] is None
    assert made["podium_levels"] == 0
    assert made["refuge_floors"] == 0


async def test_the_design_of_a_tower_can_be_changed_and_cleared(api: AsyncClient) -> None:
    pid = await new_project(api)
    made = await tower(api, pid)
    url = f"/projects/{pid}/towers/{made['id']}"
    changed = await ok(
        await call(api, "PATCH", url, json={"phase": None, "design_status": "draft", "floors": 12})
    )
    assert changed["phase"] is None
    assert changed["design_status"] == "draft"
    assert changed["floors"] == 12
    assert changed["structural_system"] == "rcc"  # not named, so not touched
    refused = await call(api, "PATCH", url, json={"design_status": None})
    assert refused.status_code == 422


@pytest.mark.parametrize(
    "bad",
    [
        {"structural_system": "wood"},
        {"design_status": "final"},
        {"floor_height_m": "0"},
        {"building_height_m": "-3"},
        {"podium_levels": 21},
        {"construction_sequence": 0},
        {"phase": "   "},
        {"unknown": 1},
    ],
)
async def test_a_tower_design_is_checked(api: AsyncClient, bad: dict[str, Any]) -> None:
    pid = await new_project(api)
    refused = await call(api, "POST", f"/projects/{pid}/towers", json={**DESIGN, **bad})
    assert refused.status_code == 422


async def test_special_floors_cannot_be_more_than_the_floors(api: AsyncClient) -> None:
    pid = await new_project(api)
    refused = await call(
        api,
        "POST",
        f"/projects/{pid}/towers",
        json={
            **DESIGN,
            "floors": 2,
            "commercial_floors": 1,
            "service_floors": 1,
            "refuge_floors": 1,
        },
    )
    assert refused.status_code == 422
    assert "cannot be more than" in refused.text
    made = await tower(api, pid)
    # The check uses the stored figures too: fewer floors than the special ones already there.
    again = await call(api, "PATCH", f"/projects/{pid}/towers/{made['id']}", json={"floors": 2})
    assert again.status_code == 422


async def test_the_design_of_a_tower_is_for_those_who_manage_inventory(api: AsyncClient) -> None:
    pid = await new_project(api)
    made = await tower(api, pid)
    url = f"/projects/{pid}/towers/{made['id']}"
    assert (await call(api, "PATCH", url, VIEWER, json={"phase": "Phase 2"})).status_code == 403
    assert (await call(api, "PATCH", url, BETA, json={"phase": "Phase 2"})).status_code == 404


async def test_the_area_statement_works_out_the_variance(api: AsyncClient) -> None:
    pid = await new_project(api)
    url = f"/projects/{pid}/area-statement"
    line = await ok(
        await call(
            api, "POST", url,
            json={"name": "Proposed FAR", "approved_sqm": "48200", "proposed_sqm": "48450.50"},
        ),
        201,
    )  # fmt: skip
    assert Decimal(line["variance_sqm"]) == Decimal("250.50")
    open_line = await ok(
        await call(api, "POST", url, json={"name": "Landscape", "proposed_sqm": "3500"}), 201
    )
    assert open_line["approved_sqm"] is None
    assert open_line["variance_sqm"] is None
    assert open_line["status"] == "draft"
    assert open_line["code"] == "AR-002"


@pytest.mark.parametrize(
    "bad",
    [
        {"proposed_sqm": "-1"},
        {"approved_sqm": "-1"},
        {"status": "final"},
        {"name": " "},
        {"proposed_sqm": "abc"},
    ],
)
async def test_an_area_line_is_checked(api: AsyncClient, bad: dict[str, Any]) -> None:
    pid = await new_project(api)
    body = {"name": "Gross plot area", "proposed_sqm": "100", **bad}
    refused = await call(api, "POST", f"/projects/{pid}/area-statement", json=body)
    assert refused.status_code == 422


async def test_the_area_page_follows_the_towers_and_the_statement(api: AsyncClient) -> None:
    pid = await new_project(api)
    url = f"/projects/{pid}/foundation-summary"
    start = (await ok(await call(api, "GET", url)))["area"]
    assert start["status"] == "not_started"
    assert start["towers"] == 0
    assert start["statement_rows"] == 0

    await parcel(api, pid)  # 8500 sq m of land
    draft = await tower(api, pid, name="A", design_status="draft")
    await tower(api, pid, name="B")
    await ok(
        await call(
            api, "POST", f"/projects/{pid}/towers",
            json={"name": "Club", "floors": 2, "kind": "clubhouse"},
        ),
        201,
    )  # fmt: skip
    mid = (await ok(await call(api, "GET", url)))["area"]
    assert mid["status"] == "in_progress"
    assert (mid["towers"], mid["approved_towers"], mid["floors"]) == (2, 1, 20)
    assert Decimal(mid["land_area_sqm"]) == Decimal("8500")

    await call(
        api, "PATCH", f"/projects/{pid}/towers/{draft['id']}", json={"design_status": "approved"}
    )
    row = await ok(
        await call(
            api, "POST", f"/projects/{pid}/area-statement",
            json={"name": "Gross plot area", "proposed_sqm": "18500", "status": "under_review"},
        ),
        201,
    )  # fmt: skip
    still = (await ok(await call(api, "GET", url)))["area"]
    assert still["status"] == "in_progress"
    assert (still["statement_rows"], still["approved_rows"]) == (1, 0)

    changed = {"name": "Gross plot area", "proposed_sqm": "18500", "status": "approved"}
    await ok(await call(api, "PUT", f"/projects/{pid}/area-statement/{row['id']}", json=changed))
    unfloored = (await ok(await call(api, "GET", url)))["area"]
    assert unfloored["status"] == "in_progress"  # the floors are not set up yet
    assert unfloored["approved_rows"] == 1

    floor = await ok(
        await call(
            api, "POST", f"/projects/{pid}/floor-configuration",
            json={"tower_id": draft["id"], "name": "Ground floor", "floor_type": "parking",
                  "area_sqm": "1680", "status": "approved"},
        ),
        201,
    )  # fmt: skip
    assert (await ok(await call(api, "GET", url)))["area"]["status"] == "complete"
    await ok(
        await call(
            api, "PUT", f"/projects/{pid}/floor-configuration/{floor['id']}",
            json={"tower_id": draft["id"], "name": "Ground floor", "floor_type": "parking",
                  "area_sqm": "1680", "status": "under_review"},
        )
    )  # fmt: skip
    assert (await ok(await call(api, "GET", url)))["area"]["status"] == "in_progress"


# --- floor configuration -------------------------------------------------------------------------


def floor(tower_id: str, **over: Any) -> dict[str, Any]:
    return {"tower_id": tower_id, "name": "Ground floor", "floor_type": "residential", **over}


async def test_a_floor_keeps_its_use_area_height_and_flats(api: AsyncClient) -> None:
    pid = await new_project(api)
    a = await tower(api, pid)
    made = await ok(
        await call(
            api, "POST", f"/projects/{pid}/floor-configuration",
            json=floor(a["id"], area_sqm="1680.50", height_m="3.15", unit_count=8,
                       drawing_reference="DWG-A-01"),
        ),
        201,
    )  # fmt: skip
    assert made["code"] == "FL-001"
    assert made["tower_id"] == a["id"]
    assert made["area_sqm"] == "1680.50"
    assert made["height_m"] == "3.15"
    assert made["unit_count"] == 8
    assert made["status"] == "draft"
    blank = await ok(
        await call(
            api, "POST", f"/projects/{pid}/floor-configuration",
            json=floor(a["id"], name="First floor", area_sqm=None, unit_count=None),
        ),
        201,
    )  # fmt: skip
    assert blank["area_sqm"] is None
    assert blank["unit_count"] is None


async def test_a_floor_belongs_to_a_building_of_the_same_project(api: AsyncClient) -> None:
    pid = await new_project(api, "Cedar")
    other = await new_project(api, "Maple")
    theirs = await tower(api, other)
    url = f"/projects/{pid}/floor-configuration"
    refused = await call(api, "POST", url, json=floor(theirs["id"]))
    assert refused.status_code == 422
    assert "not part of this project" in refused.text
    unknown = await call(api, "POST", url, json=floor("00000000-0000-4000-8000-000000000000"))
    assert unknown.status_code == 422


async def test_a_building_has_each_floor_once(api: AsyncClient) -> None:
    pid = await new_project(api)
    a = await tower(api, pid)
    b = await tower(api, pid, name="Tower B")
    url = f"/projects/{pid}/floor-configuration"
    first = await ok(await call(api, "POST", url, json=floor(a["id"])), 201)
    again = await call(api, "POST", url, json=floor(a["id"], name="ground FLOOR"))
    assert again.status_code == 422
    assert "already has a floor called" in again.text
    await ok(await call(api, "POST", url, json=floor(b["id"])), 201)  # another building: fine
    second = await ok(await call(api, "POST", url, json=floor(a["id"], name="First floor")), 201)
    clash = await call(api, "PUT", f"{url}/{second['id']}", json=floor(a["id"]))
    assert clash.status_code == 422
    # Saving a floor under its own name is not a clash.
    await ok(await call(api, "PUT", f"{url}/{first['id']}", json=floor(a["id"], unit_count=6)))


@pytest.mark.parametrize(
    "bad",
    [
        {"floor_type": "attic"},
        {"name": " "},
        {"area_sqm": "0"},
        {"area_sqm": "12.345"},
        {"height_m": "0"},
        {"height_m": "31"},
        {"unit_count": -1},
        {"unit_count": 501},
        {"unit_count": "many"},
        {"status": "frozen"},
        {"surprise": 1},
    ],
)
async def test_a_floor_is_checked(api: AsyncClient, bad: dict[str, Any]) -> None:
    pid = await new_project(api)
    a = await tower(api, pid)
    refused = await call(
        api, "POST", f"/projects/{pid}/floor-configuration", json=floor(a["id"], **bad)
    )
    assert refused.status_code == 422


async def test_the_area_page_counts_residential_floors_and_built_up_area(
    api: AsyncClient,
) -> None:
    pid = await new_project(api)
    url = f"/projects/{pid}/foundation-summary"
    empty = (await ok(await call(api, "GET", url)))["area"]
    assert empty["residential_floors"] == 0
    assert Decimal(empty["built_up_sqm"]) == 0
    assert (empty["floor_rows"], empty["approved_floor_rows"]) == (0, 0)

    a = await tower(
        api, pid
    )  # 10 floors less podium, commercial, service and refuge: 6 residential
    await tower(api, pid, name="Tower B", floors=8)  # 4 residential
    await ok(
        await call(
            api, "POST", f"/projects/{pid}/towers",
            json={"name": "Club", "floors": 2, "kind": "clubhouse"},
        ),
        201,
    )  # fmt: skip
    for name, area, status in (("G", "1680.50", "approved"), ("1", "1680.50", "draft")):
        await ok(
            await call(
                api, "POST", f"/projects/{pid}/floor-configuration",
                json=floor(a["id"], name=name, area_sqm=area, status=status),
            ),
            201,
        )  # fmt: skip
    await ok(
        await call(
            api, "POST", f"/projects/{pid}/floor-configuration",
            json=floor(a["id"], name="Terrace"),
        ),
        201,
    )  # fmt: skip
    area = (await ok(await call(api, "GET", url)))["area"]
    assert area["residential_floors"] == 10  # the clubhouse is not counted
    assert Decimal(area["built_up_sqm"]) == Decimal("3361.00")
    assert (area["floor_rows"], area["approved_floor_rows"]) == (3, 1)


async def test_the_area_page_reads_the_gross_plot_area_and_the_building_approvals(
    api: AsyncClient,
) -> None:
    pid = await new_project(api)
    url = f"/projects/{pid}/foundation-summary"
    none = (await ok(await call(api, "GET", url)))["area"]
    assert none["gross_plot_sqm"] is None
    assert (none["building_approvals"], none["building_approvals_approved"]) == (0, 0)

    await ok(
        await call(
            api, "POST", f"/projects/{pid}/area-statement",
            json={"name": "Net developable area", "proposed_sqm": "16200"},
        ),
        201,
    )  # fmt: skip
    await ok(
        await call(
            api, "POST", f"/projects/{pid}/area-statement",
            json={"name": " gross PLOT area ", "proposed_sqm": "18500"},
        ),
        201,
    )  # fmt: skip
    for name, category, applicability, status in (
        ("Building plan sanction", "building", "required", "approved"),
        ("Commencement certificate", "building", "required", "pending"),
        ("Optional building permit", "building", "not_required", "approved"),
        ("Fire NOC", "fire_safety", "required", "approved"),
    ):
        await ok(
            await call(
                api, "POST", f"/projects/{pid}/approvals",
                json={**APPROVAL, "name": name, "category": category,
                      "applicability": applicability, "status": status},
            ),
            201,
        )  # fmt: skip
    area = (await ok(await call(api, "GET", url)))["area"]
    assert Decimal(area["gross_plot_sqm"]) == Decimal("18500")
    assert (area["building_approvals"], area["building_approvals_approved"]) == (2, 1)


# --- Floor configuration: the floors of a building from its design --------------------------------


async def generate_floors(
    api: AsyncClient, pid: str, tower_id: str, who: str | None = ADMIN
) -> Response:
    return await call(
        api, "POST", f"/projects/{pid}/floor-configuration/generate", who,
        json={"tower_id": tower_id},
    )  # fmt: skip


async def test_the_floors_of_a_building_are_made_from_its_design(api: AsyncClient) -> None:
    pid = await new_project(api)
    a = await tower(api, pid)
    made = await ok(await generate_floors(api, pid, a["id"]))
    assert (made["created"], made["skipped"]) == (10, 0)
    rows = made["rows"]
    assert [r["name"] for r in rows] == [f"Floor {n}" for n in range(1, 11)]
    assert [r["code"] for r in rows] == [f"FL-{n:03d}" for n in range(1, 11)]
    types = [r["floor_type"] for r in rows]
    # One podium and one commercial floor at the base, one service floor on top, one refuge floor
    # in between, and the rest residential.
    assert types[0] == "podium"
    assert types[1] == "commercial"
    assert types[9] == "service"
    assert types.count("refuge") == 1
    assert types.count("residential") == 6
    # The height of a floor is the one set for the tower; nothing is invented for the rest.
    assert {r["height_m"] for r in rows} == {"3.15"}
    assert {r["status"] for r in rows} == {"draft"}
    assert all(r["area_sqm"] is None and r["drawing_reference"] is None for r in rows)
    # No flats are set up yet, so a floor's flats are not known.
    assert all(r["unit_count"] is None for r in rows)
    listed = await ok(await call(api, "GET", f"/projects/{pid}/floor-configuration?limit=100"))
    assert listed["total"] == 10


async def test_making_the_floors_again_leaves_the_ones_already_there(api: AsyncClient) -> None:
    pid = await new_project(api)
    a = await tower(api, pid, floors=4, podium_levels=0, commercial_floors=0, refuge_floors=0)
    url = f"/projects/{pid}/floor-configuration"
    first = await ok(await generate_floors(api, pid, a["id"]))
    assert first["created"] == 4
    row = first["rows"][1]
    await ok(
        await call(
            api, "PUT", f"{url}/{row['id']}",
            json=floor(a["id"], name="Floor 2", floor_type="amenity", area_sqm="900.00",
                       status="approved"),
        )
    )  # fmt: skip
    # A floor that was removed comes back; the others are not touched, and nothing is doubled.
    removed = first["rows"][3]
    assert (await call(api, "DELETE", f"{url}/{removed['id']}")).status_code == 204
    again = await ok(await generate_floors(api, pid, a["id"]))
    assert (again["created"], again["skipped"]) == (1, 3)
    assert again["rows"][0]["name"] == "Floor 4"
    kept = await ok(await call(api, "GET", f"{url}?limit=100"))
    assert kept["total"] == 4
    second = next(r for r in kept["items"] if r["name"] == "Floor 2")
    assert second["floor_type"] == "amenity"
    assert second["area_sqm"] == "900.00"
    assert second["status"] == "approved"


async def test_a_floor_takes_the_height_of_the_building_when_none_is_set(
    api: AsyncClient,
) -> None:
    pid = await new_project(api)
    a = await tower(api, pid, floors=10, floor_height_m=None, building_height_m="32")
    made = await ok(await generate_floors(api, pid, a["id"]))
    assert {r["height_m"] for r in made["rows"]} == {"3.20"}
    plain = await tower(api, pid, name="Tower B", floor_height_m=None, building_height_m=None)
    blank = await ok(await generate_floors(api, pid, plain["id"]))
    assert {r["height_m"] for r in blank["rows"]} == {None}


async def test_a_clubhouse_gets_amenity_floors(api: AsyncClient) -> None:
    pid = await new_project(api)
    club = await ok(
        await call(
            api, "POST", f"/projects/{pid}/towers",
            json={"name": "Club", "floors": 3, "kind": "clubhouse"},
        ),
        201,
    )  # fmt: skip
    made = await ok(await generate_floors(api, pid, club["id"]))
    assert [r["floor_type"] for r in made["rows"]] == ["amenity"] * 3


async def test_the_floors_of_a_building_know_the_flats_on_each(api: AsyncClient) -> None:
    pid = await new_project(api)
    kind = await ok(
        await call(
            api, "POST", f"/projects/{pid}/unit-types", json={"name": "2 BHK", "bedrooms": 2}
        ),
        201,
    )
    tower_body = {
        "name": "A", "floors": 3, "flats_per_floor": 2, "unit_type_id": kind["id"],
        "carpet_area": "800.00", "saleable_area": "1000.00", "base_rate": "5000.00",
    }  # fmt: skip
    await ok(
        await call(
            api, "POST", f"/projects/{pid}/structure/generate", json={"towers": [tower_body]}
        ),
        201,
    )
    structure = await ok(await call(api, "GET", f"/projects/{pid}/structure"))
    made = await ok(await generate_floors(api, pid, structure["towers"][0]["id"]))
    assert [r["unit_count"] for r in made["rows"]] == [2, 2, 2]


async def test_floors_are_only_made_for_a_building_of_the_project(api: AsyncClient) -> None:
    pid = await new_project(api, "Cedar")
    other = await new_project(api, "Maple")
    theirs = await tower(api, other)
    refused = await generate_floors(api, pid, theirs["id"])
    assert refused.status_code == 422
    assert "not part of this project" in refused.text
    unknown = await generate_floors(api, pid, "00000000-0000-4000-8000-000000000000")
    assert unknown.status_code == 422
    nothing = await ok(await call(api, "GET", f"/projects/{other}/floor-configuration"))
    assert nothing["total"] == 0


async def test_making_the_floors_is_for_those_who_manage_projects(api: AsyncClient) -> None:
    pid = await new_project(api)
    a = await tower(api, pid)
    for who in (PM, VIEWER):
        assert (await generate_floors(api, pid, a["id"], who)).status_code == 403
    assert (await generate_floors(api, pid, a["id"], None)).status_code == 401


# --- Design, specifications and schedules ----------------------------------------------------------


async def test_a_room_with_a_size_and_no_area_gets_length_times_width(api: AsyncClient) -> None:
    pid = await new_project(api)
    kind = await flat_type(api, pid)
    body = {"unit_type_id": kind["id"], "name": "Bedroom", "length_m": "3.5", "width_m": "3.2"}
    made = await ok(await add(api, pid, "room-schedules", body), 201)
    assert made["floor_area_sqm"] == "11.20"
    given = await ok(
        await add(api, pid, "room-schedules", {**body, "name": "Study", "floor_area_sqm": "9"}), 201
    )
    assert given["floor_area_sqm"] == "9.00"


async def test_a_flat_type_has_each_room_once(api: AsyncClient) -> None:
    pid = await new_project(api)
    kind = await flat_type(api, pid)
    other = await flat_type(api, pid, "3 BHK")
    body = {"unit_type_id": kind["id"], "name": "Kitchen"}
    first = await ok(await add(api, pid, "room-schedules", body), 201)
    again = await add(api, pid, "room-schedules", {**body, "name": " kitchen "})
    assert again.status_code == 422
    assert "already has a room" in again.text
    # Another flat type can have a kitchen, and a room can keep its own name when it is saved again.
    await ok(await add(api, pid, "room-schedules", {**body, "unit_type_id": other["id"]}), 201)
    await ok(await call(api, "PUT", f"/projects/{pid}/room-schedules/{first['id']}", json=body))


async def test_a_room_or_opening_uses_only_a_flat_type_of_the_project(api: AsyncClient) -> None:
    pid = await new_project(api, "Cedar")
    elsewhere = await flat_type(api, await new_project(api, "Maple"))
    room = {"unit_type_id": elsewhere["id"], "name": "Hall"}
    assert (await add(api, pid, "room-schedules", room)).status_code == 422
    door = {"name": "D1", "opening_type": "door", "width_mm": 900, "height_mm": 2100}
    assert (
        await add(api, pid, "opening-schedules", {**door, "unit_type_id": elsewhere["id"]})
    ).status_code == 422
    # An opening with no flat type is for every flat type.
    await ok(await add(api, pid, "opening-schedules", door), 201)


async def test_a_boq_mapping_uses_only_a_specification_of_the_project(api: AsyncClient) -> None:
    pid = await new_project(api, "Cedar")
    other = await new_project(api, "Maple")
    spec = await ok(await add(api, other, "specification-items", SPEC), 201)
    body = {"specification_id": spec["id"], "boq_reference": "BOQ-1"}
    assert (await add(api, pid, "boq-mappings", body)).status_code == 422
    mine = await ok(await add(api, pid, "specification-items", SPEC), 201)
    made = await ok(
        await add(api, pid, "boq-mappings", {**body, "specification_id": mine["id"]}), 201
    )
    assert made["status"] == "pending"
    # A specification a mapping points at cannot be removed.
    refused = await call(api, "DELETE", f"/projects/{pid}/specification-items/{mine['id']}")
    assert refused.status_code == 409
    assert "BOQ mappings" in refused.text


@pytest.mark.parametrize(
    ("path", "bad"),
    [
        ("design-deliverables", {"name": "Set", "discipline": "MEP", "status": "done"}),
        ("room-schedules", {"name": "Hall", "length_m": "-1"}),
        ("room-schedules", {"name": "Hall", "electrical_points": 500}),
        (
            "opening-schedules",
            {"name": "W", "opening_type": "gate", "width_mm": 900, "height_mm": 900},
        ),
        (
            "opening-schedules",
            {"name": "W", "opening_type": "window", "width_mm": 0, "height_mm": 900},
        ),
        (
            "opening-schedules",
            {
                "name": "W",
                "opening_type": "window",
                "width_mm": 900,
                "height_mm": 900,
                "quantity_per_unit": 0,
            },
        ),
        ("specification-items", {"name": "Bricks"}),
        ("boq-mappings", {"boq_reference": "BOQ-1", "status": "approved"}),
    ],
)
async def test_design_records_are_checked(api: AsyncClient, path: str, bad: dict[str, Any]) -> None:
    pid = await new_project(api)
    kind = await flat_type(api, pid)
    spec = await ok(await add(api, pid, "specification-items", SPEC), 201)
    body = {"unit_type_id": kind["id"], "specification_id": spec["id"], **bad}
    if path != "room-schedules" and path != "boq-mappings":
        body.pop("unit_type_id")
    if path != "boq-mappings":
        body.pop("specification_id")
    assert (await add(api, pid, path, body)).status_code == 422


async def test_the_design_pages_start_empty_and_follow_their_records(api: AsyncClient) -> None:
    pid = await new_project(api)
    kind = await flat_type(api, pid)
    summary = await ok(await call(api, "GET", f"/projects/{pid}/foundation-summary"))
    assert summary["design"]["status"] == "not_started"
    assert summary["specifications"]["status"] == "not_started"
    assert summary["schedules"]["status"] == "not_started"
    assert summary["schedules"]["unit_types"] == 1

    await ok(await add(api, pid, "design-deliverables", {"name": "GFC", "discipline": "MEP"}), 201)
    await ok(await add(api, pid, "design-freezes", {"name": "Freeze", "status": "approved"}), 201)
    design = (await ok(await call(api, "GET", f"/projects/{pid}/foundation-summary")))["design"]
    assert (design["status"], design["deliverables"], design["approved_freezes"]) == (
        "in_progress",
        1,
        1,
    )

    item = await ok(await add(api, pid, "specification-items", {**SPEC, "status": "approved"}), 201)
    await ok(
        await add(
            api, pid, "specification-items", {**SPEC, "name": "Steel", "status": "under_review"}
        ),
        201,
    )
    await ok(
        await add(
            api,
            pid,
            "boq-mappings",
            {"specification_id": item["id"], "boq_reference": "B1", "status": "linked"},
        ),
        201,
    )
    specs = (await ok(await call(api, "GET", f"/projects/{pid}/foundation-summary")))[
        "specifications"
    ]
    assert (
        specs["status"],
        specs["items"],
        specs["approved_items"],
        specs["items_for_review"],
    ) == (
        "in_progress",
        2,
        1,
        1,
    )
    assert (specs["mappings"], specs["linked_mappings"]) == (1, 1)

    await ok(
        await add(
            api,
            pid,
            "room-schedules",
            {"unit_type_id": kind["id"], "name": "Hall", "status": "approved"},
        ),
        201,
    )
    door = {
        "name": "D1",
        "opening_type": "door",
        "width_mm": 900,
        "height_mm": 2100,
        "status": "approved",
    }
    await ok(await add(api, pid, "opening-schedules", door), 201)
    sched = (await ok(await call(api, "GET", f"/projects/{pid}/foundation-summary")))["schedules"]
    assert (sched["status"], sched["rooms"], sched["unit_types_with_rooms"], sched["openings"]) == (
        "complete",
        1,
        1,
        1,
    )


async def test_a_flat_type_has_one_configuration(api: AsyncClient) -> None:
    pid = await new_project(api)
    kind = await flat_type(api, pid)
    other = await flat_type(api, pid, "3 BHK")
    body = {"unit_type_id": kind["id"], "built_up_sqft": "1080", "bathrooms": 2, "balconies": 1}
    first = await ok(await add(api, pid, "unit-configurations", body), 201)
    assert first["built_up_sqft"] == "1080.00"
    again = await add(api, pid, "unit-configurations", body)
    assert again.status_code == 422
    assert "already has a configuration" in again.text
    await ok(await add(api, pid, "unit-configurations", {**body, "unit_type_id": other["id"]}), 201)
    # Saving it again with its own flat type is fine; a flat type of another project is not.
    await ok(
        await call(api, "PUT", f"/projects/{pid}/unit-configurations/{first['id']}", json=body)
    )
    elsewhere = await flat_type(api, await new_project(api, "Maple"))
    assert (
        await add(api, pid, "unit-configurations", {"unit_type_id": elsewhere["id"]})
    ).status_code == 422
    assert (
        await add(
            api, pid, "unit-configurations", {**body, "unit_type_id": other["id"], "bathrooms": 99}
        )
    ).status_code == 422


async def test_the_schedules_count_configurations_and_the_flats_they_cover(
    api: AsyncClient,
) -> None:
    pid = await new_project(api)
    kind = await flat_type(api, pid)
    tower_body = {
        "name": "A", "floors": 2, "flats_per_floor": 3, "unit_type_id": kind["id"],
        "carpet_area": "800.00", "saleable_area": "1000.00", "base_rate": "5000.00",
    }  # fmt: skip
    await ok(
        await call(
            api, "POST", f"/projects/{pid}/structure/generate", json={"towers": [tower_body]}
        ),
        201,
    )
    sched = (await ok(await call(api, "GET", f"/projects/{pid}/foundation-summary")))["schedules"]
    assert (sched["configurations"], sched["mapped_flats"], sched["flats"]) == (0, 0, 6)
    config = await ok(
        await add(
            api, pid, "unit-configurations", {"unit_type_id": kind["id"], "status": "under_review"}
        ),
        201,
    )
    sched = (await ok(await call(api, "GET", f"/projects/{pid}/foundation-summary")))["schedules"]
    assert (sched["configurations"], sched["approved_configurations"], sched["mapped_flats"]) == (
        1,
        0,
        0,
    )
    approve = {"unit_type_id": kind["id"], "status": "approved"}
    refused = await call(
        api, "PUT", f"/projects/{pid}/unit-configurations/{config['id']}", json=approve
    )
    assert refused.status_code == 422
    assert "rooms and the openings" in refused.json()["error"]["message"]
    await schedule(api, pid, kind)
    await ok(
        await call(api, "PUT", f"/projects/{pid}/unit-configurations/{config['id']}", json=approve)
    )
    sched = (await ok(await call(api, "GET", f"/projects/{pid}/foundation-summary")))["schedules"]
    assert (sched["status"], sched["approved_configurations"], sched["mapped_flats"]) == (
        "complete",
        1,
        6,
    )


async def test_the_design_page_counts_streams_and_open_deliverables(api: AsyncClient) -> None:
    pid = await new_project(api)
    for name, discipline, status in (
        ("A", "MEP", "approved"),
        ("B", "MEP", "draft"),
        ("C", "Structural", "under_review"),
    ):
        await ok(
            await add(
                api,
                pid,
                "design-deliverables",
                {"name": name, "discipline": discipline, "status": status},
            ),
            201,
        )
    design = (await ok(await call(api, "GET", f"/projects/{pid}/foundation-summary")))["design"]
    assert (design["streams"], design["deliverables"], design["open_deliverables"]) == (2, 3, 2)


async def test_a_room_keeps_its_wall_and_ceiling_area_and_a_mapping_its_checklist(
    api: AsyncClient,
) -> None:
    pid = await new_project(api)
    kind = await flat_type(api, pid)
    room = await ok(
        await add(
            api, pid, "room-schedules",
            {"unit_type_id": kind["id"], "name": "Hall", "wall_area_sqm": "25", "ceiling_area_sqm": "12"},
        ),
        201,
    )  # fmt: skip
    assert (room["wall_area_sqm"], room["ceiling_area_sqm"]) == ("25.00", "12.00")
    bad = {"unit_type_id": kind["id"], "name": "Study", "wall_area_sqm": "0"}
    assert (await add(api, pid, "room-schedules", bad)).status_code == 422
    spec = await ok(await add(api, pid, "specification-items", SPEC), 201)
    mapping = await ok(
        await add(
            api, pid, "boq-mappings",
            {
                "specification_id": spec["id"], "boq_reference": "B1",
                "inspection_checklist": "Slump, cube test", "approved_grade": "M30",
            },
        ),
        201,
    )  # fmt: skip
    assert (mapping["inspection_checklist"], mapping["approved_grade"]) == (
        "Slump, cube test",
        "M30",
    )


async def test_the_product_mix_sets_the_flats_against_the_plan(api: AsyncClient) -> None:
    pid = await new_project(api)
    kind = await flat_type(api, pid)
    empty = await flat_type(api, pid, "4 BHK")
    tower_body = {
        "name": "A", "floors": 2, "flats_per_floor": 3, "unit_type_id": kind["id"],
        "carpet_area": "800.00", "saleable_area": "1000.00", "base_rate": "5000.00",
    }  # fmt: skip
    await ok(
        await call(
            api, "POST", f"/projects/{pid}/structure/generate", json={"towers": [tower_body]}
        ),
        201,
    )
    mix = await ok(await call(api, "GET", f"/projects/{pid}/product-mix"))
    assert (mix["total_flats"], mix["total_planned_units"]) == (6, None)
    by_name = {row["name"]: row for row in mix["rows"]}
    assert by_name["2 BHK"]["flats"] == 6
    assert by_name["2 BHK"]["total_saleable_sqft"] == "6000.00"
    assert by_name["2 BHK"]["avg_carpet_sqft"] is not None
    assert by_name["2 BHK"]["planned_units"] is None
    # A flat type with no flats is there, with zeros.
    assert (by_name["4 BHK"]["flats"], by_name["4 BHK"]["min_saleable_sqft"]) == (0, None)
    assert empty["id"] == by_name["4 BHK"]["unit_type_id"]

    plan = {
        "unit_type_id": kind["id"], "planned_units": 8, "planned_saleable_sqft": "8000",
        "target_segment": "First-time buyers", "status": "approved",
    }  # fmt: skip
    await schedule(api, pid, kind)
    config = await ok(await add(api, pid, "unit-configurations", plan), 201)
    mix = await ok(await call(api, "GET", f"/projects/{pid}/product-mix"))
    row = {r["name"]: r for r in mix["rows"]}["2 BHK"]
    assert (row["planned_units"], row["variance_units"]) == (8, -2)
    assert row["configuration_code"] == config["code"]
    assert (row["configuration_status"], row["target_segment"]) == ("approved", "First-time buyers")
    assert mix["total_planned_units"] == 8


async def test_the_product_mix_is_for_managers_and_known_projects(api: AsyncClient) -> None:
    pid = await new_project(api)
    for who in (PM, VIEWER):
        assert (await call(api, "GET", f"/projects/{pid}/product-mix", who)).status_code == 403
    assert (await call(api, "GET", f"/projects/{pid}/product-mix", None)).status_code == 401
    assert (await call(api, "GET", f"/projects/{pid}/product-mix", BETA)).status_code == 404


@pytest.mark.parametrize("bad", [{"planned_units": -1}, {"planned_saleable_sqft": "-5"}])
async def test_a_plan_is_checked(api: AsyncClient, bad: dict[str, Any]) -> None:
    pid = await new_project(api)
    kind = await flat_type(api, pid)
    assert (
        await add(api, pid, "unit-configurations", {"unit_type_id": kind["id"], **bad})
    ).status_code == 422


async def test_a_deliverable_may_belong_to_one_building_of_the_project(api: AsyncClient) -> None:
    pid = await new_project(api, "Cedar")
    made = await tower(api, pid)
    body = {"name": "Facade set", "discipline": "Architectural", "tower_id": made["id"]}
    saved = await ok(await add(api, pid, "design-deliverables", body), 201)
    assert saved["tower_id"] == made["id"]
    whole = await ok(await add(api, pid, "design-deliverables", {**body, "tower_id": None}), 201)
    assert whole["tower_id"] is None
    elsewhere = await tower(api, await new_project(api, "Maple"))
    refused = await add(api, pid, "design-deliverables", {**body, "tower_id": elsewhere["id"]})
    assert refused.status_code == 422


async def test_the_specification_coverage_shows_what_is_missing(api: AsyncClient) -> None:
    pid = await new_project(api)
    kind = await flat_type(api, pid)
    empty = await ok(await call(api, "GET", f"/projects/{pid}/specification-coverage"))
    assert (empty["groups"], empty["items"], empty["flats_without_package"]) == (0, 0, 0)
    await ok(await add(api, pid, "specification-groups", {"name": "Masonry"}), 201)
    await ok(await add(api, pid, "specification-groups", {"name": "Flooring"}), 201)
    bricks = await ok(
        await add(
            api, pid, "specification-items", {**SPEC, "name": "Bricks", "spec_group": "Masonry"}
        ),
        201,
    )
    await ok(
        await add(
            api, pid, "specification-items", {**SPEC, "name": "Tiles", "spec_group": "Masonry"}
        ),
        201,
    )
    await ok(
        await add(
            api, pid, "boq-mappings", {"specification_id": bricks["id"], "boq_reference": "B1"}
        ),
        201,
    )
    await ok(
        await add(api, pid, "unit-configurations", {"unit_type_id": kind["id"]}),
        201,
    )
    report = await ok(await call(api, "GET", f"/projects/{pid}/specification-coverage"))
    assert report["groups_without_items"] == ["Flooring"]
    assert (report["items"], report["items_without_mapping"]) == (2, 1)
    assert [g["name"] for g in report["unmapped_items"]] == ["Tiles"]
    assert report["mappings_without_grade"] == 1
    assert [p["specification_package"] for p in report["packages"]] == [None]


async def test_the_schedule_check_sets_rooms_against_carpet_area_and_totals_openings(
    api: AsyncClient,
) -> None:
    pid = await new_project(api)
    kind = await flat_type(api, pid)
    await flat_type(api, pid, "3 BHK")
    tower_body = {
        "name": "A", "floors": 2, "flats_per_floor": 3, "unit_type_id": kind["id"],
        "carpet_area": "800.00", "saleable_area": "1000.00", "base_rate": "5000.00",
    }  # fmt: skip
    await ok(
        await call(
            api, "POST", f"/projects/{pid}/structure/generate", json={"towers": [tower_body]}
        ),
        201,
    )
    first = await ok(await call(api, "GET", f"/projects/{pid}/schedule-check"))
    rows = {r["name"]: r for r in first["rows"]}
    assert (rows["2 BHK"]["room_check"], rows["2 BHK"]["ready"]) == ("no_rooms", False)
    assert first["flats_without_configuration"] == 6

    async def room(name: str, area: str) -> dict[str, Any]:
        made: dict[str, Any] = await ok(
            await add(
                api, pid, "room-schedules",
                {"unit_type_id": kind["id"], "name": name, "floor_area_sqm": area},
            ),
            201,
        )  # fmt: skip
        return made

    async def check() -> dict[str, Any]:
        report = await ok(await call(api, "GET", f"/projects/{pid}/schedule-check"))
        found: dict[str, Any] = {r["name"]: r for r in report["rows"]}["2 BHK"]
        return found

    living = await room("Living", "50")  # 538 sq ft of 800
    assert (await check())["room_check"] == "short"
    await ok(
        await add(
            api,
            pid,
            "room-schedules",
            {"unit_type_id": kind["id"], "name": "Bed", "floor_area_sqm": "20"},
        ),
        201,
    )
    assert (await check())["room_check"] == "ok"  # 753 sq ft
    await ok(
        await call(
            api,
            "PUT",
            f"/projects/{pid}/room-schedules/{living['id']}",
            json={"unit_type_id": kind["id"], "name": "Living", "floor_area_sqm": "80"},
        )
    )
    assert (await check())["room_check"] == "over"  # 1076 sq ft

    await ok(
        await add(
            api,
            pid,
            "opening-schedules",
            {
                "unit_type_id": kind["id"],
                "name": "D1",
                "opening_type": "door",
                "quantity_per_unit": 3,
                "width_mm": 900,
                "height_mm": 2100,
            },
        ),
        201,
    )
    await ok(
        await add(
            api,
            pid,
            "opening-schedules",
            {
                "name": "W1",
                "opening_type": "window",
                "quantity_per_unit": 2,
                "width_mm": 1200,
                "height_mm": 1200,
            },
        ),
        201,
    )
    report = await ok(await call(api, "GET", f"/projects/{pid}/schedule-check"))
    by_kind = {o["opening_type"]: o["quantity"] for o in report["openings"]}
    assert by_kind == {"door": 18, "window": 12}  # 3 x 6 flats, 2 x all 6 flats
    assert report["total_openings"] == 30
    assert (await check())["ready"] is True
    rows = {r["name"]: r for r in report["rows"]}
    assert rows["3 BHK"]["openings"] == 1  # the window that applies to every flat type


async def test_the_coverage_and_the_schedule_check_are_for_managers_and_known_projects(
    api: AsyncClient,
) -> None:
    pid = await new_project(api)
    for path in ("specification-coverage", "schedule-check"):
        for who in (PM, VIEWER):
            assert (await call(api, "GET", f"/projects/{pid}/{path}", who)).status_code == 403
        assert (await call(api, "GET", f"/projects/{pid}/{path}", None)).status_code == 401
        assert (await call(api, "GET", f"/projects/{pid}/{path}", BETA)).status_code == 404


async def test_an_approved_freeze_locks_what_the_design_has_approved(api: AsyncClient) -> None:
    pid = await new_project(api)
    kind = await flat_type(api, pid)
    base = {"name": "Facade set", "discipline": "Architectural"}
    approved = await ok(
        await add(api, pid, "design-deliverables", {**base, "status": "approved"}), 201
    )
    draft = await ok(await add(api, pid, "design-deliverables", {**base, "name": "Roof"}), 201)
    await schedule(api, pid, kind)
    plan = await ok(
        await add(
            api, pid, "unit-configurations",
            {"unit_type_id": kind["id"], "planned_units": 5, "status": "approved"},
        ),
        201,
    )  # fmt: skip

    # With no approved freeze nothing is locked.
    path = f"/projects/{pid}/design-deliverables/{approved['id']}"
    await ok(await call(api, "PUT", path, json={**base, "status": "approved", "revision": "R2"}))

    freeze = await ok(
        await add(api, pid, "design-freezes", {"name": "GFC freeze", "status": "approved"}), 201
    )
    locked = await call(api, "PUT", path, json={**base, "status": "approved", "revision": "R3"})
    assert locked.status_code == 409
    assert "frozen" in locked.json()["error"]["message"]
    assert (await call(api, "DELETE", path)).status_code == 409
    changed_plan = {"unit_type_id": kind["id"], "planned_units": 9, "status": "approved"}
    config_path = f"/projects/{pid}/unit-configurations/{plan['id']}"
    assert (await call(api, "PUT", config_path, json=changed_plan)).status_code == 409
    # What is not approved, and what the plan leaves unchanged, can still be edited.
    await ok(
        await call(
            api, "PUT", f"/projects/{pid}/design-deliverables/{draft['id']}",
            json={**base, "name": "Roof", "revision": "R1"},
        )
    )  # fmt: skip
    same_plan = {"unit_type_id": kind["id"], "planned_units": 5, "status": "approved",
                 "target_segment": "Families"}  # fmt: skip
    await ok(await call(api, "PUT", config_path, json=same_plan))

    # Reopening the freeze opens the design again.
    await ok(
        await call(
            api, "PUT", f"/projects/{pid}/design-freezes/{freeze['id']}",
            json={"name": "GFC freeze", "status": "under_review"},
        )
    )  # fmt: skip
    await ok(await call(api, "PUT", path, json={**base, "status": "approved", "revision": "R3"}))
    await ok(await call(api, "PUT", config_path, json=changed_plan))


async def test_a_deliverable_keeps_its_revisions_and_a_link_to_its_document(
    api: AsyncClient,
) -> None:
    pid = await new_project(api)
    body = {"name": "Facade set", "discipline": "Architectural", "revision": "R1"}
    made = await ok(
        await add(
            api, pid, "design-deliverables", {**body, "document_url": "https://drive.test/a"}
        ),
        201,
    )
    assert made["document_url"] == "https://drive.test/a"
    path = f"/projects/{pid}/design-deliverables/{made['id']}"
    await ok(await call(api, "PUT", path, json={**body, "revision": "R1", "remarks": "same"}))
    await ok(await call(api, "PUT", path, json={**body, "revision": "R2"}))
    await ok(await call(api, "PUT", path, json={**body, "revision": "R2", "status": "approved"}))
    history = await ok(await call(api, "GET", path + "/revisions"))
    # Opened as R1, then R2, then approved; the edit that changed neither is not a revision.
    assert [(h["revision"], h["status"]) for h in history] == [
        ("R2", "approved"),
        ("R2", "draft"),
        ("R1", "draft"),
    ]
    assert all(h["changed_by_name"] for h in history)
    assert (
        await call(api, "GET", f"/projects/{pid}/design-deliverables/{made['id']}/revisions", PM)
    ).status_code == 403
    for bad in ("drive.test/a", "javascript:alert(1)"):
        assert (
            await add(api, pid, "design-deliverables", {**body, "document_url": bad})
        ).status_code == 422


async def test_the_sales_readiness_lists_what_is_still_open(api: AsyncClient) -> None:
    pid = await new_project(api)
    kind = await flat_type(api, pid)
    tower_body = {
        "name": "A", "floors": 2, "flats_per_floor": 3, "unit_type_id": kind["id"],
        "carpet_area": "800.00", "saleable_area": "1000.00", "base_rate": "5000.00",
    }  # fmt: skip
    await ok(
        await call(
            api, "POST", f"/projects/{pid}/structure/generate", json={"towers": [tower_body]}
        ),
        201,
    )
    first = await ok(await call(api, "GET", f"/projects/{pid}/sales-readiness"))
    assert first["ready"] is False
    passed = {c["key"]: c["passed"] for c in first["checks"]}
    assert passed["flats"] is True
    assert passed["plan"] is False
    assert passed["freeze"] is False

    await schedule(api, pid, kind)
    await ok(
        await add(
            api, pid, "unit-configurations",
            {"unit_type_id": kind["id"], "planned_units": 6, "status": "approved"},
        ),
        201,
    )  # fmt: skip
    await ok(
        await add(
            api,
            pid,
            "design-deliverables",
            {"name": "Set", "discipline": "MEP", "status": "approved"},
        ),
        201,
    )
    await ok(await add(api, pid, "design-freezes", {"name": "Freeze", "status": "approved"}), 201)
    await ok(await add(api, pid, "specification-items", {**SPEC, "status": "approved"}), 201)
    last = await ok(await call(api, "GET", f"/projects/{pid}/sales-readiness"))
    assert [c["key"] for c in last["checks"] if not c["passed"]] == []
    assert last["ready"] is True
    for who in (PM, VIEWER):
        assert (await call(api, "GET", f"/projects/{pid}/sales-readiness", who)).status_code == 403
    assert (await call(api, "GET", f"/projects/{pid}/sales-readiness", BETA)).status_code == 404


async def test_a_project_can_hold_the_sale_of_flats_back_until_the_design_is_ready(
    api: AsyncClient,
) -> None:
    pid = await new_project(api)
    kind = await flat_type(api, pid)
    tower_body = {
        "name": "A", "floors": 2, "flats_per_floor": 3, "unit_type_id": kind["id"],
        "carpet_area": "800.00", "saleable_area": "1000.00", "base_rate": "5000.00",
    }  # fmt: skip
    await ok(
        await call(
            api, "POST", f"/projects/{pid}/structure/generate", json={"towers": [tower_body]}
        ),
        201,
    )
    units = (await ok(await call(api, "GET", f"/projects/{pid}/units")))["items"]
    flat = units[0]["id"]

    async def move(action: str) -> Response:
        return await call(
            api,
            "POST",
            f"/projects/{pid}/units/transitions",
            json={"action": action, "unit_ids": [flat]},
        )

    # Not held back by default: the flat can be released whatever the design.
    assert (await ok(await call(api, "GET", f"/projects/{pid}/sales-readiness")))[
        "block_release"
    ] is False
    assert (await move("open")).status_code == 200
    assert (await move("hold_back")).status_code == 200

    on = await ok(
        await call(api, "PUT", f"/projects/{pid}/design-settings", json={"block_release": True})
    )
    assert (on["block_release"], on["ready"]) == (True, False)
    blocked = await move("open")
    assert blocked.status_code == 409
    message = blocked.json()["error"]["message"]
    assert "holds the sale of flats back" in message
    assert "The design freeze is approved" in message

    # Once everything is approved the flat can be released, and holding it back is never blocked.
    await schedule(api, pid, kind)
    await ok(
        await add(
            api, pid, "unit-configurations",
            {"unit_type_id": kind["id"], "planned_units": 6, "status": "approved"},
        ),
        201,
    )  # fmt: skip
    await ok(
        await add(
            api,
            pid,
            "design-deliverables",
            {"name": "Set", "discipline": "MEP", "status": "approved"},
        ),
        201,
    )
    await ok(await add(api, pid, "design-freezes", {"name": "Freeze", "status": "approved"}), 201)
    await ok(await add(api, pid, "specification-items", {**SPEC, "status": "approved"}), 201)
    assert (await move("open")).status_code == 200
    assert (await move("hold_back")).status_code == 200

    off = await ok(
        await call(api, "PUT", f"/projects/{pid}/design-settings", json={"block_release": False})
    )
    assert off["block_release"] is False


async def test_only_a_manager_changes_whether_the_sale_is_held_back(api: AsyncClient) -> None:
    pid = await new_project(api)
    url = f"/projects/{pid}/design-settings"
    body = {"block_release": True}
    for who in (PM, VIEWER):
        assert (await call(api, "PUT", url, who, json=body)).status_code == 403
    assert (await call(api, "PUT", url, None, json=body)).status_code == 401
    assert (await call(api, "PUT", url, BETA, json=body)).status_code == 404
    for bad in ({}, {"block_release": True, "extra": 1}, {"block_release": "maybe"}):
        assert (await call(api, "PUT", url, json=bad)).status_code == 422


async def test_a_design_deliverable_takes_an_uploaded_document(
    api: AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    import io
    import zipfile

    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "storage_dir", str(tmp_path))
    pid = await new_project(api)
    made = await ok(
        await add(api, pid, "design-deliverables", {"name": "GFC", "discipline": "MEP"}), 201
    )
    url = f"/projects/{pid}/design-deliverables/{made['id']}/document"
    assert made["document_name"] is None

    pdf = b"%PDF-1.4\n% test\n"
    out = await ok(
        await call(api, "POST", url, files={"file": ("plan.pdf", pdf, "application/pdf")})
    )
    assert (out["document_name"], out["document_type"], out["document_size"]) == (
        "plan.pdf",
        "application/pdf",
        len(pdf),
    )
    shown = await call(api, "GET", url)
    assert shown.status_code == 200
    assert shown.content == pdf
    assert shown.headers["content-disposition"].startswith("inline")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", "<w/>")
    word = await ok(
        await call(api, "POST", url, files={"file": ("spec.docx", buf.getvalue(), "x/y")})
    )
    assert word["document_type"].endswith("wordprocessingml.document")
    got = await call(api, "GET", url)
    assert got.headers["content-disposition"].startswith("attachment")

    bad = await call(
        api, "POST", url, files={"file": ("run.exe", b"MZ\x90\x00", "application/pdf")}
    )
    assert bad.status_code == 415
    assert (
        await call(api, "POST", url, files={"file": ("a.pdf", b"", "application/pdf")})
    ).status_code == 422
    assert (
        await call(api, "POST", url, VIEWER, files={"file": ("a.pdf", pdf, "x/y")})
    ).status_code == 403

    gone = await ok(await call(api, "DELETE", url))
    assert gone["document_name"] is None
    assert (await call(api, "GET", url)).status_code == 404


async def test_a_person_holds_one_active_role_on_a_project(api: AsyncClient) -> None:
    pid = await new_project(api)
    roles = [
        await ok(await add(api, pid, "team-roles", {"name": name, "required": True}), 201)
        for name in ("Legal counsel", "Finance manager")
    ]
    people = [
        await ok(
            await call(
                api,
                "POST",
                "/hrms/employees",
                ADMIN,
                json={"full_name": name, "joined_on": "2025-01-01"},
            ),
            201,
        )
        for name in ("Asha Rao", "Ravi Iyer")
    ]

    def member(person: int, role: int, **over: Any) -> dict[str, Any]:
        return {"employee_id": people[person]["id"], "role_id": roles[role]["id"], **over}

    first = await ok(await add(api, pid, "team-members", member(0, 0)), 201)
    # The same person cannot take a second active role, and the answer names the role they hold.
    refused = await add(api, pid, "team-members", member(0, 1))
    assert refused.status_code == 422
    assert "Legal counsel" in refused.text
    # Someone else can; and the person can hold another role once the first has ended.
    await ok(await add(api, pid, "team-members", member(1, 1)), 201)
    ended = await call(
        api,
        "PUT",
        f"/projects/{pid}/team-members/{first['id']}",
        ADMIN,
        json=member(0, 0, status="inactive"),
    )
    await ok(ended)
    await ok(await add(api, pid, "team-members", member(0, 1)), 201)


async def test_the_roster_says_who_can_act_on_approvals(api: AsyncClient) -> None:
    pid = await new_project(api)
    role = await ok(await add(api, pid, "team-roles", {"name": "Director", "required": True}), 201)
    other = await ok(await add(api, pid, "team-roles", {"name": "Engineer"}), 201)
    me = await ok(await call(api, "GET", "/auth/me", ADMIN))
    people = (
        ({"full_name": "Asha Rao", "user_id": me["id"]}, role),
        ({"full_name": "Ravi Iyer"}, other),
    )
    for employee, held in people:
        made = await ok(
            await call(
                api, "POST", "/hrms/employees", ADMIN, json={"joined_on": "2025-01-01", **employee}
            ),
            201,
        )
        body = {"employee_id": made["id"], "role_id": held["id"]}
        await ok(await add(api, pid, "team-members", body), 201)
    rows = (await ok(await call(api, "GET", f"/projects/{pid}/team-members", ADMIN)))["items"]
    access = {r["employee_name"]: r["approval_access"] for r in rows}
    # A login with access to the project can approve; someone with no login cannot.
    assert access == {"Asha Rao": "ready", "Ravi Iyer": "no_login"}


async def test_the_activation_is_asked_for_from_readiness_only(api: AsyncClient) -> None:
    pid = await new_project(api)
    role = await ok(await add(api, pid, "team-roles", {"name": "Director", "required": True}), 201)
    flows = f"/projects/{pid}/approval-workflows"

    def flow(subject: str, status: str) -> dict[str, Any]:
        return {"name": f"{subject} flow", "subject_type": subject, "status": status}

    activation = await ok(
        await call(api, "POST", flows, ADMIN, json=flow("project_activation", "draft")), 201
    )
    level = {"level_order": 1, "name": "Director", "approver_role_id": role["id"]}
    await ok(
        await call(
            api,
            "POST",
            f"/projects/{pid}/approval-levels",
            ADMIN,
            json={**level, "workflow_id": activation["id"]},
        ),
        201,
    )
    await ok(
        await call(
            api,
            "PUT",
            f"{flows}/{activation['id']}",
            ADMIN,
            json=flow("project_activation", "active"),
        )
    )
    # Sent by hand, the request would skip the readiness gates: it is refused.
    by_hand = await call(
        api,
        "POST",
        f"/projects/{pid}/approval-requests",
        ADMIN,
        json={"workflow_id": activation["id"], "reference": "Go live"},
    )
    assert by_hand.status_code == 422
    assert "Readiness & Activation" in by_hand.json()["error"]["message"]

    def legal_gate(readiness: dict[str, Any]) -> str:
        return str(next(g for g in readiness["gates"] if g["key"] == "legal")["detail"])

    readiness = f"/projects/{pid}/readiness"
    assert "Set up the Legal clearance" in legal_gate(await ok(await call(api, "GET", readiness)))
    # A draft workflow, or one without levels, cannot take a request yet, and the gate says so.
    legal = await ok(
        await call(api, "POST", flows, ADMIN, json=flow("legal_clearance", "draft")), 201
    )
    assert "Make the Legal clearance workflow active" in legal_gate(
        await ok(await call(api, "GET", readiness))
    )
    await ok(
        await call(
            api,
            "POST",
            f"/projects/{pid}/approval-levels",
            ADMIN,
            json={**level, "workflow_id": legal["id"]},
        ),
        201,
    )
    await ok(
        await call(
            api, "PUT", f"{flows}/{legal['id']}", ADMIN, json=flow("legal_clearance", "active")
        )
    )
    assert legal_gate(await ok(await call(api, "GET", readiness))).startswith(
        "Send it for approval"
    )


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("legal-records", {"title": "Title deed", "category": "Land", "version": "v1"}),
        ("approvals", APPROVAL),
    ],
)
async def test_a_legal_record_and_an_approval_take_an_uploaded_file(
    api: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    path: str,
    body: dict[str, Any],
) -> None:
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "storage_dir", str(tmp_path))
    pid = await new_project(api)
    other = await new_project(api, "Cedar")
    made = await ok(await add(api, pid, path, body), 201)
    url = f"/projects/{pid}/{path}/{made['id']}/document"
    assert made["document_name"] is None

    pdf = b"%PDF-1.4\n% test\n"
    out = await ok(
        await call(api, "POST", url, files={"file": ("scan.pdf", pdf, "application/pdf")})
    )
    assert (out["document_name"], out["document_type"], out["document_size"]) == (
        "scan.pdf",
        "application/pdf",
        len(pdf),
    )
    shown = await call(api, "GET", url)
    assert shown.status_code == 200
    assert shown.content == pdf
    assert shown.headers["content-disposition"].startswith("inline")
    # The register lists the file's name, and a record of another project cannot reach it.
    listed = (await ok(await call(api, "GET", f"/projects/{pid}/{path}")))["items"]
    assert listed[0]["document_name"] == "scan.pdf"
    assert (
        await call(api, "GET", f"/projects/{other}/{path}/{made['id']}/document")
    ).status_code == 404

    refused = await call(api, "POST", url, files={"file": ("run.exe", b"MZ\x90\x00", "x/y")})
    assert refused.status_code == 415
    assert (
        await call(api, "POST", url, VIEWER, files={"file": ("a.pdf", pdf, "x/y")})
    ).status_code == 403

    # Removing the file leaves the record; removing the record takes the file with it.
    gone = await ok(await call(api, "DELETE", url))
    assert gone["document_name"] is None
    assert (await call(api, "GET", url)).status_code == 404
    await ok(await call(api, "POST", url, files={"file": ("scan.pdf", pdf, "application/pdf")}))
    await ok(await call(api, "DELETE", f"/projects/{pid}/{path}/{made['id']}"), 204)
    assert [f for f in tmp_path.rglob("*") if f.is_file()] == []  # nothing left in storage
