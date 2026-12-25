"""Admin endpoints: users, invitations, roles and the audit log (AUTH_REQUIREMENTS sections 6, 7, 8).

Each test runs as the superuser and as a plain role, where row level security really applies.
"""

import itertools
import time
import uuid
from typing import cast

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tenancy import clear_bindings
from app.modules.auth.service import IdentityService
from tests.conftest import AppRole
from tests.support import GOOD_PASSWORD, SYSTEM
from tests.test_flows_api import Outbox

A = "/api/v1/admin"
PW = GOOD_PASSWORD


@pytest.fixture
async def world(identity: IdentityService) -> dict[str, object]:
    """Two organizations; Acme has an admin, a viewer and a project manager."""
    acme = await identity.create_organization("Acme Builders", SYSTEM)
    beta = await identity.create_organization("Beta Builders", SYSTEM)
    for org, role, email in (
        (acme, "Administrator", "admin@acme.test"),
        (acme, "Viewer", "viewer@acme.test"),
        (acme, "Project manager", "pm@acme.test"),
        (beta, "Administrator", "admin@beta.test"),
    ):
        await identity.create_user(
            org.id, role_name=role, email=email, name=email.split("@")[0].title() + " Person",
            password=PW, context=SYSTEM,
        )  # fmt: skip
    return {"acme": acme.id, "beta": beta.id}


@pytest.fixture(params=["superuser", "restricted"])
async def api(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    session: AsyncSession,
    app_role: AppRole,
    world: dict[str, object],
) -> AsyncClient:
    app = client._transport.app  # type: ignore[attr-defined]
    assert isinstance(app, FastAPI)
    app.state.email_sender = Outbox()
    _TOKENS.clear()  # object ids are reused between tests; never reuse a signed-in token
    await clear_bindings(session)
    if request.param == "restricted":
        await app_role.on()
    return client


def _client_ns(api: object) -> int:
    """A number that belongs to this client object alone. ``id(api)`` is reused by Python once a client is gone, so
    a token signed in by an earlier test (whose session the rebuilt database no longer has) could be picked up
    by a later one and fail with 401 ``invalid_token`` depending on how fast the run was."""
    ns = vars(api).get("_token_ns")
    if ns is None:
        ns = next(_NS)
        vars(api)["_token_ns"] = ns
    return int(ns)


_NS = itertools.count(1)
_TOKENS: dict[tuple[int, str], str] = {}
_ISSUED: dict[tuple[int, str], float] = {}
_TOKEN_REUSE_SECONDS = 420.0  # a long run must not fail on a token the server rightly expired


async def token_for(api: AsyncClient, email: str, *, fresh: bool = False) -> str:
    """Sign in once per person per test (login is throttled, as it should be)."""
    key = (_client_ns(api), email)
    if time.time() - _ISSUED.get(key, 0.0) > _TOKEN_REUSE_SECONDS:
        _TOKENS.pop(key, None)
    if fresh or key not in _TOKENS:
        api.cookies.clear()
        response = await api.post("/api/v1/auth/login", json={"email": email, "password": PW})
        assert response.status_code == 200, response.text
        _TOKENS[key] = str(response.json()["access_token"])
        _ISSUED[key] = time.time()
    return _TOKENS[key]


async def call(api: AsyncClient, method: str, path: str, who: str | None, **kw: object) -> Response:
    api.cookies.clear()
    headers = {"Authorization": f"Bearer {await token_for(api, who)}"} if who else {}
    return await api.request(method, f"{A}{path}", headers=headers, **kw)  # type: ignore[arg-type]


async def role_id(api: AsyncClient, name: str, who: str = "admin@acme.test") -> str:
    roles = (await call(api, "GET", "/roles", who)).json()
    return str(next(r["id"] for r in roles if r["name"] == name))


async def member_id(api: AsyncClient, email: str, who: str = "admin@acme.test") -> str:
    items = (await call(api, "GET", "/users?limit=100", who)).json()["items"]
    return str(next(m["id"] for m in items if m["email"] == email))


