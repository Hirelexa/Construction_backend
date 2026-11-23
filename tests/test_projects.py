"""Projects belong to an organization: signed-in members read them, administrators change them.

Every test runs as the superuser and as a plain role, where row level security really applies.
"""

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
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
        ({"name": "No code"}, "body.code"),
        ({"code": "x", "name": "Too short code"}, "body.code"),
        ({"code": "Has Caps", "name": "Bad code"}, "body.code"),
        ({"code": "-leading", "name": "Bad code"}, "body.code"),
        ({"code": "ok-code", "name": "   "}, "body.name"),
        ({"code": "ok-code", "name": "x" * 121}, "body.name"),
        ({"code": "ok-code", "name": "Fine", "status": "archived"}, "body.status"),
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
    [{}, {"name": None}, {"status": None}, {"code": "renamed"}, {"status": "archived"}],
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
