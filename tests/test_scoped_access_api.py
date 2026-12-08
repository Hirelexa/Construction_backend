"""Scoped access over HTTP: organization switching, module and project members, scoped invitations."""

import uuid

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response

from app.modules.auth.service import IdentityService
from tests.support import GOOD_PASSWORD, SYSTEM
from tests.test_flows_api import Outbox

AUTH = "/api/v1/auth"
ADMIN = "/api/v1/admin"


@pytest.fixture
async def world(identity: IdentityService, client: AsyncClient) -> dict[str, uuid.UUID]:
    alpha = await identity.create_organization("Alpha Scoped", SYSTEM)
    beta = await identity.create_organization("Beta Scoped", SYSTEM)
    for org, role, email in (
        (alpha, "Administrator", "boss@scoped.test"),
        (alpha, "Viewer", "staff@scoped.test"),
        (beta, "Viewer", "boss@scoped.test"),
    ):
        await identity.create_user(
            org.id, role_name=role, email=email, name="Scoped Person",
            password=GOOD_PASSWORD, context=SYSTEM,
        )  # fmt: skip
    app = client._transport.app  # type: ignore[attr-defined]
    assert isinstance(app, FastAPI)
    app.state.email_sender = Outbox()
    return {"alpha": alpha.id, "beta": beta.id}


async def sign_in(
    api: AsyncClient, email: str, organization_id: uuid.UUID | None = None
) -> dict[str, str]:
    api.cookies.clear()
    body: dict[str, object] = {"email": email, "password": GOOD_PASSWORD}
    if organization_id is not None:
        body["organization_id"] = str(organization_id)
    response = await api.post(f"{AUTH}/login", json=body)
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def member_id(api: AsyncClient, headers: dict[str, str], email: str) -> str:
    users = (await api.get(f"{ADMIN}/users", headers=headers)).json()["items"]
    return str(next(u["id"] for u in users if u["email"] == email and u["kind"] == "user"))


def ok(response: Response, code: int = 200) -> Response:
    assert response.status_code == code, response.text
    return response


async def test_an_account_lists_its_organizations_and_switches_between_them(
    client: AsyncClient, world: dict[str, uuid.UUID]
) -> None:
    headers = await sign_in(client, "boss@scoped.test", world["alpha"])
    listed = ok(await client.get(f"{AUTH}/organizations", headers=headers)).json()
    assert {row["id"] for row in listed} == {str(world["alpha"]), str(world["beta"])}

    switched = ok(
        await client.post(
            f"{AUTH}/switch-organization",
            params={"organization_id": str(world["beta"])},
            headers=headers,
        )
    ).json()
    assert switched["access_token"]
    new_headers = {"Authorization": f"Bearer {switched['access_token']}"}
    me = ok(await client.get(f"{AUTH}/me", headers=new_headers)).json()
    assert me["role"]["name"] == "Viewer"


async def test_signing_in_without_naming_an_organization_works_for_a_multi_organization_account(
    client: AsyncClient, world: dict[str, uuid.UUID]
) -> None:
    """The same email in two organizations used to make login fail with a server error."""
    headers = await sign_in(client, "boss@scoped.test")
    me = ok(await client.get(f"{AUTH}/me", headers=headers)).json()
    assert me["email"] == "boss@scoped.test"


async def test_switching_to_an_organization_you_do_not_belong_to_is_refused(
    client: AsyncClient, world: dict[str, uuid.UUID]
) -> None:
    headers = await sign_in(client, "staff@scoped.test")
    refused = await client.post(
        f"{AUTH}/switch-organization",
        params={"organization_id": str(world["beta"])},
        headers=headers,
    )
    assert refused.status_code == 401
    unknown = await client.post(
        f"{AUTH}/switch-organization",
        params={"organization_id": str(uuid.uuid4())},
        headers=headers,
    )
    assert unknown.status_code == 401


async def test_module_roles_and_members_can_be_managed(
    client: AsyncClient, world: dict[str, uuid.UUID]
) -> None:
    headers = await sign_in(client, "boss@scoped.test", world["alpha"])
    for module in ("crm", "hrms"):
        roles = ok(
            await client.get(f"{ADMIN}/module-roles", params={"module_id": module}, headers=headers)
        ).json()
        assert roles
        assert all(r["permissions"] is not None for r in roles)
    staff = await member_id(client, headers, "staff@scoped.test")
    base = f"{ADMIN}/modules/crm/members"
    roles = ok(
        await client.get(f"{ADMIN}/module-roles", params={"module_id": "crm"}, headers=headers)
    ).json()
    other_role = roles[-1]["id"]

    listed = ok(await client.get(base, headers=headers)).json()
    assert any(m["user_id"] == staff for m in listed["items"])

    ok(await client.put(f"{base}/{staff}", json={"role_id": other_role}, headers=headers), 204)
    ok(await client.patch(f"{base}/{staff}", json={"status": "suspended"}, headers=headers), 204)
    ok(await client.patch(f"{base}/{staff}", json={"role_id": other_role}, headers=headers), 204)
    ok(await client.patch(f"{base}/{staff}", json={"status": "active"}, headers=headers), 204)
    ok(await client.delete(f"{base}/{staff}", headers=headers), 204)
    gone = ok(await client.get(base, headers=headers)).json()
    assert all(m["user_id"] != staff for m in gone["items"])

    unknown_user = await client.delete(f"{base}/{uuid.uuid4()}", headers=headers)
    assert unknown_user.status_code in {404, 204}
    bad = await client.patch(f"{base}/{staff}", json={}, headers=headers)
    assert bad.status_code == 422