async def create_project(api: AsyncClient, who: str = "admin@acme.test") -> dict[str, object]:
    api.cookies.clear()
    token = await token_for(api, who)
    response = await api.post(
        "/api/v1/projects",
        headers={"Authorization": f"Bearer {token}"},
        json={"name": "Scoped access project"},
    )
    assert response.status_code == 201, response.text
    return cast(dict[str, object], response.json())


# --- who may call ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/users"),
        ("GET", "/roles"),
        ("GET", "/module-roles?module_id=crm"),
        ("GET", "/modules/crm/members?limit=100"),
        ("GET", f"/projects/{uuid.UUID(int=1)}/roles"),
        ("GET", f"/projects/{uuid.UUID(int=1)}/members"),
        ("GET", "/audit-log"),
        ("GET", "/audit-log/export"),
    ],
)
async def test_the_admin_api_is_closed_to_the_signed_out_and_to_people_without_permission(
    api: AsyncClient, method: str, path: str
) -> None:
    assert (await call(api, method, path, None)).status_code == 401
    assert (await call(api, method, path, "viewer@acme.test")).status_code == 403


async def test_an_administrator_can_use_all_of_it(api: AsyncClient) -> None:
    for path in ("/users", "/roles", "/audit-log", "/permissions"):
        assert (await call(api, "GET", path, "admin@acme.test")).status_code == 200


# --- users ---------------------------------------------------------------------------------------


async def test_the_user_list_shows_users_and_pending_invitations(api: AsyncClient) -> None:
    viewer = await role_id(api, "Viewer")
    invited = await call(
        api, "POST", "/invitations", "admin@acme.test",
        json={"email": "new@acme.test", "role_id": viewer, "name": "Nia New"},
    )  # fmt: skip
    assert invited.status_code == 201
    listed = (await call(api, "GET", "/users", "admin@acme.test")).json()
    kinds = {m["email"]: (m["kind"], m["status"]) for m in listed["items"]}
    assert kinds["admin@acme.test"] == ("user", "active")
    assert kinds["new@acme.test"] == ("invitation", "invited")
    assert "beta" not in str(listed)  # never another organization's people
    found = (await call(api, "GET", "/users?q=nia", "admin@acme.test")).json()
    assert [m["email"] for m in found["items"]] == ["new@acme.test"]


async def test_changing_a_role_and_suspending_work_and_are_audited(api: AsyncClient) -> None:
    pm = await role_id(api, "Project manager")
    viewer_id = await member_id(api, "viewer@acme.test")
    changed = await call(
        api, "PATCH", f"/users/{viewer_id}", "admin@acme.test", json={"role_id": pm}
    )
    assert (changed.status_code, changed.json()["role_name"]) == (200, "Project manager")
    suspended = await call(
        api, "PATCH", f"/users/{viewer_id}", "admin@acme.test", json={"status": "suspended"}
    )
    assert suspended.json()["status"] == "suspended"
    api.cookies.clear()
    blocked = await api.post(
        "/api/v1/auth/login", json={"email": "viewer@acme.test", "password": PW}
    )
    assert blocked.status_code == 401
    actions = [
        e["action"]
        for e in (await call(api, "GET", "/audit-log", "admin@acme.test")).json()["items"]
    ]
    assert {"Changed role", "Suspended user"} <= set(actions)


async def test_suspending_signs_the_person_out_at_once(api: AsyncClient) -> None:
    viewer_token = await token_for(api, "viewer@acme.test")
    viewer_id = await member_id(api, "viewer@acme.test")
    await call(api, "PATCH", f"/users/{viewer_id}", "admin@acme.test", json={"status": "suspended"})
    api.cookies.clear()
    me = await api.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {viewer_token}"})
    assert me.status_code == 401


async def test_nobody_can_change_their_own_role_or_status(api: AsyncClient) -> None:
    me = await member_id(api, "admin@acme.test")
    viewer = await role_id(api, "Viewer")
    assert (
        await call(api, "PATCH", f"/users/{me}", "admin@acme.test", json={"role_id": viewer})
    ).status_code == 403
    assert (
        await call(api, "PATCH", f"/users/{me}", "admin@acme.test", json={"status": "suspended"})
    ).status_code == 403


