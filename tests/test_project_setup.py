# ruff: noqa: F811  (imported pytest fixtures are re-declared as test parameters)
"""The setup status of a project: what exists, and whether the required steps are done.

Each test runs as the superuser and as a plain role, where row level security really applies.
"""

import uuid
from typing import Any

from httpx import AsyncClient

from tests.test_inventory_api import (  # noqa: F401  (fixtures)
    ADMIN,
    BETA,
    SALES,
    VIEWER,
    Site,
    api,
    build_site,
    call,
    ok,
    site,
    world,
)

TODAY = "2026-11-01"


async def new_project(api: AsyncClient, code: str = "cedar", who: str = ADMIN) -> str:
    created = await ok(
        await call(api, "POST", "/projects", who, json={"code": code, "name": code.title()}), 201
    )
    return str(created["id"])


async def setup_of(api: AsyncClient, project: str, who: str = ADMIN) -> dict[str, Any]:
    body = await ok(await call(api, "GET", f"/projects/{project}/setup", who))
    assert body["project_id"] == project
    return dict(body)


def steps(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["id"]: s for s in body["steps"]}


async def post(api: AsyncClient, project: str, tail: str, body: dict[str, Any]) -> Any:
    return await ok(await call(api, "POST", f"/projects/{project}{tail}", json=body), 201)


async def test_an_empty_project_has_the_contracted_steps_and_is_not_complete(
    api: AsyncClient,
) -> None:
    project = await new_project(api)
    assert await setup_of(api, project) == {
        "project_id": project,
        "complete": False,
        "steps": [
            {
                "id": "project",
                "label": "Project details",
                "required": True,
                "done": True,
                "detail": None,
            },
            {
                "id": "structure",
                "label": "Towers",
                "required": True,
                "done": False,
                "detail": "No towers yet",
            },
            {
                "id": "units",
                "label": "Flats",
                "required": True,
                "done": False,
                "detail": "No flats yet",
            },
            {
                "id": "parking",
                "label": "Parking",
                "required": False,
                "done": False,
                "detail": "No parking bays yet",
            },
            {
                "id": "bank_account",
                "label": "Escrow bank account",
                "required": False,
                "done": False,
                "detail": "No bank account yet",
            },
            {
                "id": "payment_plan",
                "label": "Payment plan",
                "required": False,
                "done": False,
                "detail": "No payment plan yet",
            },
        ],
    }


async def test_a_tower_completes_the_towers_step_only(api: AsyncClient) -> None:
    project = await new_project(api)
    await post(api, project, "/towers", {"name": "A", "floors": 10})
    body = await setup_of(api, project)
    found = steps(body)
    assert (found["structure"]["done"], found["structure"]["detail"]) == (True, "1 tower")
    assert found["units"]["done"] is False
    assert body["complete"] is False
    await post(api, project, "/towers", {"name": "B", "floors": 5})
    assert steps(await setup_of(api, project))["structure"]["detail"] == "2 towers"


async def test_generated_flats_complete_the_required_steps(api: AsyncClient) -> None:
    project = await new_project(api)
    kind = await post(api, project, "/unit-types", {"name": "2 BHK", "bedrooms": 2})
    plan = {
        "name": "A",
        "floors": 12,
        "flats_per_floor": 8,
        "unit_type_id": kind["id"],
        "carpet_area": "800.00",
        "saleable_area": "1000.00",
        "base_rate": "5000.00",
    }
    result = await post(api, project, "/structure/generate", {"towers": [plan]})
    assert result == {"towers": 1, "flats": 96}
    body = await setup_of(api, project)
    found = steps(body)
    assert (found["structure"]["done"], found["structure"]["detail"]) == (True, "1 tower")
    assert (found["units"]["done"], found["units"]["detail"]) == (True, "96 flats")
    assert body["complete"] is True
    for optional in ("parking", "bank_account", "payment_plan"):
        assert found[optional]["done"] is False


