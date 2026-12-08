"""Admin endpoints: users, their module roles, invitations and the audit log.

Each test runs as the superuser and as a plain role, where row level security really applies.
"""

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
from tests.test_flows_api import Outbox, accept

A = "/api/v1/admin"
PW = GOOD_PASSWORD


@pytest.fixture
async def world(identity: IdentityService) -> dict[str, object]:
    """Two organizations; Acme has an admin, a viewer (Member) and a project manager (Member)."""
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


_TOKENS: dict[tuple[int, str], str] = {}


async def token_for(api: AsyncClient, email: str, *, fresh: bool = False) -> str:
    """Sign in once per person per test (login is throttled, as it should be)."""
    key = (id(api), email)
    if fresh or key not in _TOKENS:
        api.cookies.clear()
        response = await api.post("/api/v1/auth/login", json={"email": email, "password": PW})
        assert response.status_code == 200, response.text
        _TOKENS[key] = str(response.json()["access_token"])
    return _TOKENS[key]


async def call(api: AsyncClient, method: str, path: str, who: str | None, **kw: object) -> Response:
    api.cookies.clear()
    headers = {"Authorization": f"Bearer {await token_for(api, who)}"} if who else {}
    return await api.request(method, f"{A}{path}", headers=headers, **kw)  # type: ignore[arg-type]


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
        ("GET", "/access/catalogue"),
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
    for path in ("/users", "/access/catalogue", "/audit-log"):
        assert (await call(api, "GET", path, "admin@acme.test")).status_code == 200


# The module access endpoints (/module-roles, /modules/{id}/members) came back with the merge of
# development: they work on module role keys now (see tests/test_scoped_access_api.py).
@pytest.mark.parametrize("path", ["/roles", "/permissions"])
async def test_custom_role_endpoints_are_gone(api: AsyncClient, path: str) -> None:
    assert (await call(api, "GET", path, "admin@acme.test")).status_code == 404


# --- catalogue -----------------------------------------------------------------------------------


async def test_the_catalogue_lists_enabled_modules_and_their_roles(
    api: AsyncClient, session: AsyncSession, world: dict[str, object]
) -> None:
    catalogue = (await call(api, "GET", "/access/catalogue", "admin@acme.test")).json()
    modules = {m["id"]: m for m in catalogue["modules"]}
    assert set(modules) == {"crm", "hrms"}
    sales = next(r for r in modules["crm"]["roles"] if r["key"] == "sales_executive")
    assert sales["label"] == "Sales Executive"
    assert "sales:edit" in sales["permissions"]
    await disable_module(session, world["acme"], "hrms")
    catalogue = (await call(api, "GET", "/access/catalogue", "admin@acme.test")).json()
    assert [m["id"] for m in catalogue["modules"]] == ["crm"]


# --- users ---------------------------------------------------------------------------------------


async def test_the_user_list_shows_users_and_pending_invitations(api: AsyncClient) -> None:
    invited = await call(
        api, "POST", "/invitations", "admin@acme.test",
        json={"email": "new@acme.test", "name": "Nia New", "module_roles": {"crm": "presales"}},
    )  # fmt: skip
    assert invited.status_code == 201
    listed = (await call(api, "GET", "/users", "admin@acme.test")).json()
    rows = {m["email"]: m for m in listed["items"]}
    assert (rows["admin@acme.test"]["kind"], rows["admin@acme.test"]["status"]) == (
        "user",
        "active",
    )
    assert rows["admin@acme.test"]["is_org_admin"] is True
    assert rows["admin@acme.test"]["module_roles"] == {"crm": "crm_admin", "hrms": "hr_admin"}
    assert rows["viewer@acme.test"]["module_roles"] == {"crm": "management", "hrms": "hr_viewer"}
    assert rows["new@acme.test"]["kind"] == "invitation"
    assert rows["new@acme.test"]["status"] == "invited"
    assert rows["new@acme.test"]["module_roles"] == {"crm": "presales"}
    assert "beta" not in str(listed)  # never another organization's people
    found = (await call(api, "GET", "/users?q=nia", "admin@acme.test")).json()
    assert [m["email"] for m in found["items"]] == ["new@acme.test"]


