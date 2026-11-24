"""Projects belong to an organization: signed-in members read them, administrators change them.

Every test runs as the superuser and as a plain role, where row level security really applies.
"""

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tenancy import clear_bindings
from app.modules.auth.service import IdentityService
from app.modules.projects.models import Project
from app.modules.projects.repository import ProjectRepository
from tests.conftest import AppRole
from tests.support import GOOD_PASSWORD, SYSTEM

URL = "/api/v1/projects"
LOGIN = "/api/v1/auth/login"


async def sign_in(client: AsyncClient, email: str) -> dict[str, str]:
    client.cookies.clear()
    response = await client.post(LOGIN, json={"email": email, "password": GOOD_PASSWORD})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture(params=["superuser", "restricted"])
async def client(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    identity: IdentityService,
) -> AsyncClient:
    """Signed in as the Administrator of Acme; Beta, a second organization, has its own."""
    acme = await identity.create_organization("Acme Builders", SYSTEM)
    beta = await identity.create_organization("Beta Builders", SYSTEM)
    for org, role, email in (
        (acme, "Administrator", "admin@acme.test"),
        (acme, "Viewer", "viewer@acme.test"),
        (beta, "Administrator", "admin@beta.test"),
    ):
        await identity.create_user(
            org.id, role_name=role, email=email, name="Test Person",
            password=GOOD_PASSWORD, context=SYSTEM,
        )  # fmt: skip
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    client.headers.update(await sign_in(client, "admin@acme.test"))
    return client


async def make(client: AsyncClient, **overrides: Any) -> dict[str, Any]:
    payload = {"code": "cedar", "name": "Cedar Heights", "city": "Hyderabad", **overrides}
    response = await client.post(URL, json=payload)
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_create_returns_project_with_defaults(client: AsyncClient) -> None:
    project = await make(client)
    assert project["code"] == "cedar"
    assert project["status"] == "planning"
    assert uuid.UUID(project["id"])
    assert project["created_at"]
    assert project["updated_at"]


async def test_create_trims_whitespace(client: AsyncClient) -> None:
    project = await make(client, name="  Maple Court  ", city="  Pune ")
    assert project["name"] == "Maple Court"
    assert project["city"] == "Pune"


async def test_duplicate_code_is_conflict(client: AsyncClient) -> None:
    await make(client)
    response = await client.post(URL, json={"code": "cedar", "name": "Another"})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({"code": "x", "name": "Too short code"}, "body.code"),
        ({"code": "Has Caps", "name": "Bad code"}, "body.code"),
        ({"code": "-leading", "name": "Bad code"}, "body.code"),
        ({"code": "ok-code", "name": "   "}, "body.name"),
        ({"code": "ok-code", "name": "x" * 121}, "body.name"),
        ({"code": "ok-code", "name": "Fine", "status": "deleted"}, "body.status"),
        ({"code": "ok-code", "name": "Fine", "address": "x" * 301}, "body.address"),
        ({"code": "ok-code", "name": "Fine", "rera_number": "x" * 61}, "body.rera_number"),
        ({"code": "ok-code", "name": "Fine", "launch_date": "not-a-date"}, "body.launch_date"),
        ({"name": "Fine", "code": None, "possession_date": "2027-13-40"}, "body.possession_date"),
        ({"code": "ok-code", "name": "Fine", "surprise": 1}, "body.surprise"),
    ],
)
async def test_create_validation(client: AsyncClient, payload: dict[str, Any], field: str) -> None:
    response = await client.post(URL, json=payload)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert field in [d["field"] for d in error["details"]]


async def test_get_and_not_found(client: AsyncClient) -> None:
    project = await make(client)
    found = await client.get(f"{URL}/{project['id']}")
    assert found.status_code == 200
    assert found.json() == project

    missing = await client.get(f"{URL}/{uuid.uuid4()}")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"


async def test_get_rejects_malformed_id(client: AsyncClient) -> None:
    response = await client.get(f"{URL}/not-a-uuid")
    assert response.status_code == 422


