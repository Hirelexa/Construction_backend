"""Project foundation, General Information: the extra project details, who may see them, the
"still missing" list, the project number, and the logo and cover images.

Each test runs as the superuser and as a plain role, where row level security really applies.
"""

from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tenancy import clear_bindings
from app.modules.auth.service import IdentityService
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.support import GOOD_PASSWORD, SYSTEM
from tests.test_organization_logo import PNG, jpeg, padded, png

ADMIN, PM, VIEWER, BETA = inv.ADMIN, inv.PM, inv.VIEWER, inv.BETA
call, ok = inv.call, inv.ok

FULL: dict[str, Any] = {
    "legal_name": "Bonsai Fernet Residential Development",
    "company": "Bonsai Housing",
    "business_unit": "Residential Development",
    "project_type": "residential_apartments",
    "development_model": "joint_development",
    "description": "Four towers with landscaped open spaces.",
    "country": "India",
    "state": "Telangana",
    "district": "Ranga Reddy",
    "city": "Hyderabad",
    "locality": "Kokapet",
    "pin_code": "500075",
    "latitude": "17.3917",
    "longitude": "78.3269",
    "address": "Kokapet, Hyderabad, Telangana",
    "planned_start_date": "2027-01-01",
    "planned_completion_date": "2028-03-31",
    "measurement_system": "metric",
    "financial_year": "2026-27",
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
    tmp_path: Path,
) -> AsyncClient:
    inv._TOKENS.clear()
    app = client._transport.app  # type: ignore[attr-defined]
    assert isinstance(app, FastAPI)
    app.state.settings = app.state.settings.model_copy(update={"storage_dir": str(tmp_path)})
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    return client


async def new_project(api: AsyncClient, name: str = "Fernet", who: str = ADMIN) -> str:
    created = await ok(await call(api, "POST", "/projects", who, json={"name": name}), 201)
    return str(created["id"])


def general(project_id: str) -> str:
    return f"/projects/{project_id}/general"


# --- reading -------------------------------------------------------------------------------------


async def test_a_new_project_has_its_number_and_lists_what_is_missing(api: AsyncClient) -> None:
    pid = await new_project(api)
    page = await ok(await call(api, "GET", general(pid)))
    assert page["project_number"] == 1
    assert page["code"] == "fernet"
    assert page["name"] == "Fernet"
    assert page["status"] == "planning"
    assert page["logo_version"] is None
    assert page["cover_version"] is None
    assert "name" not in page["missing"]
    assert {"legal_name", "company", "project_type", "financial_year", "address"} <= set(
        page["missing"]
    )
    assert len(page["missing"]) == 14


async def test_project_numbers_count_up_within_an_organization(api: AsyncClient) -> None:
    first = await new_project(api, "Cedar")
    second = await new_project(api, "Maple")
    other = await new_project(api, "Cedar", BETA)
    numbers = [
        (await ok(await call(api, "GET", general(pid), who)))["project_number"]
        for pid, who in ((first, ADMIN), (second, ADMIN), (other, BETA))
    ]
    assert numbers == [1, 2, 1]


async def test_only_those_who_manage_projects_can_read_or_save_the_page(api: AsyncClient) -> None:
    pid = await new_project(api)
    for who in (PM, VIEWER):
        assert (await call(api, "GET", general(pid), who)).status_code == 403
        saved = await call(api, "PATCH", general(pid), who, json={"company": "X"})
        assert saved.status_code == 403
    assert (await call(api, "GET", general(pid), None)).status_code == 401
    assert (await call(api, "GET", general(pid), ADMIN)).status_code == 200


async def test_another_organizations_project_is_not_found(api: AsyncClient) -> None:
    pid = await new_project(api)
    assert (await call(api, "GET", general(pid), BETA)).status_code == 404
    assert (await call(api, "PATCH", general(pid), BETA, json={"company": "X"})).status_code == 404


# --- saving --------------------------------------------------------------------------------------


async def test_filling_in_every_required_field_completes_the_page(api: AsyncClient) -> None:
    pid = await new_project(api)
    page = await ok(await call(api, "PATCH", general(pid), json=FULL))
    assert page["missing"] == []
    assert page["legal_name"] == FULL["legal_name"]
    assert float(page["latitude"]) == 17.3917
    assert page["financial_year"] == "2026-27"
    assert page["planned_completion_date"] == "2028-03-31"
    again = await ok(await call(api, "GET", general(pid)))
    assert again == page


async def test_the_existing_project_fields_are_the_same_data(api: AsyncClient) -> None:
    """The name, city, address and status are not kept twice."""
    pid = await new_project(api)
    await ok(
        await call(
            api,
            "PATCH",
            general(pid),
            json={"name": "Fernet Two", "city": "Pune", "address": "Baner", "status": "active"},
        )
    )
    project = await ok(await call(api, "GET", f"/projects/{pid}"))
    assert (project["name"], project["city"], project["address"], project["status"]) == (
        "Fernet Two",
        "Pune",
        "Baner",
        "active",
    )
    await ok(await call(api, "PATCH", f"/projects/{pid}", json={"city": "Delhi"}))
    assert (await ok(await call(api, "GET", general(pid))))["city"] == "Delhi"