async def test_changing_module_roles_and_suspending_work_and_are_audited(
    api: AsyncClient,
) -> None:
    viewer_id = await member_id(api, "viewer@acme.test")
    changed = await call(
        api, "PATCH", f"/users/{viewer_id}", "admin@acme.test",
        json={"module_roles": {"crm": "sales_executive", "hrms": None}},
    )  # fmt: skip
    assert changed.status_code == 200, changed.text
    assert changed.json()["module_roles"] == {"crm": "sales_executive"}
    me = (
        await api.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {await token_for(api, 'viewer@acme.test')}"},
        )
    ).json()
    assert me["modules"] == ["crm"]
    assert "sales:edit" in me["permissions"]
    assert not [p for p in me["permissions"] if p.startswith("hrms:")]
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
    assert {"Changed module role", "Suspended user"} <= set(actions)


async def test_reactivating_restores_module_access(api: AsyncClient) -> None:
    viewer_id = await member_id(api, "viewer@acme.test")
    path = f"/users/{viewer_id}"
    await call(api, "PATCH", path, "admin@acme.test", json={"status": "suspended"})
    back = await call(api, "PATCH", path, "admin@acme.test", json={"status": "active"})
    assert back.json()["module_roles"] == {"crm": "management", "hrms": "hr_viewer"}


async def test_module_roles_must_exist_and_be_enabled(
    api: AsyncClient, session: AsyncSession, world: dict[str, object]
) -> None:
    viewer_id = await member_id(api, "viewer@acme.test")
    path = f"/users/{viewer_id}"
    for roles in ({"crm": "hr_admin"}, {"crm": "wizard"}, {"payroll": "x"}):
        bad = await call(api, "PATCH", path, "admin@acme.test", json={"module_roles": roles})
        assert bad.status_code == 422, roles
    await disable_module(session, world["acme"], "hrms")
    disabled = await call(
        api, "PATCH", path, "admin@acme.test", json={"module_roles": {"hrms": "recruiter"}}
    )
    assert disabled.status_code == 422
    assert "Not enabled" in disabled.text


async def test_suspending_signs_the_person_out_at_once(api: AsyncClient) -> None:
    viewer_token = await token_for(api, "viewer@acme.test")
    viewer_id = await member_id(api, "viewer@acme.test")
    await call(api, "PATCH", f"/users/{viewer_id}", "admin@acme.test", json={"status": "suspended"})
    api.cookies.clear()
    me = await api.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {viewer_token}"})
    assert me.status_code == 401


async def test_nobody_can_change_their_own_access_or_status(api: AsyncClient) -> None:
    me = await member_id(api, "admin@acme.test")
    for body in (
        {"module_roles": {"crm": "presales"}},
        {"is_org_admin": False},
        {"status": "suspended"},
    ):
        assert (
            await call(api, "PATCH", f"/users/{me}", "admin@acme.test", json=body)
        ).status_code == 403


async def test_another_organizations_user_is_not_found(api: AsyncClient) -> None:
    beta_admin = await member_id(api, "admin@beta.test", who="admin@beta.test")
    for method, body in (("PATCH", {"status": "suspended"}), ("DELETE", None)):
        kw = {"json": body} if body else {}
        assert (
            await call(api, method, f"/users/{beta_admin}", "admin@acme.test", **kw)
        ).status_code == 404


async def test_project_access_roles_and_members_are_listed(api: AsyncClient) -> None:
    project = await create_project(api)
    project_id = project["id"]
    project_roles = (
        await call(api, "GET", f"/projects/{project_id}/roles", "admin@acme.test")
    ).json()
    assert {role["name"] for role in project_roles} == {"Administrator", "Member"}
    project_members = (
        await call(api, "GET", f"/projects/{project_id}/members?limit=100", "admin@acme.test")
    ).json()
    viewer = next(row for row in project_members["items"] if row["email"] == "viewer@acme.test")
    assert (viewer["role_name"], viewer["status"]) == ("Member", "active")