async def test_project_roles_and_members_can_be_managed(
    client: AsyncClient, world: dict[str, uuid.UUID]
) -> None:
    headers = await sign_in(client, "boss@scoped.test", world["alpha"])
    project = ok(
        await client.post("/api/v1/projects", json={"name": "Scoped Tower"}, headers=headers), 201
    ).json()
    base = f"{ADMIN}/projects/{project['id']}"
    roles = ok(await client.get(f"{base}/roles", headers=headers)).json()
    assert roles
    staff = await member_id(client, headers, "staff@scoped.test")

    ok(
        await client.put(
            f"{base}/members/{staff}", json={"role_id": roles[0]["id"]}, headers=headers
        ),
        204,
    )
    listed = ok(await client.get(f"{base}/members", headers=headers)).json()
    assert any(m["user_id"] == staff for m in listed["items"])
    ok(
        await client.patch(
            f"{base}/members/{staff}", json={"status": "suspended"}, headers=headers
        ),
        204,
    )
    ok(
        await client.patch(
            f"{base}/members/{staff}", json={"role_id": roles[-1]["id"]}, headers=headers
        ),
        204,
    )
    ok(await client.delete(f"{base}/members/{staff}", headers=headers), 204)

    missing = f"{ADMIN}/projects/{uuid.uuid4()}"
    assert (await client.get(f"{missing}/roles", headers=headers)).status_code == 404
    assert (await client.get(f"{missing}/members", headers=headers)).status_code == 404


async def test_module_and_project_invitations_are_created_and_accepted(
    client: AsyncClient, world: dict[str, uuid.UUID]
) -> None:
    headers = await sign_in(client, "boss@scoped.test", world["alpha"])
    outbox = client._transport.app.state.email_sender  # type: ignore[attr-defined]
    project = ok(
        await client.post("/api/v1/projects", json={"name": "Invite Tower"}, headers=headers), 201
    ).json()
    project_roles = ok(
        await client.get(f"{ADMIN}/projects/{project['id']}/roles", headers=headers)
    ).json()
    module_roles = ok(
        await client.get(f"{ADMIN}/module-roles", params={"module_id": "hrms"}, headers=headers)
    ).json()

    module_invite = await client.post(
        f"{ADMIN}/invitations",
        json={
            "email": "hr-new@scoped.test",
            "target_type": "module",
            "target_module_id": "hrms",
            "module_role_id": module_roles[0]["id"],
        },
        headers=headers,
    )
    ok(module_invite, 201)
    project_invite = await client.post(
        f"{ADMIN}/invitations",
        json={
            "email": "site-new@scoped.test",
            "target_type": "project",
            "target_project_id": project["id"],
            "project_role_id": project_roles[0]["id"],
        },
        headers=headers,
    )
    ok(project_invite, 201)

    for email in ("hr-new@scoped.test", "site-new@scoped.test"):
        index = next(i for i, mail in enumerate(outbox.sent) if mail.to == email)
        accepted = await client.post(
            f"{AUTH}/accept-invite",
            json={"token": outbox.token(index), "password": GOOD_PASSWORD, "name": "New Person"},
        )
        ok(accepted)


async def test_scoped_invitations_reject_a_target_that_does_not_match(
    client: AsyncClient, world: dict[str, uuid.UUID]
) -> None:
    headers = await sign_in(client, "boss@scoped.test", world["alpha"])
    cases = [
        {"target_type": "module"},
        {"target_type": "module", "target_module_id": "crm", "module_role_id": str(uuid.uuid4())},
        {"target_type": "project"},
        {
            "target_type": "project",
            "target_project_id": str(uuid.uuid4()),
            "project_role_id": str(uuid.uuid4()),
        },
    ]
    for case in cases:
        response = await client.post(
            f"{ADMIN}/invitations", json={"email": "bad@scoped.test", **case}, headers=headers
        )
        assert response.status_code in {404, 409, 422}, (case, response.text)