async def test_complete_needs_both_towers_and_flats_but_nothing_optional(
    api: AsyncClient,
) -> None:
    site = await build_site(api)
    body = await setup_of(api, site.project)
    assert body["complete"] is True
    assert [(s["id"], s["done"]) for s in body["steps"] if s["required"]] == [
        ("project", True),
        ("structure", True),
        ("units", True),
    ]
    assert steps(body)["structure"]["detail"] == "2 towers"
    assert steps(body)["units"]["detail"] == "6 flats"
    assert steps(body)["parking"]["done"] is False  # an area alone is not a bay


async def test_a_tower_without_flats_is_not_complete(api: AsyncClient) -> None:
    site = await build_site(api)
    other = await new_project(api, "elm")
    await post(api, other, "/towers", {"name": "A", "floors": 3})
    assert (await setup_of(api, other))["complete"] is False
    assert (await setup_of(api, site.project))["complete"] is True


async def test_parking_bank_account_and_payment_plan_steps(api: AsyncClient, site: Site) -> None:
    project = site.project
    await post(
        api, project, "/parking-slots", {"area_id": site.area, "bay_number": 1, "status": "free"}
    )
    assert steps(await setup_of(api, project))["parking"]["detail"] == "1 bay"
    await post(
        api, project, "/parking-slots", {"area_id": site.area, "bay_number": 2, "status": "free"}
    )
    found = steps(await setup_of(api, project))
    assert (found["parking"]["done"], found["parking"]["detail"]) == (True, "2 bays")

    await post(
        api,
        project,
        "/bank-accounts",
        {
            "name": "RERA escrow",
            "bank_name": "State Bank",
            "account_last4": "1234",
            "account_type": "escrow",
            "opening_balance": "0.00",
            "opening_date": TODAY,
        },
    )
    milestone = {"name": "Booking", "percent": "100", "trigger": "on_booking", "due_in_days": 7}
    await post(
        api,
        project,
        "/payment-plans",
        {"name": "Standard", "is_default": True, "milestones": [milestone]},
    )
    body = await setup_of(api, project)
    found = steps(body)
    assert (found["bank_account"]["done"], found["bank_account"]["detail"]) == (True, "1 account")
    assert (found["payment_plan"]["done"], found["payment_plan"]["detail"]) == (True, "1 plan")
    assert all(s["done"] for s in body["steps"])
    assert body["complete"] is True


async def test_each_project_reports_its_own_data(api: AsyncClient, site: Site) -> None:
    other = await new_project(api, "elm")
    body = await setup_of(api, other)
    assert body["complete"] is False
    assert steps(body)["units"]["detail"] == "No flats yet"
    assert steps(await setup_of(api, site.project))["units"]["detail"] == "6 flats"


async def test_any_member_of_the_organization_can_read_the_status(
    api: AsyncClient, site: Site
) -> None:
    for who in (VIEWER, SALES):
        assert (await setup_of(api, site.project, who))["complete"] is True


async def test_an_archived_project_still_has_a_status(api: AsyncClient, site: Site) -> None:
    patched = await call(api, "PATCH", f"/projects/{site.project}", json={"status": "archived"})
    assert patched.status_code == 200
    assert (await setup_of(api, site.project))["complete"] is True


async def test_another_organizations_project_and_an_unknown_one_are_404(
    api: AsyncClient, site: Site
) -> None:
    other = await call(api, "GET", f"/projects/{site.project}/setup", BETA)
    assert other.status_code == 404
    assert other.json()["error"]["code"] == "not_found"
    assert (await call(api, "GET", f"/projects/{uuid.uuid4()}/setup")).status_code == 404
    assert (await call(api, "GET", "/projects/not-a-uuid/setup")).status_code == 422


async def test_the_status_is_closed_to_the_signed_out(api: AsyncClient, site: Site) -> None:
    response = await call(api, "GET", f"/projects/{site.project}/setup", None)
    assert response.status_code == 401


async def test_the_status_is_read_only(api: AsyncClient, site: Site) -> None:
    response = await call(api, "POST", f"/projects/{site.project}/setup", json={})
    assert response.status_code == 405