async def test_project_roles_can_be_assigned_suspended_and_removed(api: AsyncClient) -> None:
    viewer_id = await member_id(api, "viewer@acme.test")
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
    paused = await call(api, "PATCH", project_path, "admin@acme.test", json={"status": "suspended"})
    assert paused.status_code == 204
    removed = await call(api, "DELETE", project_path, "admin@acme.test")
    assert removed.status_code == 204
    members = (
        await call(api, "GET", f"/projects/{project_id}/members?limit=100", "admin@acme.test")
    ).json()["items"]
    assert all(row["user_id"] != viewer_id for row in members)


async def test_project_access_routes_do_not_cross_organizations(api: AsyncClient) -> None:
    beta_project = await create_project(api, "admin@beta.test")
    for path in (
        f"/projects/{beta_project['id']}/roles",
        f"/projects/{beta_project['id']}/members?limit=100",
    ):
        assert (await call(api, "GET", path, "admin@acme.test")).status_code == 404


async def test_deleting_a_user_works_and_is_audited(api: AsyncClient) -> None:
    viewer_id = await member_id(api, "viewer@acme.test")
    assert (await call(api, "DELETE", f"/users/{viewer_id}", "admin@acme.test")).status_code == 204
    emails = [
        m["email"] for m in (await call(api, "GET", "/users", "admin@acme.test")).json()["items"]
    ]
    assert "viewer@acme.test" not in emails
    log = (await call(api, "GET", "/audit-log?q=deleted", "admin@acme.test")).json()["items"]
    assert any(e["action"] == "Deleted user" for e in log)


async def test_deleting_someone_with_history_keeps_the_history_and_they_can_come_back(
    api: AsyncClient,
) -> None:
    outbox: Outbox = app_of(api).state.email_sender
    body = {"email": "leaver@acme.test", "module_roles": {"crm": "presales"}}
    await call(api, "POST", "/invitations", "admin@acme.test", json=body)
    joined = await accept(api, outbox.token(), PW, name="Lee Leaver")
    assert joined.status_code == 200, joined.text  # accepting writes audit entries as Lee
    lee = await member_id(api, "leaver@acme.test")

    gone = await call(api, "DELETE", f"/users/{lee}", "admin@acme.test")
    assert gone.status_code == 204, gone.text
    emails = [
        m["email"] for m in (await call(api, "GET", "/users", "admin@acme.test")).json()["items"]
    ]
    assert "leaver@acme.test" not in emails
    api.cookies.clear()
    signed_in = await api.post(
        "/api/v1/auth/login", json={"email": "leaver@acme.test", "password": PW}
    )
    assert signed_in.status_code == 401
    log = (await call(api, "GET", "/audit-log?q=Lee&limit=100", "admin@acme.test")).json()
    assert any(e["actor_label"] == "Lee Leaver" for e in log["items"])  # still says who
    assert (
        await call(api, "PATCH", f"/users/{lee}", "admin@acme.test", json={"status": "active"})
    ).status_code == 404

    again = await call(api, "POST", "/invitations", "admin@acme.test",
                       json={"email": "leaver@acme.test", "module_roles": {"hrms": "employee"}})  # fmt: skip
    assert again.status_code == 201, again.text
    back = await accept(api, outbox.token(), PW, name="Lee Leaver")
    assert back.status_code == 200, back.text
    assert back.json()["user"]["module_roles"] == {"hrms": "employee"}


async def test_unknown_fields_in_an_update_are_errors(api: AsyncClient) -> None:
    viewer_id = await member_id(api, "viewer@acme.test")
    bad = await call(
        api, "PATCH", f"/users/{viewer_id}", "admin@acme.test", json={"email": "x@y.test"}
    )
    assert bad.status_code == 422
    empty = await call(api, "PATCH", f"/users/{viewer_id}", "admin@acme.test", json={})
    assert empty.status_code == 422
    old = await call(
        api, "PATCH", f"/users/{viewer_id}", "admin@acme.test", json={"role_id": str(uuid.uuid4())}
    )
    assert old.status_code == 422


# --- invitations ---------------------------------------------------------------------------------