async def test_another_organizations_user_is_not_found(api: AsyncClient) -> None:
    beta_admin = await member_id(api, "admin@beta.test", who="admin@beta.test")
    for method, body in (("PATCH", {"status": "suspended"}), ("DELETE", None)):
        kw = {"json": body} if body else {}
        assert (
            await call(api, method, f"/users/{beta_admin}", "admin@acme.test", **kw)
        ).status_code == 404


@pytest.mark.shipped_viewer
async def test_module_and_project_access_roles_and_members_are_listed(api: AsyncClient) -> None:
    crm_roles = (await call(api, "GET", "/module-roles?module_id=crm", "admin@acme.test")).json()
    assert {role["name"] for role in crm_roles} >= {"Administrator", "Viewer"}
    viewer_role = next(role for role in crm_roles if role["name"] == "Viewer")
    assert viewer_role["permissions"] == ["dashboard:view", "reports:view"]

    module_members = (
        await call(api, "GET", "/modules/crm/members?limit=100", "admin@acme.test")
    ).json()
    viewer = next(row for row in module_members["items"] if row["email"] == "viewer@acme.test")
    assert (viewer["role_name"], viewer["status"]) == ("Viewer", "active")

    project = await create_project(api)
    project_id = project["id"]
    project_roles = (
        await call(api, "GET", f"/projects/{project_id}/roles", "admin@acme.test")
    ).json()
    assert {role["name"] for role in project_roles} >= {"Administrator", "Viewer"}
    project_members = (
        await call(api, "GET", f"/projects/{project_id}/members?limit=100", "admin@acme.test")
    ).json()
    viewer = next(row for row in project_members["items"] if row["email"] == "viewer@acme.test")
    assert (viewer["role_name"], viewer["status"]) == ("Viewer", "active")


async def test_scoped_roles_can_be_assigned_suspended_and_removed(api: AsyncClient) -> None:
    viewer_id = await member_id(api, "viewer@acme.test")
    crm_roles = (await call(api, "GET", "/module-roles?module_id=crm", "admin@acme.test")).json()
    crm_admin = next(role for role in crm_roles if role["name"] == "Administrator")
    module_path = f"/modules/crm/members/{viewer_id}"

    assigned = await call(
        api, "PUT", module_path, "admin@acme.test", json={"role_id": crm_admin["id"]}
    )
    assert assigned.status_code == 204
    members = (await call(api, "GET", "/modules/crm/members?limit=100", "admin@acme.test")).json()[
        "items"
    ]
    viewer = next(row for row in members if row["user_id"] == viewer_id)
    assert viewer["role_name"] == "Administrator"

    paused = await call(api, "PATCH", module_path, "admin@acme.test", json={"status": "suspended"})
    assert paused.status_code == 204
    members = (await call(api, "GET", "/modules/crm/members?limit=100", "admin@acme.test")).json()[
        "items"
    ]
    assert next(row for row in members if row["user_id"] == viewer_id)["status"] == "suspended"

    project = await create_project(api)
    project_id = project["id"]
    project_roles = (
        await call(api, "GET", f"/projects/{project_id}/roles", "admin@acme.test")
    ).json()
    project_admin = next(role for role in project_roles if role["name"] == "Administrator")
    project_path = f"/projects/{project_id}/members/{viewer_id}"
    assigned = await call(
        api, "PUT", project_path, "admin@acme.test", json={"role_id": project_admin["id"]}
    )
    assert assigned.status_code == 204
    members = (
        await call(api, "GET", f"/projects/{project_id}/members?limit=100", "admin@acme.test")
    ).json()["items"]
    assert next(row for row in members if row["user_id"] == viewer_id)["role_name"] == (
        "Administrator"
    )

    paused = await call(api, "PATCH", project_path, "admin@acme.test", json={"status": "suspended"})
    assert paused.status_code == 204
    removed = await call(api, "DELETE", project_path, "admin@acme.test")
    assert removed.status_code == 204
    members = (
        await call(api, "GET", f"/projects/{project_id}/members?limit=100", "admin@acme.test")
    ).json()["items"]
    assert all(row["user_id"] != viewer_id for row in members)

    restored = await call(api, "PATCH", module_path, "admin@acme.test", json={"status": "active"})
    assert restored.status_code == 204
    removed = await call(api, "DELETE", module_path, "admin@acme.test")
    assert removed.status_code == 204