async def test_a_partial_save_keeps_the_rest(api: AsyncClient) -> None:
    pid = await new_project(api)
    await ok(await call(api, "PATCH", general(pid), json=FULL))
    page = await ok(await call(api, "PATCH", general(pid), json={"locality": "Gachibowli"}))
    assert page["locality"] == "Gachibowli"
    assert page["company"] == "Bonsai Housing"
    assert page["missing"] == []


async def test_an_empty_box_clears_the_field(api: AsyncClient) -> None:
    pid = await new_project(api)
    await ok(await call(api, "PATCH", general(pid), json=FULL))
    page = await ok(
        await call(api, "PATCH", general(pid), json={"business_unit": "  ", "company": ""})
    )
    assert page["business_unit"] is None
    assert page["company"] is None
    assert "company" in page["missing"]
    assert "business_unit" not in page["missing"]  # optional


async def test_text_is_trimmed_and_the_financial_year_dash_is_normalised(
    api: AsyncClient,
) -> None:
    pid = await new_project(api)
    page = await ok(
        await call(
            api,
            "PATCH",
            general(pid),
            json={"locality": "  Kokapet  ", "financial_year": "2026\u201327"},
        )
    )
    assert page["locality"] == "Kokapet"
    assert page["financial_year"] == "2026-27"


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"project_type": "castle"}, "body.project_type"),
        ({"development_model": "gift"}, "body.development_model"),
        ({"measurement_system": "cubits"}, "body.measurement_system"),
        ({"financial_year": "2026-28"}, "body.financial_year"),
        ({"financial_year": "26-27"}, "body.financial_year"),
        ({"latitude": "91"}, "body.latitude"),
        ({"longitude": "-181"}, "body.longitude"),
        ({"planned_start_date": "not-a-date"}, "body.planned_start_date"),
        ({"status": "archived"}, "body.status"),
        ({"name": None}, "body"),
        ({"name": "  "}, "body.name"),
        ({"company": "x" * 121}, "body.company"),
        ({"description": "x" * 2001}, "body.description"),
        ({"pin_code": "x" * 11}, "body.pin_code"),
        ({"code": "other"}, "body.code"),
        ({}, "body"),
        (
            {"planned_start_date": "2028-01-01", "planned_completion_date": "2027-01-01"},
            "body",
        ),
    ],
)
async def test_bad_values_are_refused(api: AsyncClient, body: dict[str, Any], field: str) -> None:
    pid = await new_project(api)
    response = await call(api, "PATCH", general(pid), json=body)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "validation_error"


async def test_a_completion_date_is_checked_against_the_saved_start(api: AsyncClient) -> None:
    pid = await new_project(api)
    await ok(await call(api, "PATCH", general(pid), json={"planned_start_date": "2027-06-01"}))
    early = await call(api, "PATCH", general(pid), json={"planned_completion_date": "2027-01-01"})
    assert early.status_code == 422
    assert "before" in early.json()["error"]["message"]
    late = {"planned_completion_date": "2027-06-01"}
    assert (await call(api, "PATCH", general(pid), json=late)).status_code == 200
    moved = await call(api, "PATCH", general(pid), json={"planned_start_date": "2027-07-01"})
    assert moved.status_code == 422


async def test_an_archived_project_keeps_its_status_but_its_details_can_change(
    api: AsyncClient,
) -> None:
    pid = await new_project(api)
    await ok(await call(api, "PATCH", f"/projects/{pid}", json={"status": "archived"}))
    refused = await call(api, "PATCH", general(pid), json={"status": "active"})
    assert refused.status_code == 409
    page = await ok(await call(api, "PATCH", general(pid), json={"company": "Bonsai"}))
    assert page["status"] == "archived"
    assert page["company"] == "Bonsai"


async def test_the_old_project_api_does_not_show_the_foundation_details(api: AsyncClient) -> None:
    pid = await new_project(api)
    await ok(await call(api, "PATCH", general(pid), json=FULL))
    project = await ok(await call(api, "GET", f"/projects/{pid}", VIEWER))
    for field in ("legal_name", "company", "latitude", "project_number", "logo_version"):
        assert field not in project


# --- logo and cover ------------------------------------------------------------------------------


def stored(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file())


def media(pid: str, kind: str = "logo") -> str:
    return f"/projects/{pid}/media/{kind}"