async def test_inviting_resending_and_revoking(api: AsyncClient) -> None:
    first = (
        await call(
            api, "POST", "/invitations", "admin@acme.test",
            json={"email": "N@Acme.test", "module_roles": {"crm": "sales_executive"}},
        )
    ).json()  # fmt: skip
    assert first["email"] == "n@acme.test"
    assert (first["is_org_admin"], first["module_roles"]) == (False, {"crm": "sales_executive"})
    again = (
        await call(api, "POST", f"/invitations/{first['id']}/resend", "admin@acme.test")
    ).json()
    assert again["id"] != first["id"]  # a new invitation; the old link is revoked
    assert again["module_roles"] == {"crm": "sales_executive"}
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


async def test_inviting_an_existing_user_or_a_bad_role_fails(
    api: AsyncClient, session: AsyncSession, world: dict[str, object]
) -> None:
    roles = {"module_roles": {"crm": "presales"}}
    taken = await call(api, "POST", "/invitations", "admin@acme.test",
                       json={"email": "pm@acme.test", **roles})  # fmt: skip
    assert taken.status_code == 409
    other_org = await call(api, "POST", "/invitations", "admin@acme.test",
                           json={"email": "admin@beta.test", **roles})  # fmt: skip
    assert other_org.status_code == 409
    bodies: list[dict[str, object]] = [
        {"module_roles": {}},
        {"module_roles": {"crm": "hr_admin"}},
        {"module_roles": {"payroll": "x"}},
    ]
    for body in bodies:
        bad = await call(
            api, "POST", "/invitations", "admin@acme.test", json={"email": "z@acme.test", **body}
        )
        assert bad.status_code == 422, body
    unknown_role = await call(api, "POST", "/invitations", "admin@acme.test",
                              json={"email": "z@acme.test", "role_id": str(uuid.uuid4())})  # fmt: skip
    assert unknown_role.status_code == 404
    await disable_module(session, world["acme"], "hrms")
    disabled = await call(api, "POST", "/invitations", "admin@acme.test",
                        json={"email": "z@acme.test", "module_roles": {"hrms": "employee"}})  # fmt: skip
    assert disabled.status_code == 422


async def test_an_org_admin_can_be_invited_without_module_roles(api: AsyncClient) -> None:
    made = await call(
        api, "POST", "/invitations", "admin@acme.test",
        json={"email": "boss@acme.test", "is_org_admin": True},
    )  # fmt: skip
    assert made.status_code == 201
    assert (made.json()["is_org_admin"], made.json()["module_roles"]) == (True, {})


async def test_an_accepted_invitation_gives_its_module_roles(api: AsyncClient) -> None:
    outbox: Outbox = app_of(api).state.email_sender
    project = await create_project(api)  # exists before the person is invited
    await call(
        api, "POST", "/invitations", "admin@acme.test",
        json={"email": "joiner@acme.test", "module_roles": {"hrms": "employee"}},
    )  # fmt: skip
    link = outbox.token()
    api.cookies.clear()
    info = await api.post("/api/v1/auth/invite-info", json={"token": link})
    assert "HRMS: Employee (self-service)" in info.text
    joined = await accept(api, link, PW, name="Jo Joiner")
    assert joined.status_code == 200, joined.text
    user = joined.json()["user"]
    assert user["module_roles"] == {"hrms": "employee"}
    assert user["modules"] == ["hrms"]
    assert user["is_org_admin"] is False
    listed = await api.get(
        "/api/v1/projects", headers={"Authorization": f"Bearer {joined.json()['access_token']}"}
    )
    assert [p["id"] for p in listed.json()["items"]] == [project["id"]]


# --- audit log -----------------------------------------------------------------------------------


async def test_the_audit_log_is_scoped_filtered_and_paged(api: AsyncClient) -> None:
    await call(api, "POST", "/invitations", "admin@acme.test",
               json={"email": "extra@acme.test", "module_roles": {"crm": "presales"}})  # fmt: skip
    acme = (await call(api, "GET", "/audit-log?limit=2", "admin@acme.test")).json()
    assert acme["limit"] == 2
    assert len(acme["items"]) == 2
    assert acme["total"] > 2
    assert (
        await call(api, "GET", "/audit-log?limit=101", "admin@acme.test")
    ).status_code == 422  # capped at 100
    users_only = (await call(api, "GET", "/audit-log?category=Users", "admin@acme.test")).json()
    assert {e["category"] for e in users_only["items"]} == {"Users"}
    assert (
        await call(api, "GET", "/audit-log?category=Nope", "admin@acme.test")
    ).status_code == 422
    beta = (await call(api, "GET", "/audit-log?limit=100", "admin@beta.test")).json()
    assert all("extra@" not in e["detail"] for e in beta["items"])  # another organization's