async def test_scoped_membership_patch_requires_exactly_one_change(api: AsyncClient) -> None:
    viewer_id = await member_id(api, "viewer@acme.test")
    crm_roles = (await call(api, "GET", "/module-roles?module_id=crm", "admin@acme.test")).json()
    viewer_role = next(role for role in crm_roles if role["name"] == "Viewer")
    path = f"/modules/crm/members/{viewer_id}"

    empty = await call(api, "PATCH", path, "admin@acme.test", json={})
    both = await call(
        api,
        "PATCH",
        path,
        "admin@acme.test",
        json={"role_id": viewer_role["id"], "status": "suspended"},
    )
    assert empty.status_code == 422
    assert both.status_code == 422


async def test_scoped_access_routes_do_not_cross_organizations(api: AsyncClient) -> None:
    beta_user_id = await member_id(api, "admin@beta.test", who="admin@beta.test")
    crm_roles = (await call(api, "GET", "/module-roles?module_id=crm", "admin@acme.test")).json()
    crm_admin = next(role for role in crm_roles if role["name"] == "Administrator")
    cross_user = await call(
        api,
        "PUT",
        f"/modules/crm/members/{beta_user_id}",
        "admin@acme.test",
        json={"role_id": crm_admin["id"]},
    )
    assert cross_user.status_code == 404

    beta_project = await create_project(api, "admin@beta.test")
    for path in (
        f"/projects/{beta_project['id']}/roles",
        f"/projects/{beta_project['id']}/members?limit=100",
    ):
        assert (await call(api, "GET", path, "admin@acme.test")).status_code == 404


async def test_scoped_role_assignment_cannot_escalate_permissions(api: AsyncClient) -> None:
    manager = await call(
        api,
        "POST",
        "/roles",
        "admin@acme.test",
        json={"name": "Access manager", "permissions": ["users:manage"]},
    )
    pm_id = await member_id(api, "pm@acme.test")
    assert (
        await call(
            api,
            "PATCH",
            f"/users/{pm_id}",
            "admin@acme.test",
            json={"role_id": manager.json()["id"]},
        )
    ).status_code == 200
    assert (
        await call(
            api,
            "PATCH",
            f"/modules/crm/members/{pm_id}",
            "admin@acme.test",
            json={"status": "suspended"},
        )
    ).status_code == 204

    viewer_id = await member_id(api, "viewer@acme.test")
    crm_roles = (await call(api, "GET", "/module-roles?module_id=crm", "admin@acme.test")).json()
    crm_admin = next(role for role in crm_roles if role["name"] == "Administrator")
    attempt = await call(
        api,
        "PUT",
        f"/modules/crm/members/{viewer_id}",
        "pm@acme.test",
        json={"role_id": crm_admin["id"]},
    )
    assert attempt.status_code == 403


async def test_deleting_a_user_works_and_is_audited(api: AsyncClient) -> None:
    viewer_id = await member_id(api, "viewer@acme.test")
    assert (await call(api, "DELETE", f"/users/{viewer_id}", "admin@acme.test")).status_code == 204
    emails = [
        m["email"] for m in (await call(api, "GET", "/users", "admin@acme.test")).json()["items"]
    ]
    assert "viewer@acme.test" not in emails
    log = (await call(api, "GET", "/audit-log?q=deleted", "admin@acme.test")).json()["items"]
    assert any(e["action"] == "Deleted user" for e in log)


async def test_unknown_fields_in_an_update_are_errors(api: AsyncClient) -> None:
    viewer_id = await member_id(api, "viewer@acme.test")
    bad = await call(
        api, "PATCH", f"/users/{viewer_id}", "admin@acme.test", json={"email": "x@y.test"}
    )
    assert bad.status_code == 422
    empty = await call(api, "PATCH", f"/users/{viewer_id}", "admin@acme.test", json={})
    assert empty.status_code == 422