async def test_scoped_member_errors_are_reported_not_hidden(
    client: AsyncClient, world: dict[str, uuid.UUID]
) -> None:
    headers = await sign_in(client, "boss@scoped.test", world["alpha"])
    staff = await member_id(client, headers, "staff@scoped.test")
    module = f"{ADMIN}/modules/hrms/members/{staff}"
    unknown_role = {"role_id": str(uuid.uuid4())}

    assert (await client.put(module, json=unknown_role, headers=headers)).status_code == 404
    # An organization role gives no HRMS access (docs A-8): give staff an HRMS role first.
    hrms_roles = ok(
        await client.get(f"{ADMIN}/module-roles", params={"module_id": "hrms"}, headers=headers)
    ).json()
    employee = next(r["id"] for r in hrms_roles if r["name"] == "Employee")
    ok(await client.put(module, json={"role_id": employee}, headers=headers), 204)
    ok(await client.delete(module, headers=headers), 204)
    gone = await client.patch(module, json={"status": "suspended"}, headers=headers)
    assert gone.status_code == 404
    assert (
        await client.patch(module, json={"status": "active"}, headers=headers)
    ).status_code == 404
    assert (await client.delete(module, headers=headers)).status_code == 404

    project = ok(
        await client.post("/api/v1/projects", json={"name": "Error Tower"}, headers=headers), 201
    ).json()
    scope = f"{ADMIN}/projects/{project['id']}/members/{staff}"
    assert (await client.put(scope, json=unknown_role, headers=headers)).status_code == 404
    await client.delete(scope, headers=headers)  # a new project may already include staff
    assert (
        await client.patch(scope, json={"status": "active"}, headers=headers)
    ).status_code == 404
    assert (await client.delete(scope, headers=headers)).status_code == 404

    roles = ok(await client.get(f"{ADMIN}/projects/{project['id']}/roles", headers=headers)).json()
    ok(await client.put(scope, json={"role_id": roles[0]["id"]}, headers=headers), 204)
    ok(await client.patch(scope, json={"status": "suspended"}, headers=headers), 204)
    ok(await client.patch(scope, json={"status": "suspended"}, headers=headers), 204)
    ok(await client.patch(scope, json={"status": "active"}, headers=headers), 204)

    ok(await client.patch(f"{ADMIN}/users/{staff}", json={"status": "suspended"}, headers=headers))
    refused = await client.put(scope, json={"role_id": roles[0]["id"]}, headers=headers)
    assert refused.status_code == 403
    crm_roles = ok(
        await client.get(f"{ADMIN}/module-roles", params={"module_id": "crm"}, headers=headers)
    ).json()
    crm = f"{ADMIN}/modules/crm/members/{staff}"
    refused = await client.put(crm, json={"role_id": crm_roles[0]["id"]}, headers=headers)
    assert refused.status_code == 403


async def test_module_and_project_permission_dependencies_follow_membership(
    client: AsyncClient, world: dict[str, uuid.UUID]
) -> None:
    from app.modules.auth.dependencies import (
        require_module_permission,
        require_project_permission,
    )

    app = client._transport.app  # type: ignore[attr-defined]
    assert isinstance(app, FastAPI)

    async def probe() -> dict[str, bool]:
        return {"ok": True}

    headers = await sign_in(client, "boss@scoped.test", world["alpha"])
    project = ok(
        await client.post("/api/v1/projects", json={"name": "Probe Tower"}, headers=headers), 201
    ).json()
    roles = ok(await client.get(f"{ADMIN}/projects/{project['id']}/roles", headers=headers)).json()
    role = next(r for r in roles if r["permissions"])
    needed = role["permissions"][0]
    app.add_api_route(
        "/probe/projects/{project_id}",
        probe,
        dependencies=[require_project_permission("project_id", needed)],
    )
    app.add_api_route(
        "/probe/crm", probe, dependencies=[require_module_permission("crm", "marketing:view")]
    )

    staff = await member_id(client, headers, "staff@scoped.test")
    staff_headers = await sign_in(client, "staff@scoped.test")
    url = f"/probe/projects/{project['id']}"
    assert (await client.get(url, headers=staff_headers)).status_code in {200, 403}
    base = f"{ADMIN}/projects/{project['id']}/members/{staff}"
    ok(await client.put(base, json={"role_id": role["id"]}, headers=headers), 204)
    assert (await client.get(url, headers=staff_headers)).status_code == 200
    ok(await client.patch(base, json={"status": "suspended"}, headers=headers), 204)
    assert (await client.get(url, headers=staff_headers)).status_code == 403
    assert (
        await client.get("/probe/projects/not-a-uuid", headers=staff_headers)
    ).status_code == 403

    crm = f"{ADMIN}/modules/crm/members/{staff}"
    first = (await client.get("/probe/crm", headers=staff_headers)).status_code
    assert first in {200, 403}
    ok(await client.patch(crm, json={"status": "suspended"}, headers=headers), 204)
    assert (await client.get("/probe/crm", headers=staff_headers)).status_code == 403
    ok(await client.delete(crm, headers=headers), 204)
    assert (await client.get("/probe/crm", headers=staff_headers)).status_code == 403