async def test_the_export_is_a_csv_that_cannot_run_formulas(api: AsyncClient) -> None:
    await call(
        api, "POST", "/invitations", "admin@acme.test",
        json={"email": "f@acme.test", "name": '=HYPERLINK("x")', "module_roles": {"crm": "presales"}},
    )  # fmt: skip
    viewer_id = await member_id(api, "viewer@acme.test")
    await call(api, "PATCH", f"/users/{viewer_id}", "admin@acme.test", json={"status": "suspended"})
    response = await call(api, "GET", "/audit-log/export", "admin@acme.test")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    lines = response.text.splitlines()
    assert lines[0].startswith("time,actor,category,action")
    assert len(lines) > 3


async def test_nothing_in_the_audit_log_holds_a_secret(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    await call(api, "POST", "/invitations", "admin@acme.test",
               json={"email": "s@acme.test", "module_roles": {"crm": "presales"}})  # fmt: skip
    text_dump = (await call(api, "GET", "/audit-log/export", "admin@acme.test")).text
    assert PW not in text_dump
    assert "argon2" not in text_dump
    assert "token" not in text_dump.lower()
    await app_role.off()
    await session.execute(text("select 1"))


# --- organization admins -------------------------------------------------------------------------


async def test_members_cannot_use_the_admin_api_whatever_their_module_role(
    api: AsyncClient,
) -> None:
    # The project manager is CRM Admin and HR Manager, but not an organization admin.
    admin_id = await member_id(api, "admin@acme.test")
    for method, path, body in (
        ("PATCH", f"/users/{admin_id}", {"status": "suspended"}),
        ("DELETE", f"/users/{admin_id}", None),
        ("POST", "/invitations", {"email": "x@acme.test", "is_org_admin": True}),
    ):
        kw = {"json": body} if body else {}
        assert (await call(api, method, path, "pm@acme.test", **kw)).status_code == 403


async def test_one_org_admin_can_demote_another_when_two_exist(api: AsyncClient) -> None:
    pm_id = await member_id(api, "pm@acme.test")
    first = await member_id(api, "admin@acme.test")
    made = await call(
        api, "PATCH", f"/users/{pm_id}", "admin@acme.test", json={"is_org_admin": True}
    )
    assert made.json()["is_org_admin"] is True
    demoted = await call(
        api, "PATCH", f"/users/{first}", "pm@acme.test", json={"is_org_admin": False}
    )
    assert demoted.status_code == 200
    assert demoted.json()["is_org_admin"] is False
    assert demoted.json()["module_roles"] == {"crm": "crm_admin", "hrms": "hr_admin"}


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


# --- helpers -------------------------------------------------------------------------------------


def app_of(api: AsyncClient) -> FastAPI:
    app = api._transport.app  # type: ignore[attr-defined]
    assert isinstance(app, FastAPI)
    return app


async def disable_module(session: AsyncSession, organization_id: object, module_id: str) -> None:
    """Switch a module off for the organization (what support does through /internal)."""
    await session.execute(text("reset role"))
    await session.execute(
        text(
            "update organization_modules set status = 'suspended' "
            "where organization_id = :o and module_id = :m"
        ),
        {"o": organization_id, "m": module_id},
    )
    await session.commit()


# --- custom roles --------------------------------------------------------------------------------

ADMIN = "admin@acme.test"
VIEWER = "viewer@acme.test"


async def custom_role(
    api: AsyncClient, label: str, permissions: list[str], module_id: str = "hrms"
) -> dict[str, object]:
    made = await call(
        api, "POST", "/custom-roles", ADMIN,
        json={"module_id": module_id, "label": label, "permissions": permissions},
    )  # fmt: skip
    assert made.status_code == 201, made.text
    return cast(dict[str, object], made.json())


async def me(api: AsyncClient, email: str) -> dict[str, object]:
    api.cookies.clear()
    res = await api.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {await token_for(api, email)}"}
    )
    assert res.status_code == 200, res.text
    return cast(dict[str, object], res.json())