# --- invitations ---------------------------------------------------------------------------------


async def test_inviting_resending_and_revoking(api: AsyncClient) -> None:
    viewer = await role_id(api, "Viewer")
    first = (
        await call(
            api,
            "POST",
            "/invitations",
            "admin@acme.test",
            json={"email": "N@Acme.test", "role_id": viewer},
        )
    ).json()
    assert first["email"] == "n@acme.test"
    again = (
        await call(api, "POST", f"/invitations/{first['id']}/resend", "admin@acme.test")
    ).json()
    assert again["id"] != first["id"]  # a new invitation; the old link is revoked
    pending = [
        m
        for m in (await call(api, "GET", "/users", "admin@acme.test")).json()["items"]
        if m["kind"] == "invitation"
    ]
    assert len(pending) == 1
    assert (
        await call(api, "DELETE", f"/invitations/{again['id']}", "admin@acme.test")
    ).status_code == 204
    assert (
        await call(api, "DELETE", f"/invitations/{again['id']}", "admin@acme.test")
    ).status_code == 404


async def test_inviting_an_existing_user_or_an_unknown_role_fails(api: AsyncClient) -> None:
    viewer = await role_id(api, "Viewer")
    taken = await call(
        api,
        "POST",
        "/invitations",
        "admin@acme.test",
        json={"email": "pm@acme.test", "role_id": viewer},
    )
    assert taken.status_code == 409
    other_org = await call(
        api,
        "POST",
        "/invitations",
        "admin@acme.test",
        json={"email": "admin@beta.test", "role_id": viewer},
    )
    assert other_org.status_code == 409
    missing = await call(api, "POST", "/invitations", "admin@acme.test",
                         json={"email": "z@acme.test", "role_id": "00000000-0000-4000-8000-000000000000"})  # fmt: skip
    assert missing.status_code == 404


# --- roles ---------------------------------------------------------------------------------------


async def test_roles_can_be_created_updated_and_deleted(api: AsyncClient) -> None:
    created = await call(api, "POST", "/roles", "admin@acme.test",
                         json={"name": "Auditor", "description": "Reads", "permissions": ["audit:view", "dashboard:view"]})  # fmt: skip
    assert created.status_code == 201
    role = created.json()
    assert (role["is_system"], role["user_count"]) == (False, 0)
    assert role["permissions"] == ["audit:view", "dashboard:view"]
    updated = await call(api, "PATCH", f"/roles/{role['id']}", "admin@acme.test",
                         json={"name": "Auditors", "permissions": ["audit:view"]})  # fmt: skip
    assert (updated.json()["name"], updated.json()["permissions"]) == ("Auditors", ["audit:view"])
    detail = [
        e["detail"]
        for e in (await call(api, "GET", "/audit-log?category=Roles", "admin@acme.test")).json()[
            "items"
        ]
    ]
    assert any("-dashboard:view" in d for d in detail)  # the change is recorded precisely
    assert (await call(api, "DELETE", f"/roles/{role['id']}", "admin@acme.test")).status_code == 204


async def test_the_administrator_role_is_locked_and_resolves_to_everything(
    api: AsyncClient,
) -> None:
    roles = (await call(api, "GET", "/roles", "admin@acme.test")).json()
    admin = next(r for r in roles if r["name"] == "Administrator")
    assert admin["is_system"]
    assert "audit:view" in admin["permissions"]
    for method, kw in (("PATCH", {"json": {"name": "Boss"}}), ("DELETE", {})):
        refused = await call(api, method, f"/roles/{admin['id']}", "admin@acme.test", **kw)
        assert (refused.status_code, refused.json()["error"]["code"]) == (403, "role_locked")