async def test_list_is_paginated(client: AsyncClient) -> None:
    for n in range(3):
        await make(client, code=f"project-{n}", name=f"Project {n}")

    first = await client.get(URL, params={"limit": 2, "offset": 0})
    body = first.json()
    assert first.status_code == 200
    assert body["total"] == 3
    assert body["limit"] == 2
    assert body["offset"] == 0
    assert len(body["items"]) == 2

    rest = await client.get(URL, params={"limit": 2, "offset": 2})
    assert len(rest.json()["items"]) == 1

    # Pages are disjoint, complete and stable between calls.
    codes = [p["code"] for p in body["items"] + rest.json()["items"]]
    assert sorted(codes) == ["project-0", "project-1", "project-2"]
    again = await client.get(URL, params={"limit": 2, "offset": 0})
    assert again.json()["items"] == body["items"]


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 101}, {"offset": -1}, {"limit": "x"}])
async def test_list_rejects_bad_pagination(client: AsyncClient, params: dict[str, Any]) -> None:
    response = await client.get(URL, params=params)
    assert response.status_code == 422


async def test_patch_updates_only_given_fields(client: AsyncClient) -> None:
    project = await make(client)
    response = await client.patch(f"{URL}/{project['id']}", json={"status": "active"})
    assert response.status_code == 200
    updated = response.json()
    assert updated["status"] == "active"
    assert updated["name"] == project["name"]
    assert updated["code"] == "cedar"


async def test_patch_can_clear_city(client: AsyncClient) -> None:
    project = await make(client)
    response = await client.patch(f"{URL}/{project['id']}", json={"city": None})
    assert response.status_code == 200
    assert response.json()["city"] is None


@pytest.mark.parametrize(
    "payload",
    [{}, {"name": None}, {"status": None}, {"code": "renamed"}, {"status": "deleted"}],
)
async def test_patch_validation(client: AsyncClient, payload: dict[str, Any]) -> None:
    project = await make(client)
    response = await client.patch(f"{URL}/{project['id']}", json=payload)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_patch_missing_project(client: AsyncClient) -> None:
    response = await client.patch(f"{URL}/{uuid.uuid4()}", json={"name": "Nope"})
    assert response.status_code == 404


async def test_delete(client: AsyncClient) -> None:
    project = await make(client)
    response = await client.delete(f"{URL}/{project['id']}")
    assert response.status_code == 204
    assert response.content == b""
    assert (await client.get(f"{URL}/{project['id']}")).status_code == 404
    assert (await client.delete(f"{URL}/{project['id']}")).status_code == 404