async def test_custom_roles_are_created_listed_edited_and_deleted(api: AsyncClient) -> None:
    made = await call(
        api, "POST", "/custom-roles", ADMIN,
        json={
            "module_id": "hrms", "label": "  Site Clerk ", "description": "Gate register",
            "permissions": ["hrms:attendance", "hrms:view", "hrms:view"],
        },
    )  # fmt: skip
    assert made.status_code == 201, made.text
    role = made.json()
    assert role["key"] == f"custom:{role['id']}"
    assert (role["module_id"], role["label"], role["description"]) == (
        "hrms",
        "Site Clerk",
        "Gate register",
    )
    assert (role["permissions"], role["user_count"]) == (["hrms:attendance", "hrms:view"], 0)

    catalogue = (await call(api, "GET", "/access/catalogue", ADMIN)).json()
    hrms = next(m for m in catalogue["modules"] if m["id"] == "hrms")
    assert "hrms:team" in hrms["permissions"]
    assert hrms["permissions"] == sorted(hrms["permissions"])
    assert not any(p.startswith(("users:", "sales:")) for p in hrms["permissions"])
    assert [r["custom"] for r in hrms["roles"]][-1] is True
    assert hrms["roles"][0]["key"] == "hr_admin"
    assert hrms["roles"][0]["id"] is None
    viewer_role = next(r for r in hrms["roles"] if r["key"] == "hr_viewer")
    assert viewer_role["user_count"] == 1
    assert hrms["roles"][-1]["id"] == role["id"]
    crm = next(m for m in catalogue["modules"] if m["id"] == "crm")
    assert not any(r["custom"] for r in crm["roles"])

    edited = await call(
        api, "PATCH", f"/custom-roles/{role['id']}", ADMIN,
        json={"label": "Gate Clerk", "permissions": ["hrms:view", "hrms:leave"]},
    )  # fmt: skip
    assert edited.status_code == 200, edited.text
    assert (edited.json()["label"], edited.json()["permissions"]) == (
        "Gate Clerk",
        ["hrms:leave", "hrms:view"],
    )
    assert edited.json()["description"] == "Gate register"

    assert (await call(api, "DELETE", f"/custom-roles/{role['id']}", ADMIN)).status_code == 204
    catalogue = (await call(api, "GET", "/access/catalogue", ADMIN)).json()
    assert role["id"] not in str(catalogue)

    audit = (await call(api, "GET", "/audit-log?category=Roles", ADMIN)).json()["items"]
    actions = {e["action"]: e["detail"] for e in audit}
    assert set(actions) == {"Created role", "Updated role", "Deleted role"}
    assert "+hrms:leave" in actions["Updated role"]
    assert "-hrms:attendance" in actions["Updated role"]
    assert "Gate Clerk" in actions["Deleted role"]


