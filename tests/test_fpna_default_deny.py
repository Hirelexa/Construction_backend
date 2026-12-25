# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""A missing department assignment is no access, never everything; and the scope API cannot be used to
escalate: nobody changes their own access, a person outside the organization cannot be given any."""

import json
import uuid
from datetime import timedelta
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fpna_support as fp
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, VIEWER, call, key, user_id
from tests.test_fpna_department_scope import grant, scope, setup
from tests.test_fpna_treasury_api import TODAY, cash, nxt

KEY = "fpna_access:all_departments"
WINDOW: dict[str, Any] = {"scope": "project", "direction": "out"}


async def visible(api: AsyncClient, ids: dict[str, Any]) -> dict[str, Any]:
    fin = ids["fin"]
    budgets = [
        len((await fp.get(api, fin, "/budgets", VIEWER, fiscal_start=str(y)))["items"])
        for y in ids["years"]
    ]
    me = await fp.get(api, fin, "/department-scopes/me", VIEWER)
    return {
        "budgets": sum(budgets),
        "limited": me["limited"],
        "departments": len(me["departments"]),
    }


async def test_no_assignment_no_access_then_one_department_then_none_again(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    cid = await cash(session, app_role, ids, "a", "out", "1000.00", nxt(1), hint="contractor")
    await fp.sql(
        session, app_role, "update fpna_cash set dimensions = cast(:d as jsonb) where id = :i",
        d=json.dumps({"department_id": ids["marketing"], "cost_center_id": ids["centre"], "category_id": ids["cat_a"]}),
        i=cid,
    )  # fmt: skip
    window = {
        **WINDOW,
        "start": str(TODAY - timedelta(days=30)),
        "end": str(TODAY + timedelta(days=120)),
    }
    # a person with no assignment: nothing in lists, aggregates, exports, or by id
    assert await visible(api, ids) == {"budgets": 0, "limited": True, "departments": 0}
    assert (await fp.get(api, fin, "/cash", VIEWER, **window))["items"] == []
    assert (await call(api, "GET", fp.path(fin, f"/cash/{cid}"), VIEWER)).status_code == 404
    assert (
        await call(api, "GET", fp.path(fin, f"/budgets/{ids['p_marketing']['id']}"), VIEWER)
    ).status_code in (403, 404)
    board = await fp.get(
        api, fin, "/overview", VIEWER, start=str(fp.FY), end=str(fp.FY + timedelta(days=330)),
        scope="project", as_of=str(TODAY),
    )  # fmt: skip
    assert (board["collected"], board["financing_received"], board["forecast_id"]) == (
        None,
        None,
        None,
    )
    for tail in ("/forecasts", "/bank-rows", "/transfers", "/audit"):
        assert (
            await call(api, "GET", fp.path(fin, tail), VIEWER, params=window)
        ).status_code == 403
    # one department: that department only
    made = await scope(api, ids, ids["viewer_id"], "marketing")
    assert made.status_code == 201, made.text
    assert (await visible(api, ids))["departments"] == 1
    assert len((await fp.get(api, fin, "/cash", VIEWER, **window))["items"]) == 1
    # the last assignment is removed: back to nothing, not to everything
    gone = await call(
        api, "DELETE", fp.path(fin, f"/department-scopes/{made.json()['id']}"), ADMIN, headers=key()
    )
    assert gone.status_code == 200
    assert await visible(api, ids) == {"budgets": 0, "limited": True, "departments": 0}
    assert (await fp.get(api, fin, "/cash", VIEWER, **window))["items"] == []


async def test_a_role_change_is_the_only_way_to_all_departments(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    assert (await visible(api, ids))["budgets"] == 0
    await grant(session, app_role, fin, KEY)
    seen = await visible(api, ids)
    assert (seen["budgets"], seen["limited"]) == (3, False)
    await fp.sql(
        session, app_role,
        "delete from module_role_permissions where permission = :k and role_id in (select m.role_id"
        " from module_memberships m join accounts a on a.id = m.account_id where a.email = :e"
        " and m.module_id = 'crm' and m.organization_id = :o)",
        k=KEY, e=VIEWER, o=fin.org,
    )  # fmt: skip
    assert (await visible(api, ids))["budgets"] == 0


async def test_the_scope_api_cannot_escalate(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    admin_id = await user_id(session, app_role, ADMIN)
    path = fp.path(ids["fin"], "/department-scopes")
    own = await call(
        api, "POST", path, ADMIN, headers=key(),
        json={"user_id": admin_id, "department_id": ids["marketing"]},
    )  # fmt: skip
    assert own.status_code == 403  # nobody changes their own access
    stranger = await call(
        api, "POST", path, ADMIN, headers=key(),
        json={"user_id": str(uuid.uuid4()), "department_id": ids["marketing"]},
    )  # fmt: skip
    assert stranger.status_code == 422  # not a person of this organization
    # the all-departments grant is a role grant: there is no field that gives it
    rogue = await call(
        api, "POST", path, ADMIN, headers=key(),
        json={"user_id": ids["viewer_id"], "department_id": ids["marketing"], "all_departments": True},
    )  # fmt: skip
    assert rogue.status_code == 422
    # a person who is limited cannot reach the scope operations at all
    assert (await call(api, "GET", path, VIEWER)).status_code == 403
    assert (
        await call(
            api,
            "POST",
            path,
            VIEWER,
            headers=key(),
            json={"user_id": ids["viewer_id"], "department_id": ids["sales"]},
        )
    ).status_code == 403


async def test_a_record_of_several_departments_is_shown_whole_only_to_a_person_who_has_all_of_them(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    """D-09 (approved): a plan that spans departments is read by a limited person as the lines of their
    departments only, never another department's line; with every department on it, it is whole."""
    ids = await setup(api, session, app_role)
    fin, mixed = ids["fin"], ids["p_mixed"]["id"]
    year = str(ids["years"][2])
    await scope(api, ids, ids["viewer_id"], "marketing")
    page = await fp.get(api, fin, "/budgets", VIEWER, fiscal_start=year)
    assert [b["id"] for b in page["items"]] == [mixed]
    lines = page["items"][0]["data"]["lines"]
    assert [ln["dimensions"]["department_id"] for ln in lines] == [ids["marketing"]]
    assert (page["items"][0]["total"], page["items"][0]["actions"]) == ("6000000.00", [])
    await scope(api, ids, ids["viewer_id"], "sales")
    page = await fp.get(api, fin, "/budgets", VIEWER, fiscal_start=year)
    assert [b["id"] for b in page["items"]] == [mixed]
    assert len(page["items"][0]["data"]["lines"]) == 2