async def upload(
    api: AsyncClient,
    pid: str,
    kind: str = "logo",
    content: bytes = PNG,
    who: str | None = ADMIN,
    mime: str = "image/png",
) -> Any:
    return await call(api, "PUT", media(pid, kind), who, files={"file": ("a.png", content, mime)})


async def test_a_logo_is_stored_served_and_versioned(api: AsyncClient) -> None:
    pid = await new_project(api)
    assert (await call(api, "GET", media(pid))).status_code == 404
    page = await ok(await upload(api, pid))
    assert page["logo_version"] == 1
    assert page["cover_version"] is None
    response = await call(api, "GET", media(pid))
    assert response.status_code == 200
    assert response.content == PNG
    assert response.headers["content-type"] == "image/png"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["etag"] == '"1"'
    cached = await call(api, "GET", media(pid), headers={"If-None-Match": '"1"'})
    assert cached.status_code == 304
    page = await ok(await upload(api, pid, content=png(40, 40, shade=9)))
    assert page["logo_version"] == 2


async def test_the_logo_and_the_cover_are_kept_apart(api: AsyncClient, tmp_path: Path) -> None:
    pid = await new_project(api)
    await ok(await upload(api, pid, "logo"))
    page = await ok(await upload(api, pid, "cover", jpeg(64, 32), mime="image/jpeg"))
    assert (page["logo_version"], page["cover_version"]) == (1, 1)
    assert (await call(api, "GET", media(pid, "cover"))).headers["content-type"] == "image/jpeg"
    assert (await call(api, "GET", media(pid, "logo"))).content == PNG
    assert len(stored(tmp_path)) == 2


async def test_replacing_and_removing_leave_no_stray_file(api: AsyncClient, tmp_path: Path) -> None:
    pid = await new_project(api)
    await ok(await upload(api, pid))
    await ok(await upload(api, pid, content=png(40, 40, shade=9)))
    assert len(stored(tmp_path)) == 1
    page = await ok(await call(api, "DELETE", media(pid)))
    assert page["logo_version"] is None
    assert stored(tmp_path) == []
    assert (await call(api, "GET", media(pid))).status_code == 404
    await ok(await call(api, "DELETE", media(pid)))  # nothing there: no error
    assert (await ok(await upload(api, pid)))["logo_version"] == 4


@pytest.mark.parametrize(
    ("content", "mime", "status"),
    [
        (b"%PDF-1.4 not an image", "application/pdf", 415),
        (b"plain text", "image/png", 415),
        (b"", "image/png", 422),
        (png(8, 8), "image/png", 422),
        (png(4001, 20), "image/png", 422),
        (padded(PNG, 2 * 1024 * 1024 + 1), "image/png", 413),
    ],
)
async def test_a_bad_logo_is_refused(
    api: AsyncClient, content: bytes, mime: str, status: int
) -> None:
    pid = await new_project(api)
    response = await upload(api, pid, content=content, mime=mime)
    assert response.status_code == status, response.text
    assert (await call(api, "GET", media(pid))).status_code == 404


async def test_a_cover_may_be_larger_than_a_logo(api: AsyncClient) -> None:
    pid = await new_project(api)
    big = padded(PNG, 3 * 1024 * 1024)
    assert (await upload(api, pid, "logo", big)).status_code == 413
    assert (await upload(api, pid, "cover", big)).status_code == 200


async def test_images_are_for_those_who_manage_projects(api: AsyncClient) -> None:
    pid = await new_project(api)
    await ok(await upload(api, pid))
    for who in (PM, VIEWER):
        assert (await call(api, "GET", media(pid), who)).status_code == 403
        assert (await upload(api, pid, who=who)).status_code == 403
        assert (await call(api, "DELETE", media(pid), who)).status_code == 403
    assert (await call(api, "GET", media(pid), BETA)).status_code == 404
    assert (await upload(api, pid, who=BETA)).status_code == 404
    assert (await call(api, "GET", media(pid, "banner"))).status_code == 422


async def test_the_companies_in_use_are_offered_as_suggestions(api: AsyncClient) -> None:
    first = await new_project(api, "Cedar")
    second = await new_project(api, "Maple")
    other = await new_project(api, "Cedar", BETA)
    empty = await ok(await call(api, "GET", "/projects/general-options"))
    assert empty == {"companies": [], "business_units": []}
    await ok(await call(api, "PATCH", general(first), json={"company": "Bonsai Housing"}))
    await ok(
        await call(
            api, "PATCH", general(second), json={"company": "Acme Homes", "business_unit": "Retail"}
        )
    )
    await ok(await call(api, "PATCH", general(other), BETA, json={"company": "Not ours"}))
    options = await ok(await call(api, "GET", "/projects/general-options"))
    assert options == {"companies": ["Acme Homes", "Bonsai Housing"], "business_units": ["Retail"]}
    for who in (PM, VIEWER):
        assert (await call(api, "GET", "/projects/general-options", who)).status_code == 403