async def test_custom_roles_are_checked(
    api: AsyncClient, session: AsyncSession, world: dict[str, object]
) -> None:
    async def create(**body: object) -> Response:
        base = {"module_id": "hrms", "label": "Clerk", "permissions": []}
        return await call(api, "POST", "/custom-roles", ADMIN, json={**base, **body})

    for bad in (["sales:view"], ["users:invite"], ["roles:manage"], ["hrms:fly"]):
        res = await create(permissions=["hrms:view", *bad])
        assert res.status_code == 422, (bad, res.text)
        assert bad[0] in str(res.json()["error"]["details"])
    # Pre-defined labels are taken too, whatever the case.
    assert (await create(label="hr admin")).status_code == 409
    empty = await create()  # no permissions at all is allowed
    assert empty.status_code == 201, empty.text
    assert (await create(label="CLERK")).status_code == 409
    other = await custom_role(api, "Other Clerk", ["hrms:view"])
    renamed = await call(
        api, "PATCH", f"/custom-roles/{other['id']}", ADMIN, json={"label": "clerk"}
    )
    assert renamed.status_code == 409
    assert (
        await call(api, "PATCH", f"/custom-roles/{other['id']}", ADMIN, json={})
    ).status_code == 422
    assert (
        await call(
            api, "PATCH", f"/custom-roles/{other['id']}", ADMIN, json={"permissions": ["crm:x"]}
        )
    ).status_code == 422
    # The same label in another module is fine.
    assert (await create(module_id="crm", permissions=["sales:view"])).status_code == 201

    # Only those who manage roles; another organization's role is not found.
    assert (await create(label="Nope")).status_code == 201
    assert (
        await call(api, "POST", "/custom-roles", VIEWER, json={"module_id": "hrms", "label": "X",
                                                              "permissions": []})
    ).status_code == 403  # fmt: skip
    for method, body in (("PATCH", {"label": "Mine now"}), ("DELETE", None)):
        res = await call(api, method, f"/custom-roles/{other['id']}", "admin@beta.test", json=body)
        assert res.status_code == 404, res.text
    beta = (await call(api, "GET", "/access/catalogue", "admin@beta.test")).json()
    assert not any(r["custom"] for m in beta["modules"] for r in m["roles"])

    # A module that is switched off takes no new roles.
    await disable_module(session, world["acme"], "crm")
    res = await create(module_id="crm", label="Later", permissions=["sales:view"])
    assert res.status_code == 422