async def test_create_handles_concurrent_duplicate(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two creates can both pass the pre-check; the unique constraint must still yield a 409."""
    await make(client)

    async def not_found(self: object, organization_id: uuid.UUID, code: str) -> None:
        return None

    monkeypatch.setattr(ProjectRepository, "get_by_code", not_found)
    response = await client.post(URL, json={"code": "cedar", "name": "Racer"})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"


# --- who may call, and whose projects they see ---------------------------------------------------


async def test_the_projects_api_is_closed_to_the_signed_out(client: AsyncClient) -> None:
    project = await make(client)
    client.headers.pop("Authorization")
    assert (await client.get(URL)).status_code == 401
    assert (await client.get(f"{URL}/{project['id']}")).status_code == 401
    assert (await client.post(URL, json={"code": "xx", "name": "Nope"})).status_code == 401
    assert (await client.patch(f"{URL}/{project['id']}", json={"name": "Nope"})).status_code == 401
    assert (await client.delete(f"{URL}/{project['id']}")).status_code == 401


async def test_a_member_without_rights_can_read_but_not_change(client: AsyncClient) -> None:
    project = await make(client)
    client.headers.update(await sign_in(client, "viewer@acme.test"))
    assert (await client.get(URL)).json()["total"] == 1
    assert (await client.get(f"{URL}/{project['id']}")).status_code == 200
    assert (await client.post(URL, json={"code": "xx", "name": "Nope"})).status_code == 403
    assert (await client.patch(f"{URL}/{project['id']}", json={"name": "Nope"})).status_code == 403
    assert (await client.delete(f"{URL}/{project['id']}")).status_code == 403


async def test_an_organization_never_sees_another_ones_projects(client: AsyncClient) -> None:
    project = await make(client)
    client.headers.update(await sign_in(client, "admin@beta.test"))
    assert (await client.get(URL)).json() == {"items": [], "total": 0, "limit": 20, "offset": 0}
    other = f"{URL}/{project['id']}"
    assert (await client.get(other)).status_code == 404
    assert (await client.patch(other, json={"name": "Taken over"})).status_code == 404
    assert (await client.delete(other)).status_code == 404

    client.headers.update(await sign_in(client, "admin@acme.test"))
    assert (await client.get(other)).json()["name"] == "Cedar Heights"


async def test_the_same_code_can_be_used_by_two_organizations(client: AsyncClient) -> None:
    await make(client)
    client.headers.update(await sign_in(client, "admin@beta.test"))
    assert (await make(client))["code"] == "cedar"
    assert (await client.post(URL, json={"code": "cedar", "name": "Again"})).status_code == 409


async def test_the_database_itself_hides_other_organizations(
    client: AsyncClient, session: AsyncSession
) -> None:
    """As a plain role, even a query with no organization filter only returns the caller's rows."""
    await make(client)
    client.headers.update(await sign_in(client, "admin@beta.test"))
    await make(client, code="beta-tower")
    visible = (await session.scalars(select(Project.code))).all()
    superuser = await session.scalar(
        text("select rolsuper from pg_roles where rolname = current_user")
    )
    # A superuser bypasses the policy (hence the filter in the repository); a plain role does not.
    assert sorted(visible) == (["beta-tower", "cedar"] if superuser else ["beta-tower"])


# --- the code is optional: the server makes it from the name -------------------------------------


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("Cedar Heights", "cedar-heights"),
        ("  Cedar   Heights Phase 2 ", "cedar-heights-phase-2"),
        ("Café & Co. -- Tower #5", "cafe-co-tower-5"),
        ("X", "x-project"),
        ("!!!", "project"),
        ("A" * 60, "a" * 40),
        ("word " * 12, "-".join(["word"] * 8)),
    ],
)
async def test_the_code_is_made_from_the_name(client: AsyncClient, name: str, code: str) -> None:
    response = await client.post(URL, json={"name": name})
    assert response.status_code == 201, response.text
    assert response.json()["code"] == code
    assert 2 <= len(code) <= 40


async def test_a_generated_code_that_is_taken_gets_a_number(client: AsyncClient) -> None:
    codes = []
    for _ in range(4):
        response = await client.post(URL, json={"name": "Cedar Heights"})
        assert response.status_code == 201, response.text
        codes.append(response.json()["code"])
    assert codes == ["cedar-heights", "cedar-heights-2", "cedar-heights-3", "cedar-heights-4"]


async def test_a_number_never_pushes_a_generated_code_past_40_characters(
    client: AsyncClient,
) -> None:
    first = (await client.post(URL, json={"name": "B" * 50})).json()["code"]
    second = (await client.post(URL, json={"name": "B" * 50})).json()["code"]
    assert (first, second) == ("b" * 40, "b" * 38 + "-2")


async def test_a_generated_code_skips_a_code_given_by_hand(client: AsyncClient) -> None:
    await make(client, code="cedar-heights-2", name="By hand")
    await make(client, code="cedar-heights", name="First")
    response = await client.post(URL, json={"name": "Cedar Heights"})
    assert response.json()["code"] == "cedar-heights-3"


async def test_a_code_given_by_hand_is_still_a_conflict_when_taken(client: AsyncClient) -> None:
    await client.post(URL, json={"name": "Cedar Heights"})
    response = await client.post(URL, json={"code": "cedar-heights", "name": "Cedar Heights"})
    assert response.status_code == 409


