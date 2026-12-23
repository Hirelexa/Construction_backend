# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""D-04 and D-10: a department on every project needs a second person; the people register shows only
what access management needs."""

import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fpna_support as fp
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, VIEWER, call, key, user_id
from tests.test_fpna_department_scope import setup


async def request(api: AsyncClient, fin: Any, who: str, body: dict[str, Any]) -> Any:
    return await call(api, "POST", fp.path(fin, "/access-requests"), who, json=body, headers=key())


async def decide(
    api: AsyncClient, fin: Any, who: str, r: dict[str, Any], action: str, version: int | None = None
) -> Any:
    return await call(
        api, "POST", fp.path(fin, f"/access-requests/{r['id']}/actions"), who, headers=key(),
        json={"expected_version": version or r["version"], "action": action, "reason": f"{action} it"},
    )  # fmt: skip


async def test_an_organization_wide_department_needs_a_second_person(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    who = ids["viewer_id"]
    # the direct route refuses an every-project row and says what to do
    direct = await call(
        api, "POST", fp.path(fin, "/department-scopes"), ADMIN, headers=key(),
        json={"user_id": who, "department_id": ids["marketing"]},
    )  # fmt: skip
    assert direct.status_code == 409
    assert direct.json()["error"]["code"] == "approval_required"
    body = {"user_id": who, "department_id": ids["marketing"], "reason": "Covers every project"}
    assert (
        await request(api, fin, ADMIN, {**body, "user_id": await user_id(session, app_role, ADMIN)})
    ).status_code == 403  # never for yourself
    assert (
        await request(api, fin, ADMIN, {**body, "user_id": str(uuid.uuid4())})
    ).status_code == 422
    assert (
        await request(api, fin, ADMIN, {**body, "project_id": fin.project})
    ).status_code == 422  # a project row is direct
    made = await request(api, fin, ADMIN, body)
    assert made.status_code == 201, made.text
    r = made.json()
    assert (r["status"], r["scope"], r["actions"]) == (
        "pending",
        "organization",
        ["cancel"],
    )  # the requester cannot decide
    assert (
        await request(api, fin, ADMIN, body)
    ).status_code == 409  # one pending request per person and department
    # nothing changed yet: the person still sees nothing
    me = await fp.get(api, fin, "/department-scopes/me", VIEWER)
    assert me["departments"] == []
    # the requester and the person it is for cannot decide; a third person can
    assert (await decide(api, fin, ADMIN, r, "approve")).status_code == 403
    assert (
        await decide(api, fin, VIEWER, r, "approve")
    ).status_code == 403  # no access-management grant either
    assert (await decide(api, fin, PM, r, "approve", version=99)).status_code == 409
    seen = (
        await call(api, "GET", fp.path(fin, "/access-requests"), PM, params={"status": "pending"})
    ).json()["items"]
    assert [x["actions"] for x in seen] == [["approve", "reject"]]
    done = await decide(api, fin, PM, r, "approve")
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "approved"
    assert (await decide(api, fin, PM, done.json(), "approve")).status_code == 409  # decided once
    me = await fp.get(api, fin, "/department-scopes/me", VIEWER)
    assert [d["id"] for d in me["departments"]] == [ids["marketing"]]
    changes = (
        await call(api, "GET", fp.path(fin, "/department-scopes"), ADMIN, params={"user_id": who})
    ).json()["items"]
    assert [c["project_id"] for c in changes] == [None]
    # reject and withdraw leave no access behind
    sales = await request(api, fin, ADMIN, {**body, "department_id": ids["sales"]})
    assert (await decide(api, fin, PM, sales.json(), "reject")).json()["status"] == "rejected"
    cons = await request(api, fin, ADMIN, {**body, "department_id": ids["construction"]})
    assert (
        await decide(api, fin, PM, cons.json(), "cancel")
    ).status_code == 403  # only the requester withdraws
    assert (await decide(api, fin, ADMIN, cons.json(), "cancel")).json()["status"] == "cancelled"
    me = await fp.get(api, fin, "/department-scopes/me", VIEWER)
    assert [d["id"] for d in me["departments"]] == [ids["marketing"]]


async def test_the_people_register_shows_only_what_access_management_needs(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    assert (
        await call(api, "GET", fp.path(fin, "/access-people"), VIEWER)
    ).status_code == 403  # read-only roles do not browse people
    page = await call(api, "GET", fp.path(fin, "/access-people"), ADMIN, params={"limit": 50})
    assert page.status_code == 200, page.text
    items = page.json()["items"]
    assert items
    allowed = {
        "user_id",
        "employee_id",
        "employee_code",
        "display_name",
        "department",
        "designation",
        "financial_roles",
        "assigned_projects",
        "effective_mode",
        "access_status",
    }
    assert all(
        set(i) == allowed for i in items
    )  # no salary, bank, identity or contact fields exist in the answer
    me = next(i for i in items if i["user_id"] == ids["viewer_id"])
    assert me["effective_mode"] == "none"
    assert me["financial_roles"]
    one = (
        await call(
            api, "GET", fp.path(fin, "/access-people"), ADMIN, params={"user_id": ids["viewer_id"]}
        )
    ).json()["items"]
    assert [i["user_id"] for i in one] == [ids["viewer_id"]]
    none = (
        await call(
            api,
            "GET",
            fp.path(fin, "/access-people"),
            ADMIN,
            params={"search": "zz-no-such-person"},
        )
    ).json()["items"]
    assert none == []