async def test_role_input_is_validated(api: AsyncClient) -> None:
    unknown = await call(
        api,
        "POST",
        "/roles",
        "admin@acme.test",
        json={"name": "X", "permissions": ["finance:record_payments"]},
    )
    assert unknown.status_code == 422
    assert "Unknown permission" in str(unknown.json())
    duplicate = await call(
        api, "POST", "/roles", "admin@acme.test", json={"name": "viewer", "permissions": []}
    )
    assert duplicate.status_code in (
        201,
        409,
    )  # names are case-sensitive; exact duplicates conflict
    exact = await call(
        api, "POST", "/roles", "admin@acme.test", json={"name": "Viewer", "permissions": []}
    )
    assert exact.status_code == 409
    assert (
        await call(api, "POST", "/roles", "admin@acme.test", json={"name": "X", "color": "red"})
    ).status_code == 422


async def test_a_role_in_use_cannot_be_deleted(api: AsyncClient) -> None:
    viewer = await role_id(api, "Viewer")
    refused = await call(api, "DELETE", f"/roles/{viewer}", "admin@acme.test")
    assert refused.status_code == 409
    assert "1 user(s)" in refused.json()["error"]["message"]
    roles = (await call(api, "GET", "/roles", "admin@acme.test")).json()
    assert next(r for r in roles if r["name"] == "Viewer")["user_count"] == 1


async def test_you_cannot_grant_permissions_you_do_not_hold(api: AsyncClient) -> None:
    await call(api, "POST", "/roles", "admin@acme.test",
               json={"name": "Role editor", "permissions": ["roles:manage", "dashboard:view"]})  # fmt: skip
    pm_id = await member_id(api, "pm@acme.test")
    await call(
        api,
        "PATCH",
        f"/users/{pm_id}",
        "admin@acme.test",
        json={"role_id": await role_id(api, "Role editor")},
    )
    greedy = await call(
        api,
        "POST",
        "/roles",
        "pm@acme.test",
        json={"name": "Greedy", "permissions": ["finance:close_period"]},
    )
    assert greedy.status_code == 403
    fine = await call(
        api,
        "POST",
        "/roles",
        "pm@acme.test",
        json={"name": "Small", "permissions": ["dashboard:view"]},
    )
    assert fine.status_code == 201
    own = await role_id(api, "Role editor", who="pm@acme.test")
    assert (
        await call(
            api, "PATCH", f"/roles/{own}", "pm@acme.test", json={"permissions": ["roles:manage"]}
        )
    ).status_code == 403


async def test_another_organizations_role_is_not_found(api: AsyncClient) -> None:
    beta_viewer = await role_id(api, "Viewer", who="admin@beta.test")
    assert (
        await call(
            api, "PATCH", f"/roles/{beta_viewer}", "admin@acme.test", json={"name": "Hijack"}
        )
    ).status_code == 404
    assert (
        await call(api, "DELETE", f"/roles/{beta_viewer}", "admin@acme.test")
    ).status_code == 404


# --- audit log -----------------------------------------------------------------------------------


async def test_the_audit_log_is_scoped_filtered_and_paged(api: AsyncClient) -> None:
    await call(api, "POST", "/roles", "admin@acme.test", json={"name": "Extra", "permissions": []})
    acme = (await call(api, "GET", "/audit-log?limit=2", "admin@acme.test")).json()
    assert acme["limit"] == 2
    assert len(acme["items"]) == 2
    assert acme["total"] > 2
    assert (
        await call(api, "GET", "/audit-log?limit=101", "admin@acme.test")
    ).status_code == 422  # capped at 100
    roles_only = (await call(api, "GET", "/audit-log?category=Roles", "admin@acme.test")).json()
    assert {e["category"] for e in roles_only["items"]} == {"Roles"}
    assert (
        await call(api, "GET", "/audit-log?category=Nope", "admin@acme.test")
    ).status_code == 422
    beta = (await call(api, "GET", "/audit-log?limit=100", "admin@beta.test")).json()
    assert all("Extra" not in e["detail"] for e in beta["items"])  # another organization's entries


async def test_the_export_is_a_csv_that_cannot_run_formulas(api: AsyncClient) -> None:
    await call(
        api,
        "POST",
        "/roles",
        "admin@acme.test",
        json={"name": '=HYPERLINK("http://evil")', "permissions": []},
    )
    response = await call(api, "GET", "/audit-log/export", "admin@acme.test")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    lines = response.text.splitlines()
    assert lines[0].startswith("time,actor,category,action")
    assert len(lines) > 3
    assert "'=HYPERLINK" in response.text  # neutralised with a leading apostrophe
    assert ",=HYPERLINK" not in response.text


