# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Department scope: a person limited to some departments sees, prepares and exports only those, on lists,
details, the dashboard, approvals, lookups and direct calls; everything that mixes departments is closed;
a person with no limit, or with the all-departments grant, is unaffected."""

import json
import uuid
from datetime import date, timedelta
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fpna_support as fp
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, VIEWER, call, key, user_id
from tests.test_fpna_treasury_api import TODAY, cash, nxt

MIN = ("fpna_access:view", "fpna_dashboard:view", "fpna_budget:view", "fpna_budget:edit", "fpna_budget:submit",
       "fpna_transfer:view", "fpna_transfer:create", "fpna_transfer:submit", "fpna_cash:view",
       "fpna_forecast:view", "fpna_insight:view", "fpna_approval:view", "fpna_report:export",
       "fpna_revenue:view", "fpna_bank:view")  # fmt: skip


async def grant(session: AsyncSession, app_role: AppRole, fin: Any, *keys: str) -> None:
    for k in keys:
        await fp.sql(
            session, app_role,
            "insert into module_role_permissions (role_id, permission)"
            " select m.role_id, :k from module_memberships m join accounts a on a.id = m.account_id"
            " where a.email = :e and m.module_id = 'crm' and m.organization_id = :o on conflict do nothing",
            k=k, e=VIEWER, o=fin.org,
        )  # fmt: skip


def line(ids: dict[str, Any], dept: str) -> dict[str, Any]:
    return {
        "key": str(uuid.uuid4()),
        "dimensions": fp.dims(ids, dept),
        "annual": "6000000.00",
        "method": "equal",
        "months": [],
    }


async def scope(
    api: AsyncClient, ids: dict[str, Any], who_id: str, dept: str, project: str | None = None
) -> Any:
    # a department on this project (one on every project needs a second person's approval)
    body = {
        "user_id": who_id,
        "department_id": ids[dept],
        "project_id": project or ids["fin"].project,
    }
    body = {"user_id": who_id, "department_id": ids[dept]}
    if project:
        body["project_id"] = project
    return await call(
        api, "POST", fp.path(ids["fin"], "/department-scopes"), ADMIN, json=body, headers=key()
    )


async def setup(api: AsyncClient, session: AsyncSession, app_role: AppRole) -> dict[str, Any]:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    years = [fp.FY, date(fp.FY.year + 1, fp.FY.month, 1), date(fp.FY.year + 2, fp.FY.month, 1)]
    ids["p_marketing"] = await fp.active_plan(
        api,
        ids,
        fp.plan_input(ids, name="Marketing", fiscal=years[0], lines=[line(ids, "marketing")]),
    )
    ids["p_construction"] = await fp.active_plan(
        api,
        ids,
        fp.plan_input(ids, name="Construction", fiscal=years[1], lines=[line(ids, "construction")]),
    )
    ids["p_mixed"] = await fp.active_plan(
        api,
        ids,
        fp.plan_input(
            ids, name="Mixed", fiscal=years[2], lines=[line(ids, "marketing"), line(ids, "sales")]
        ),
    )
    ids["years"] = years
    await grant(session, app_role, fin, *MIN)
    await fp.sql(
        session, app_role,
        "delete from module_role_permissions where permission = 'fpna_access:all_departments'"
        " and role_id in (select m.role_id from module_memberships m join accounts a on a.id = m.account_id"
        " where a.email = :e and m.module_id = 'crm' and m.organization_id = :o)",
        e=VIEWER, o=fin.org,
    )  # fmt: skip
    ids["viewer_id"] = await user_id(session, app_role, VIEWER)
    return ids


async def test_a_limited_person_sees_and_prepares_only_their_departments(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    # before any assignment the person sees nothing (no assignment is no access, not everything)
    seen = [
        (await fp.get(api, fin, "/budgets", VIEWER, fiscal_start=str(y)))["items"]
        for y in ids["years"]
    ]
    assert [len(s) for s in seen] == [0, 0, 0]
    made = await scope(api, ids, ids["viewer_id"], "marketing")
    assert made.status_code == 201, made.text
    assert (await scope(api, ids, ids["viewer_id"], "marketing")).status_code == 409  # not twice
    names = []
    for y in ids["years"]:
        names += [
            b["data"]["name"]
            for b in (await fp.get(api, fin, "/budgets", VIEWER, fiscal_start=str(y)))["items"]
        ]
    assert names == ["Marketing"]  # the construction budget and the mixed one are not theirs
    for hidden in ("p_construction", "p_mixed"):
        assert (
            await call(api, "GET", fp.path(fin, f"/budgets/{ids[hidden]['id']}"), VIEWER)
        ).status_code == 404
        assert (
            await call(api, "GET", fp.path(fin, f"/budgets/{ids[hidden]['id']}/versions"), VIEWER)
        ).status_code == 404
    assert (
        await call(api, "GET", fp.path(fin, f"/budgets/{ids['p_marketing']['id']}"), VIEWER)
    ).status_code == 200
    # preparing: their own department yes, another no
    ok_in = fp.plan_input(
        ids,
        name="Mine",
        fiscal=date(fp.FY.year + 3, fp.FY.month, 1),
        lines=[line(ids, "marketing")],
    )
    assert (
        await call(api, "POST", fp.path(fin, "/budgets/preview"), VIEWER, json=ok_in, headers=key())
    ).status_code == 200
    bad = fp.plan_input(
        ids,
        name="Theirs",
        fiscal=date(fp.FY.year + 3, fp.FY.month, 1),
        lines=[line(ids, "construction")],
    )
    assert (
        await call(api, "POST", fp.path(fin, "/budgets/preview"), VIEWER, json=bad, headers=key())
    ).status_code == 403
    # the use of the budget and the dashboard cover their department only
    use = await fp.get(
        api,
        fin,
        "/utilization",
        VIEWER,
        start=str(fp.FY),
        end=str(fp.FY + timedelta(days=330)),
        scope="project",
    )
    assert {u["dimensions"]["department_id"] for u in use["items"]} <= {ids["marketing"]}
    everyone = await fp.get(
        api,
        fin,
        "/utilization",
        ADMIN,
        start=str(fp.FY),
        end=str(fp.FY + timedelta(days=330)),
        scope="project",
    )
    assert {u["dimensions"]["department_id"] for u in everyone["items"]} >= {ids["marketing"]}
    board = await fp.get(
        api,
        fin,
        "/overview",
        VIEWER,
        start=str(fp.FY),
        end=str(fp.FY + timedelta(days=330)),
        scope="project",
        as_of=str(TODAY),
    )
    assert board["collected"] is None
    assert board["financing_received"] is None
    assert board["forecast_id"] is None  # company money and the company forecast are not theirs
    assert (
        await call(
            api,
            "GET",
            fp.path(fin, "/overview"),
            VIEWER,
            params={
                "start": str(TODAY),
                "end": str(TODAY),
                "scope": "organization",
                "as_of": str(TODAY),
            },
        )
    ).status_code in (403,)
    # what the person is told about themselves
    me = await fp.get(api, fin, "/department-scopes/me", VIEWER)
    assert me["limited"] is True
    assert [d["id"] for d in me["departments"]] == [ids["marketing"]]
    # lookups: their department only; treasury lists closed
    deps = await fp.get(api, fin, "/lookups", VIEWER, kind="department")
    assert {d["id"] for d in deps["items"]} == {ids["marketing"]}
    assert (
        await call(api, "GET", fp.path(fin, "/lookups"), VIEWER, params={"kind": "bank_account"})
    ).status_code == 403
    # everything that mixes departments is closed as a whole
    for tail, params in (
        ("/forecasts", {"scope": "project"}),
        ("/facilities", {}),
        ("/closures", {"scope": "project"}),
        ("/audit", {}),
        ("/transfers", {}),
    ):
        assert (
            await call(api, "GET", fp.path(fin, tail), VIEWER, params=params)
        ).status_code == 403, tail


async def test_cash_exports_and_approvals_follow_the_same_limit(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    await scope(api, ids, ids["viewer_id"], "marketing")
    # two cash lines, one coded to each department
    for name, dept in (("a", "marketing"), ("b", "construction")):
        cid = await cash(session, app_role, ids, name, "out", "1000.00", nxt(1), hint="contractor")
        await fp.sql(
            session, app_role,
            "update fpna_cash set dimensions = cast(:d as jsonb) where id = :i",
            d=json.dumps({"department_id": ids[dept], "cost_center_id": ids["centre"], "category_id": ids["cat_a"]}), i=cid,
        )  # fmt: skip
    window: dict[str, Any] = {
        "start": str(TODAY - timedelta(days=30)),
        "end": str(TODAY + timedelta(days=120)),
        "scope": "project",
        "direction": "out",
    }
    mine = await fp.get(api, fin, "/cash", VIEWER, **window)
    everything = await fp.get(api, fin, "/cash", ADMIN, **window)
    assert len(mine["items"]) < len(everything["items"])
    assert {i["dimensions"]["department_id"] for i in mine["items"]} == {ids["marketing"]}
    outside = next(
        i
        for i in everything["items"]
        if i["dimensions"] and i["dimensions"]["department_id"] == ids["construction"]
    )
    assert (
        await call(api, "GET", fp.path(fin, f"/cash/{outside['id']}"), VIEWER)
    ).status_code == 404
    # exports: the budget and cash reports, filtered; any other report is closed
    export = {
        "report": "budget",
        "start": str(fp.FY),
        "end": str(fp.FY + timedelta(days=330)),
        "scope": "project",
        "format": "csv",
    }
    made = await call(api, "POST", fp.path(fin, "/exports"), VIEWER, json=export, headers=key())
    assert made.status_code in (200, 201, 202), made.text
    assert (
        await call(
            api,
            "POST",
            fp.path(fin, "/exports"),
            VIEWER,
            json={**export, "report": "revenue"},
            headers=key(),
        )
    ).status_code == 403
    assert (
        await call(
            api,
            "POST",
            fp.path(fin, "/exports"),
            VIEWER,
            json={**export, "scope": "organization"},
            headers=key(),
        )
    ).status_code in (403,)
    # approvals: a budget they cannot see is not in their queue
    pending = await fp.make_plan(
        api, ids,
        fp.plan_input(ids, name="Pending", fiscal=date(fp.FY.year + 4, fp.FY.month, 1), lines=[line(ids, "construction")]),
    )  # fmt: skip
    sent = await fp.post(
        api, fin, f"/budgets/{pending['id']}/actions", ADMIN,
        {"expected_version": pending["version"], "action": "submit", "reason": "send it"},
    )  # fmt: skip
    assert sent["status"] == "submitted"
    queue = await fp.get(api, fin, "/approvals", VIEWER)
    assert all(a["subject"]["entity_id"] != pending["id"] for a in queue["items"])
    admin_queue = await fp.get(api, fin, "/approvals", ADMIN)
    assert any(a["subject"]["entity_id"] == pending["id"] for a in admin_queue["items"])


async def test_how_limits_combine_and_the_all_departments_grant(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    # two departments are the union; a row for another project limits nothing here but leaves nothing visible
    await scope(api, ids, ids["viewer_id"], "marketing")
    await scope(api, ids, ids["viewer_id"], "sales")
    me = await fp.get(api, fin, "/department-scopes/me", VIEWER)
    assert {d["id"] for d in me["departments"]} == {ids["marketing"], ids["sales"]}
    # the all-departments grant overrides the limit (the Finance Head)
    await grant(session, app_role, fin, "fpna_access:all_departments")
    me = await fp.get(api, fin, "/department-scopes/me", VIEWER)
    assert me["limited"] is False
    assert me["all_departments_grant"] is True
    assert (
        await call(api, "GET", fp.path(fin, "/forecasts"), VIEWER, params={"scope": "project"})
    ).status_code == 200
    # a limit set for another project only: on this project the person sees nothing, not everything
    await fp.sql(
        session,
        app_role,
        "delete from module_role_permissions where permission = 'fpna_access:all_departments'"
        " and role_id in (select m.role_id from module_memberships m join accounts a on a.id = m.account_id"
        " where a.email = :e and m.module_id = 'crm' and m.organization_id = :o)",
        e=VIEWER,
        o=fin.org,
    )
    await fp.sql(
        session,
        app_role,
        "delete from fpna_department_scopes where user_id = :u",
        u=ids["viewer_id"],
    )
    other = (
        await call(api, "POST", "/projects", ADMIN, json={"code": "zz", "name": "Other"})
    ).json()["id"]
    assert (await scope(api, ids, ids["viewer_id"], "marketing", other)).status_code == 201
    assert (await fp.get(api, fin, "/department-scopes/me", VIEWER))["departments"] == []
    page = await fp.get(api, fin, "/budgets", VIEWER, fiscal_start=str(fp.FY))
    assert page["items"] == []
    # a person with no row at all has no departmental access
    await fp.sql(
        session,
        app_role,
        "delete from fpna_department_scopes where user_id = :u",
        u=ids["viewer_id"],
    )
    assert (await fp.get(api, fin, "/budgets", VIEWER, fiscal_start=str(fp.FY)))["items"] == []


async def test_setting_a_limit_needs_the_setup_grant_and_real_targets(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await setup(api, session, app_role)
    fin = ids["fin"]
    body = {"user_id": ids["viewer_id"], "department_id": ids["marketing"]}
    assert (
        await call(
            api, "POST", fp.path(fin, "/department-scopes"), VIEWER, json=body, headers=key()
        )
    ).status_code == 403
    for broken in (
        {**body, "department_id": str(uuid.uuid4())},
        {**body, "user_id": str(uuid.uuid4())},
        {**body, "project_id": str(uuid.uuid4())},
    ):
        assert (
            await call(
                api, "POST", fp.path(fin, "/department-scopes"), ADMIN, json=broken, headers=key()
            )
        ).status_code == 422
    made = (await scope(api, ids, ids["viewer_id"], "marketing")).json()
    listed = await fp.get(api, fin, "/department-scopes", ADMIN, user_id=ids["viewer_id"])
    assert [s["id"] for s in listed["items"]] == [made["id"]]
    gone = await call(
        api, "DELETE", fp.path(fin, f"/department-scopes/{made['id']}"), ADMIN, headers=key()
    )
    assert gone.status_code == 200
    assert (await fp.get(api, fin, "/department-scopes", ADMIN, user_id=ids["viewer_id"]))[
        "items"
    ] == []