async def test_access_can_be_reviewed_and_every_change_is_listed(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin, who = ids["fin"], ids["viewer_id"]
    path = fp.path(fin, "/department-scopes")
    review = await call(api, "GET", path + "/effective", ADMIN, params={"user_id": who})
    assert review.status_code == 200, review.text
    assert (review.json()["mode"], review.json()["departments"]) == ("none", [])
    made = await scope(api, ids, who, "marketing")
    again = (await call(api, "GET", path + "/effective", ADMIN, params={"user_id": who})).json()
    assert again["mode"] == "departments"
    assert [d["id"] for d in again["departments"]] == [ids["marketing"]]
    assert again["assignments"][0]["scope_id"] == made.json()["id"]
    await call(api, "DELETE", path + f"/{made.json()['id']}", ADMIN, headers=key())
    changes = (await call(api, "GET", path + "/changes", ADMIN, params={"user_id": who})).json()[
        "items"
    ]
    assert [c["action"] for c in changes] == ["revoked", "granted"]
    assert {c["user_id"] for c in changes} == {who}
    assert {c["department_id"] for c in changes} == {ids["marketing"]}
    admin = (
        await call(
            api,
            "GET",
            path + "/effective",
            ADMIN,
            params={"user_id": await user_id(session, app_role, ADMIN)},
        )
    ).json()
    assert (admin["mode"], admin["all_departments_grant"]) == ("all", True)
    # a limited person cannot review anyone's access
    assert (
        await call(api, "GET", path + "/effective", VIEWER, params={"user_id": who})
    ).status_code == 403
    assert (
        await call(api, "GET", path + "/effective", ADMIN, params={"user_id": str(uuid.uuid4())})
    ).status_code == 404


async def test_the_dashboard_and_the_budget_register_reconcile_for_a_limited_person(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    """The overview counts exactly what the register lists: their budgets and their slice of a mixed one,
    so the two never disagree for the same authorised scope."""
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    await scope(api, ids, ids["viewer_id"], "marketing")
    window: dict[str, Any] = {
        "start": str(ids["years"][0]),
        "end": str(ids["years"][2] + timedelta(days=364)),
        "scope": "project",
        "as_of": str(TODAY),
    }
    listed = 0
    for y in ids["years"]:
        page = await fp.get(api, fin, "/budgets", VIEWER, fiscal_start=str(y))
        listed += len(page["items"])
    assert listed == 2  # the marketing budget and the marketing slice of the mixed one
    board = await fp.get(api, fin, "/overview", VIEWER, **window)
    assert board["approved"] == "12000000.00"  # those two marketing lines, nothing of the others
    everyone = await fp.get(api, fin, "/overview", ADMIN, **window)
    # 6m (marketing) + 6m (construction) + the mixed budget's two lines of 6m
    assert everyone["approved"] == "24000000.00"


async def test_a_person_lookup_is_offered_to_access_workflows_with_names_only(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    from tests.sp_support import SALES

    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    path = fp.path(fin, "/lookups")
    assert (await call(api, "GET", path, SALES, params={"kind": "user"})).status_code == 403
    await fp.sql(
        session, app_role,
        "insert into module_role_permissions (role_id, permission)"
        " select m.role_id, k from module_memberships m join accounts a on a.id = m.account_id,"
        " unnest(array['fpna_access:view', 'fpna_setup:manage']) k"
        " where a.email = :e and m.module_id = 'crm' and m.organization_id = :o on conflict do nothing",
        e=SALES, o=fin.org,
    )  # fmt: skip
    got = await call(api, "GET", path, SALES, params={"kind": "user"})
    assert got.status_code == 200, got.text
    items = got.json()["items"]
    assert items
    assert {k for i in items for k in i} == {
        "id",
        "label",
        "kind",
        "project_id",
        "active",
    }  # names only
    # the employee directory itself stays closed to this person
    assert (await call(api, "GET", "/hrms/employees", SALES)).status_code in (403, 404)