async def test_the_same_name_in_two_organizations_gets_the_same_code(client: AsyncClient) -> None:
    assert (await client.post(URL, json={"name": "Cedar"})).json()["code"] == "cedar"
    client.headers.update(await sign_in(client, "admin@beta.test"))
    assert (await client.post(URL, json={"name": "Cedar"})).json()["code"] == "cedar"


async def test_a_generated_code_that_loses_a_race_is_retried(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both creates see cedar free; the unique constraint refuses one, which then takes cedar-2."""
    await make(client, code="cedar", name="Winner")
    real = ProjectRepository.codes_like
    calls = 0

    async def stale(self: ProjectRepository, organization_id: uuid.UUID, base: str) -> set[str]:
        nonlocal calls
        calls += 1
        return set() if calls == 1 else await real(self, organization_id, base)

    async def not_found(self: object, organization_id: uuid.UUID, code: str) -> None:
        return None

    monkeypatch.setattr(ProjectRepository, "codes_like", stale)
    monkeypatch.setattr(ProjectRepository, "get_by_code", not_found)
    response = await client.post(URL, json={"name": "Cedar"})
    assert response.status_code == 201, response.text
    assert response.json()["code"] == "cedar-2"
    assert calls == 2


# --- the new details ---------------------------------------------------------------------------

DETAILS = {
    "address": "Plot 12, Gachibowli, Hyderabad 500032",
    "rera_number": "P02400001234",
    "launch_date": "2026-01-15",
    "possession_date": "2028-12-31",
}


async def test_the_new_details_round_trip(client: AsyncClient) -> None:
    project = await make(client, **DETAILS)
    for key, value in DETAILS.items():
        assert project[key] == value
    found = await client.get(f"{URL}/{project['id']}")
    assert found.json() == project
    assert (await client.get(URL)).json()["items"][0] == project


async def test_the_new_details_are_empty_by_default(client: AsyncClient) -> None:
    project = await make(client)
    for key in DETAILS:
        assert project[key] is None


async def test_patch_sets_and_clears_the_new_details(client: AsyncClient) -> None:
    project = await make(client)
    response = await client.patch(f"{URL}/{project['id']}", json=DETAILS)
    assert response.status_code == 200, response.text
    assert {k: response.json()[k] for k in DETAILS} == DETAILS
    cleared = await client.patch(
        f"{URL}/{project['id']}", json={"address": None, "launch_date": None}
    )
    body = cleared.json()
    assert (body["address"], body["launch_date"]) == (None, None)
    assert body["rera_number"] == DETAILS["rera_number"]
    assert body["possession_date"] == DETAILS["possession_date"]


async def test_an_empty_text_box_means_no_value(client: AsyncClient) -> None:
    project = await make(client, address="   ", rera_number="")
    assert (project["address"], project["rera_number"]) == (None, None)
    await client.patch(f"{URL}/{project['id']}", json=DETAILS)
    cleared = await client.patch(f"{URL}/{project['id']}", json={"address": ""})
    assert cleared.json()["address"] is None


async def test_a_project_is_archived_through_patch_and_stays_listed(client: AsyncClient) -> None:
    project = await make(client)
    response = await client.patch(f"{URL}/{project['id']}", json={"status": "archived"})
    assert response.status_code == 200
    assert response.json()["status"] == "archived"
    listed = (await client.get(URL)).json()
    assert [p["status"] for p in listed["items"]] == ["archived"]
    back = await client.patch(f"{URL}/{project['id']}", json={"status": "active"})
    assert back.json()["status"] == "active"


async def test_a_project_can_be_created_with_every_status(client: AsyncClient) -> None:
    for status in ("planning", "active", "completed", "archived"):
        assert (await make(client, code=f"p-{status}", status=status))["status"] == status


async def test_the_database_refuses_an_unknown_status(
    client: AsyncClient, session: AsyncSession
) -> None:
    project = await make(client)
    with pytest.raises(IntegrityError):
        await session.execute(
            text("update projects set status = 'deleted' where id = :id"), {"id": project["id"]}
        )
    await session.rollback()


# --- who may change projects -------------------------------------------------------------------


async def test_a_member_without_rights_cannot_create_patch_or_delete_but_can_read(
    client: AsyncClient,
) -> None:
    project = await make(client)
    client.headers.update(await sign_in(client, "viewer@acme.test"))
    assert (await client.post(URL, json={"name": "No code needed"})).status_code == 403
    for body in ({"status": "archived"}, {"address": "Somewhere"}):
        assert (await client.patch(f"{URL}/{project['id']}", json=body)).status_code == 403
    assert (await client.delete(f"{URL}/{project['id']}")).status_code == 403
    assert (await client.get(f"{URL}/{project['id']}")).json()["name"] == "Cedar Heights"
    assert (await client.get(URL)).json()["total"] == 1


# --- deleting: only a project that holds nothing -----------------------------------------------

HAS_DATA = "This project has data (towers, flats, leads or bookings). Archive it instead."


async def test_an_empty_project_can_be_deleted_even_when_it_was_set_up(
    client: AsyncClient,
) -> None:
    project = await make(client, **DETAILS)
    await client.patch(f"{URL}/{project['id']}", json={"status": "archived"})
    assert (await client.delete(f"{URL}/{project['id']}")).status_code == 204
    assert (await client.get(f"{URL}/{project['id']}")).status_code == 404


async def test_a_project_with_a_tower_cannot_be_deleted(client: AsyncClient) -> None:
    project = await make(client)
    tower = await client.post(f"{URL}/{project['id']}/towers", json={"name": "A", "floors": 5})
    assert tower.status_code == 201, tower.text
    response = await client.delete(f"{URL}/{project['id']}")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"
    assert response.json()["error"]["message"] == HAS_DATA
    assert (await client.get(f"{URL}/{project['id']}")).status_code == 200


async def test_a_project_with_a_lead_cannot_be_deleted(client: AsyncClient) -> None:
    project = await make(client)
    source = await client.post("/api/v1/lead-sources", json={"name": "Walk-in", "kind": "offline"})
    assert source.status_code == 201, source.text
    lead = await client.post(
        f"{URL}/{project['id']}/leads",
        json={"source_id": source.json()["id"], "first_name": "Asha", "phone": "+919876543210"},
    )
    assert lead.status_code == 201, lead.text
    response = await client.delete(f"{URL}/{project['id']}")
    assert response.status_code == 409
    assert response.json()["error"]["message"] == HAS_DATA


async def test_a_parking_area_or_a_payment_plan_alone_is_data(client: AsyncClient) -> None:
    """Each kind of data is enough by itself: the check is one EXISTS per table."""
    parking = f"{URL}/{(await make(client, code='one'))['id']}"
    planned = f"{URL}/{(await make(client, code='two'))['id']}"
    area = await client.post(f"{parking}/parking-areas", json={"name": "Basement"})
    assert area.status_code == 201, area.text
    milestone = {"name": "Booking", "percent": "100", "trigger": "on_booking", "due_in_days": 7}
    plan = await client.post(
        f"{planned}/payment-plans",
        json={"name": "Standard", "is_default": True, "milestones": [milestone]},
    )
    assert plan.status_code == 201, plan.text
    for path in (parking, planned):
        response = await client.delete(path)
        assert response.status_code == 409, path
        assert response.json()["error"]["message"] == HAS_DATA


async def test_data_in_another_project_does_not_block_a_delete(client: AsyncClient) -> None:
    busy = await make(client, code="busy")
    empty = await make(client, code="empty")
    await client.post(f"{URL}/{busy['id']}/towers", json={"name": "A", "floors": 5})
    assert (await client.delete(f"{URL}/{empty['id']}")).status_code == 204
    assert (await client.delete(f"{URL}/{busy['id']}")).status_code == 409