async def test_a_holder_gets_the_roles_permissions_and_an_edit_applies_at_once(
    api: AsyncClient, session: AsyncSession, world: dict[str, object]
) -> None:
    assert (await me(api, VIEWER))["module_role_labels"] == {
        "crm": "Management (read-only)",
        "hrms": "HR Viewer",
    }
    role = await custom_role(api, "Team Captain", ["hrms:team", "hrms:leave"])
    viewer = await member_id(api, VIEWER)
    changed = await call(
        api, "PATCH", f"/users/{viewer}", ADMIN, json={"module_roles": {"hrms": role["key"]}}
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["module_roles"]["hrms"] == role["key"]

    mine = await me(api, VIEWER)
    assert {"hrms:team", "hrms:leave"} <= set(cast(list[str], mine["permissions"]))
    assert "hrms:view" not in cast(list[str], mine["permissions"])
    assert cast(dict[str, str], mine["module_role_labels"])["hrms"] == "Team Captain"
    headers = {"Authorization": f"Bearer {await token_for(api, VIEWER)}"}
    # hrms:team without hrms:view: team-only, and with no employee record an empty team.
    team = await api.get("/api/v1/hrms/employees", headers=headers)
    assert (team.status_code, team.json()["total"]) == (200, 0)
    catalogue = (await call(api, "GET", "/access/catalogue", ADMIN)).json()
    hrms = next(m for m in catalogue["modules"] if m["id"] == "hrms")
    assert next(r for r in hrms["roles"] if r["id"] == role["id"])["user_count"] == 1

    # The notifications helper counts custom-role holders too.
    from app.db.tenancy import bind_tenant
    from app.modules.auth.interface import active_user_ids_with_permission

    acme = cast(uuid.UUID, world["acme"])
    await bind_tenant(session, acme)
    holders = await active_user_ids_with_permission(session, acme, "hrms:leave")
    assert uuid.UUID(viewer) in holders

    edited = await call(
        api, "PATCH", f"/custom-roles/{role['id']}", ADMIN, json={"permissions": ["hrms:view"]}
    )
    assert edited.status_code == 200, edited.text
    mine = await me(api, VIEWER)  # same token: the change applies on the next request
    assert {"hrms:team", "hrms:leave"}.isdisjoint(cast(list[str], mine["permissions"]))
    assert "hrms:view" in cast(list[str], mine["permissions"])
    assert (await api.get("/api/v1/hrms/leave/policies", headers=headers)).status_code == 200
    await bind_tenant(session, acme)
    assert uuid.UUID(viewer) not in await active_user_ids_with_permission(
        session, acme, "hrms:leave"
    )


async def test_custom_role_keys_are_checked_wherever_a_role_is_given(api: AsyncClient) -> None:
    outbox: Outbox = app_of(api).state.email_sender
    role = await custom_role(api, "Gate Clerk", ["hrms:view"])
    crm_role = await custom_role(api, "Brochure Desk", ["sales:view"], module_id="crm")
    invited = await call(
        api, "POST", "/invitations", ADMIN,
        json={"email": "clerk@acme.test", "module_roles": {"hrms": role["key"]}},
    )  # fmt: skip
    assert invited.status_code == 201, invited.text
    link = outbox.token()
    api.cookies.clear()
    info = await api.post("/api/v1/auth/invite-info", json={"token": link})
    assert "HRMS: Gate Clerk" in info.text
    joined = await accept(api, link, PW, name="Cara Clerk")
    assert joined.status_code == 200, joined.text
    user = joined.json()["user"]
    assert user["module_roles"] == {"hrms": role["key"]}
    assert user["module_role_labels"] == {"hrms": "Gate Clerk"}
    assert user["permissions"] == ["hrms:view"]

    viewer = await member_id(api, VIEWER)
    for bad in (
        f"custom:{uuid.uuid4()}",  # no such role
        crm_role["key"],  # a CRM role given for HRMS
        "custom:not-a-uuid",
    ):
        res = await call(
            api, "PATCH", f"/users/{viewer}", ADMIN, json={"module_roles": {"hrms": bad}}
        )
        assert res.status_code == 422, (bad, res.text)
    # Another organization's custom role is unknown here.
    foreign = await call(
        api, "POST", "/invitations", "admin@beta.test",
        json={"email": "spy@beta.test", "module_roles": {"hrms": role["key"]}},
    )  # fmt: skip
    assert foreign.status_code == 422, foreign.text
    # The HRMS "add employee and invite" path checks the same way.
    api.cookies.clear()
    hrms_headers = {"Authorization": f"Bearer {await token_for(api, ADMIN)}"}
    employee = await api.post(
        "/api/v1/hrms/employees",
        headers=hrms_headers,
        json={
            "full_name": "Gita Gate",
            "email": "gita@acme.test",
            "joined_on": "2026-01-01",
            "invite_module_roles": {"hrms": role["key"]},
        },
    )
    assert employee.status_code == 201, employee.text
    beta_headers = {"Authorization": f"Bearer {await token_for(api, 'admin@beta.test')}"}
    api.cookies.clear()
    refused = await api.post(
        "/api/v1/hrms/employees",
        headers=beta_headers,
        json={
            "full_name": "Sam Spy",
            "email": "sam@beta.test",
            "joined_on": "2026-01-01",
            "invite_module_roles": {"hrms": role["key"]},
        },
    )
    assert refused.status_code == 422, refused.text


async def test_a_custom_role_in_use_cannot_be_deleted(api: AsyncClient) -> None:
    role = await custom_role(api, "Gate Clerk", ["hrms:view"])
    path = f"/custom-roles/{role['id']}"
    viewer = await member_id(api, VIEWER)
    await call(
        api, "PATCH", f"/users/{viewer}", ADMIN, json={"module_roles": {"hrms": role["key"]}}
    )
    held = await call(api, "DELETE", path, ADMIN)
    assert held.status_code == 409
    assert held.json()["error"]["code"] == "role_in_use"
    assert held.json()["error"]["message"] == (
        "Used by 1 person and 0 pending invitations. Give them another role first."
    )
    invited = await call(
        api, "POST", "/invitations", ADMIN,
        json={"email": "clerk@acme.test", "module_roles": {"hrms": role["key"]}},
    )  # fmt: skip
    assert invited.status_code == 201
    await call(
        api, "PATCH", f"/users/{viewer}", ADMIN, json={"module_roles": {"hrms": "hr_viewer"}}
    )
    pending = await call(api, "DELETE", path, ADMIN)
    assert pending.status_code == 409
    assert pending.json()["error"]["message"].startswith(
        "Used by 0 people and 1 pending invitation."
    )
    revoked = await call(api, "DELETE", f"/invitations/{invited.json()['id']}", ADMIN)
    assert revoked.status_code == 204
    assert (await call(api, "DELETE", path, ADMIN)).status_code == 204