async def test_nothing_in_the_audit_log_holds_a_secret(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    viewer = await role_id(api, "Viewer")
    await call(
        api,
        "POST",
        "/invitations",
        "admin@acme.test",
        json={"email": "s@acme.test", "role_id": viewer},
    )
    text_dump = (await call(api, "GET", "/audit-log/export", "admin@acme.test")).text
    assert PW not in text_dump
    assert "argon2" not in text_dump
    assert "token" not in text_dump.lower()
    await app_role.off()
    await session.execute(text("select 1"))


# --- rules that need a specific set-up ----------------------------------------------------------


async def test_only_an_administrator_can_change_an_administrator(
    api: AsyncClient, identity: IdentityService, world: dict[str, object]
) -> None:
    made = await call(
        api, "POST", "/roles", "admin@acme.test",
        json={"name": "Manager", "permissions": ["users:manage", "dashboard:view"]},
    )  # fmt: skip
    assert made.status_code == 201
    await identity.create_user(
        world["acme"], role_name="Manager", email="mgr@acme.test",  # type: ignore[arg-type]
        name="Mgr Person", password=PW, context=SYSTEM,
    )  # fmt: skip
    admin_id = await member_id(api, "admin@acme.test")
    attempt = await call(
        api, "PATCH", f"/users/{admin_id}", "mgr@acme.test", json={"status": "suspended"}
    )
    assert attempt.status_code == 403
    assert (await call(api, "DELETE", f"/users/{admin_id}", "mgr@acme.test")).status_code == 403


async def test_one_administrator_can_demote_another_when_two_exist(api: AsyncClient) -> None:
    admin_role = await role_id(api, "Administrator")
    viewer_role = await role_id(api, "Viewer")
    pm_id = await member_id(api, "pm@acme.test")
    first = await member_id(api, "admin@acme.test")
    await call(api, "PATCH", f"/users/{pm_id}", "admin@acme.test", json={"role_id": admin_role})
    demoted = await call(
        api, "PATCH", f"/users/{first}", "pm@acme.test", json={"role_id": viewer_role}
    )
    assert demoted.status_code == 200


async def test_the_last_active_administrator_is_protected(
    identity: IdentityService, session: AsyncSession, world: dict[str, object]
) -> None:
    """Reachable only by a race (two admins removing each other), so it is tested on the service."""
    from app.modules.auth.admin_service import AdminService
    from app.modules.auth.errors import LastAdministratorError

    org = world["acme"]
    assert isinstance(org, uuid.UUID)
    await clear_bindings(session)
    from app.db.tenancy import bind_tenant

    await bind_tenant(session, org)
    admin = await identity.repo.get_user_by_email(org, "admin@acme.test")
    assert admin is not None
    service = AdminService(identity)
    with pytest.raises(LastAdministratorError):
        await service._ensure_not_last_admin(org, admin)
    await identity.create_user(
        org, role_name="Administrator", email="second@acme.test",
        name="Second Admin", password=PW, context=SYSTEM,
    )  # fmt: skip
    await service._ensure_not_last_admin(org, admin)  # two now: allowed


async def test_no_privilege_escalation_through_invitations(api: AsyncClient) -> None:
    await call(api, "POST", "/roles", "admin@acme.test",
               json={"name": "Inviter", "permissions": ["users:invite", "dashboard:view"]})  # fmt: skip
    await call(api, "POST", "/roles", "admin@acme.test",
               json={"name": "Dash only", "permissions": ["dashboard:view"]})  # fmt: skip
    admin_role = await role_id(api, "Administrator")
    dash = await role_id(api, "Dash only")
    pm_role = await role_id(api, "Project manager")
    pm_id = await member_id(api, "pm@acme.test")
    await call(
        api,
        "PATCH",
        f"/users/{pm_id}",
        "admin@acme.test",
        json={"role_id": await role_id(api, "Inviter")},
    )

    def invite(role: str, name: str) -> dict[str, str]:
        return {"email": f"{name}@acme.test", "role_id": role}

    # Cannot invite an Administrator, nor a role holding permissions the inviter lacks...
    assert (
        await call(api, "POST", "/invitations", "pm@acme.test", json=invite(admin_role, "a1"))
    ).status_code == 403
    assert (
        await call(api, "POST", "/invitations", "pm@acme.test", json=invite(pm_role, "a2"))
    ).status_code == 403
    # ...but can invite into a role that is a subset of their own.
    assert (
        await call(api, "POST", "/invitations", "pm@acme.test", json=invite(dash, "a3"))
    ).status_code == 201


async def test_a_custom_role_made_in_site_configuration_works_in_the_crm(api: AsyncClient) -> None:
    """The Roles page is where an admin makes a role and ticks permissions. The CRM sidebar reads
    the CRM module role of the same name, so it must be created, kept in step and removed with it."""
    admin = "admin@acme.test"
    project = await create_project(api)

    async def crm_role(name: str) -> dict[str, object] | None:
        roles = (await call(api, "GET", "/module-roles?module_id=crm", admin)).json()
        return next((r for r in roles if r["name"] == name), None)

    created = await call(api, "POST", "/roles", admin,
                         json={"name": "Inventory desk", "description": "Units",
                               "permissions": ["dashboard:view", "inventory:view", "inventory:hold",
                                               "hrms:view"]})  # fmt: skip
    assert created.status_code == 201, created.text
    site_role = created.json()

    # Made: the CRM role exists with the CRM permissions only, and so does the project role.
    crm = await crm_role("Inventory desk")
    assert crm is not None
    assert crm["permissions"] == ["dashboard:view", "inventory:hold", "inventory:view"]
    project_roles = (await call(api, "GET", f"/projects/{project['id']}/roles", admin)).json()
    assert "Inventory desk" in {r["name"] for r in project_roles}

    # Given to a person in Module access: they hold exactly those CRM permissions.
    viewer = await member_id(api, "viewer@acme.test")
    assigned = await call(api, "PUT", f"/modules/crm/members/{viewer}", admin,
                          json={"role_id": crm["id"]})  # fmt: skip
    assert assigned.status_code == 204, assigned.text
    me = (await call(api, "GET", "/modules/crm/members?limit=100", admin)).json()["items"]
    assert next(m for m in me if m["email"] == "viewer@acme.test")["role_name"] == "Inventory desk"
    api.cookies.clear()
    session = await api.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {await token_for(api, 'viewer@acme.test', fresh=True)}"},
    )
    assert session.json()["module_permissions"]["crm"] == [
        "dashboard:view",
        "inventory:hold",
        "inventory:view",
    ]

    # Edited on the Roles page: the CRM role follows, including what was switched off.
    edited = await call(api, "PATCH", f"/roles/{site_role['id']}", admin,
                        json={"permissions": ["dashboard:view", "inventory:view", "finance:view"]})  # fmt: skip
    assert edited.status_code == 200, edited.text
    crm = await crm_role("Inventory desk")
    assert crm is not None
    assert crm["permissions"] == ["dashboard:view", "finance:view", "inventory:view"]

    # Renamed: still one CRM role, under the new name.
    await call(api, "PATCH", f"/roles/{site_role['id']}", admin, json={"name": "Stock desk"})
    assert await crm_role("Inventory desk") is None
    assert await crm_role("Stock desk") is not None

    # In use in the CRM: the Roles page refuses to delete it. Once released, it goes with its copies.
    assert (await call(api, "DELETE", f"/roles/{site_role['id']}", admin)).status_code == 409
    stock = await crm_role("Stock desk")
    assert stock is not None
    released = await call(api, "DELETE", f"/modules/crm/members/{viewer}", admin)
    assert released.status_code == 204, released.text
    assert (await call(api, "DELETE", f"/roles/{site_role['id']}", admin)).status_code == 204
    assert await crm_role("Stock desk") is None
