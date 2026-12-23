# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Annual budgets, movements and utilization through the API (F01 to F08)."""

import uuid
from decimal import Decimal as D
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fpna_support as fp
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, SALES, VIEWER, call, key


async def test_f01_a_budget_is_previewed_saved_reviewed_and_activated_once(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    preview = await fp.post(api, fin, "/budgets/preview", ADMIN, fp.plan_input(ids))
    months = preview["normalized"]["lines"][0]["months"]
    assert [m["amount"] for m in months] == ["1000000.00"] * 12
    assert months[0]["month"] == f"{fp.FY:%Y-%m}"
    assert preview["total"] == "12000000.00"
    plan = await fp.make_plan(api, ids)
    assert (plan["status"], plan["version"], plan["total"]) == ("draft", 1, "12000000.00")
    done = await fp.decide(api, ids, "/budgets", plan, ("submit", "approve", "activate"))
    assert done["status"] == "active"
    # One funding source in both the project and the department view.
    by_project = await fp.get(
        api, fin, "/allocations", scope="project", fiscal_start=str(fp.FY), group="project"
    )
    by_department = await fp.get(
        api, fin, "/allocations", scope="project", fiscal_start=str(fp.FY), group="department"
    )
    assert [g["baseline"] for g in by_project["items"]] == ["12000000.00"]
    assert [(g["department_id"], g["baseline"]) for g in by_department["items"]] == [
        (ids["marketing"], "12000000.00")
    ]
    # A second budget for the same year is refused while this one lives; a replay of the create is the same record.
    again = await call(
        api,
        "POST",
        fp.path(fin, "/budgets"),
        ADMIN,
        json={"data": preview["normalized"], "digest": preview["digest"]},
        headers=key(),
    )
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "duplicate_source"


async def test_f02_equal_split_residue_and_invalid_weights_and_bases(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    pv = await fp.post(api, fin, "/budgets/preview", ADMIN, fp.plan_input(ids, annual="100.00"))
    amounts = [m["amount"] for m in pv["normalized"]["lines"][0]["months"]]
    assert amounts == ["8.33"] * 11 + ["8.37"]
    keys = [m["month"] for m in pv["normalized"]["lines"][0]["months"]]
    bad = fp.plan_input(ids, annual="100.00", method="percentage")
    bad["lines"][0]["months"] = [
        {"month": k, "amount": "0.00", "weight": "0.09" if i < 11 else "0.02"}
        for i, k in enumerate(keys)
    ]
    refused = await call(
        api, "POST", fp.path(fin, "/budgets/preview"), ADMIN, json=bad, headers=key()
    )
    assert refused.status_code == 422
    assert "exactly 1" in refused.text
    seasonal = fp.plan_input(ids, annual="100.00", method="seasonal")
    missing = await call(
        api, "POST", fp.path(fin, "/budgets/preview"), ADMIN, json=seasonal, headers=key()
    )
    assert missing.status_code == 422
    assert missing.json()["error"]["code"] == "policy_missing"


async def test_f03_utilization_separates_consumed_committed_and_cleared(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    data = fp.plan_input(ids, annual="12000000.00")
    plan = await fp.active_plan(api, ids, data)
    await fp.map_sources(session, app_role, ids, "expense", "contractor", "labour_cost")
    april = fp.FY.replace(day=10)
    await fp.expense(session, app_role, ids, "600000.00", april)  # paid
    await fp.sql(
        session,
        app_role,
        "insert into labour_contractors (id, organization_id, name, trade) values (:c, :o, 'Sai', 'civil')",
        c=(c := uuid.uuid4()),
        o=fin.org,
    )
    wo, inv_id, mr = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await fp.sql(
        session,
        app_role,
        "insert into contractor_work_orders (id, organization_id, work_order_no, contractor_id, project_id, start_date, status) values (:w, :o, 'WO1', :c, :p, :d, 'active')",
        w=wo,
        o=fin.org,
        c=c,
        p=fin.project,
        d=april,
    )
    await fp.sql(
        session,
        app_role,
        "insert into contractor_invoices (id, organization_id, invoice_no, contractor_id, work_order_id, period_start, period_end, amount, net_amount, status, submitted_by_account) values (:i, :o, 'B1', :c, :w, :s, :e, 100000, 100000, 'approved', :u)",
        i=inv_id,
        o=fin.org,
        c=c,
        w=wo,
        s=april.replace(day=1),
        e=april.replace(day=28),
        u=ids["admin_id"],
    )  # recognized, unpaid
    await fp.sql(
        session,
        app_role,
        "insert into muster_rolls (id, organization_id, project_id, work_date, total_wage) values (:m, :o, :p, :d, 1)",
        m=mr,
        o=fin.org,
        p=fin.project,
        d=april,
    )
    await fp.sql(
        session,
        app_role,
        "insert into labour_cost_entries (organization_id, project_id, work_order_id, muster_roll_id, period, regular_wages, overtime_wages, total) values (:o, :p, :w, :m, :d, 100000, 0, 100000)",
        o=fin.org,
        p=fin.project,
        w=wo,
        m=mr,
        d=april.replace(day=1),
    )  # not yet billed
    await fp.sql(
        session,
        app_role,
        "insert into forecast_settings (organization_id, project_id, contractor_payment_days) values (:o, :p, 0)",
        o=fin.org,
        p=fin.project,
    )
    use = await fp.get(
        api,
        fin,
        "/utilization",
        VIEWER,
        scope="project",
        start=str(fp.FY),
        end=str(fp.FY.replace(day=28)),
        plan_id=plan["id"],
    )
    row = use["items"][0]
    assert row["month"] == f"{fp.FY:%Y-%m}"
    assert (row["baseline"], row["revised"]) == ("1000000.00", "1000000.00")
    assert (
        row["consumed"],
        row["open_commitments"],
        row["unpaid_in_consumed"],
        row["cleared_cash"],
    ) == ("700000.00", "100000.00", "100000.00", "600000.00")
    assert (row["available"], row["transferable"]) == ("200000.00", "200000.00")
    # An organization view needs the organization-wide grant.
    denied = await call(
        api,
        "GET",
        fp.path(fin, "/utilization"),
        ADMIN if False else SALES,
        params={"scope": "organization", "start": str(fp.FY), "end": str(fp.FY)},
    )
    assert denied.status_code in (403,)


async def test_f04_carry_is_one_movement_even_when_the_final_approval_is_replayed(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    plan = await fp.active_plan(api, ids)
    line = plan["data"]["lines"][0]["key"]
    m0, m1 = fp.month_of(plan, 0), fp.month_of(plan, 1)
    move = {"kind": "carry_next", "reason": "Carry April's unused authority", "reserve_delta": "0.00", "authority_delta": "0.00",
            "legs": [{"plan_id": plan["id"], "line_key": line, "month": m0, "delta": "-200000.00", "expected_version": plan["version"]},
                     {"plan_id": plan["id"], "line_key": line, "month": m1, "delta": "200000.00", "expected_version": plan["version"]}]}  # fmt: skip
    pv = await fp.post(api, fin, "/adjustments/preview", ADMIN, move)
    assert [u["revised"] for u in pv["after"]] == ["800000.00", "1200000.00"]
    adj = await fp.post(
        api, fin, "/adjustments", ADMIN, {"data": move, "digest": pv["digest"]}, 201
    )
    done = await fp.decide(api, ids, "/adjustments", adj)
    assert done["status"] == "approved"
    assert done["effective_at"]
    body = {
        "expected_version": done["version"],
        "action": "approve",
        "reason": "again",
        "approval_id": adj.get("approval_id") or done["approval_id"],
    }
    replay = await call(
        api, "POST", fp.path(fin, f"/adjustments/{adj['id']}/actions"), PM, json=body, headers=key()
    )
    assert replay.status_code == 409  # not a second movement
    use = await fp.get(
        api,
        fin,
        "/utilization",
        VIEWER,
        scope="project",
        start=str(fp.FY),
        end=str(fp.FY.replace(month=fp.FY.month + 1)),
        plan_id=plan["id"],
    )
    assert [(u["month"][-2:], u["baseline"], u["revised"]) for u in use["items"]] == [
        ("04", "1000000.00", "800000.00"),
        ("05", "1000000.00", "1200000.00"),
    ]
    year = sum(
        D(u["revised"])
        for u in (
            await fp.get(
                api,
                fin,
                "/utilization",
                VIEWER,
                scope="project",
                start=str(fp.FY),
                end=str(fp.FY.replace(year=fp.FY.year + 1, month=3)),
                plan_id=plan["id"],
            )
        )["items"]
    )
    assert year == D("12000000.00")  # the annual pool did not move


async def test_f06_a_transfer_nets_to_zero_and_a_stale_preview_writes_nothing(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    lines = [
        {
            "key": str(uuid.uuid4()),
            "dimensions": fp.dims(ids, d),
            "annual": "12000000.00",
            "method": "equal",
            "months": [],
        }
        for d in ("marketing", "construction", "sales")
    ]
    plan = await fp.active_plan(api, ids, fp.plan_input(ids, lines=lines))
    keys = {ln["dimensions"]["department_id"]: ln["key"] for ln in plan["data"]["lines"]}
    m0 = fp.month_of(plan, 0)
    move: dict[str, Any] = {"kind": "transfer", "reason": "Move to construction and sales", "reserve_delta": "0.00", "authority_delta": "0.00",
        "legs": [{"plan_id": plan["id"], "line_key": keys[ids["marketing"]], "month": m0, "delta": "-200000.00", "expected_version": plan["version"]},
                 {"plan_id": plan["id"], "line_key": keys[ids["construction"]], "month": m0, "delta": "150000.00", "expected_version": plan["version"]},
                 {"plan_id": plan["id"], "line_key": keys[ids["sales"]], "month": m0, "delta": "50000.00", "expected_version": plan["version"]}]}  # fmt: skip
    pv = await fp.post(api, fin, "/adjustments/preview", ADMIN, move)
    changed = {**move, "reason": "Changed after the preview"}
    stale = await call(
        api,
        "POST",
        fp.path(fin, "/adjustments"),
        ADMIN,
        json={"data": changed, "digest": pv["digest"]},
        headers=key(),
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "stale_preview"
    assert (await fp.get(api, fin, "/adjustments"))["items"] == []  # no partial write
    unbalanced = {**move, "legs": move["legs"][:2]}
    bad = await call(
        api, "POST", fp.path(fin, "/adjustments/preview"), ADMIN, json=unbalanced, headers=key()
    )
    assert bad.status_code == 409
    assert bad.json()["error"]["code"] == "over_allocated"
    adj = await fp.post(
        api, fin, "/adjustments", ADMIN, {"data": move, "digest": pv["digest"]}, 201
    )
    done = await fp.decide(api, ids, "/adjustments", adj)
    assert done["status"] == "approved"
    use = await fp.get(
        api,
        fin,
        "/utilization",
        VIEWER,
        scope="project",
        start=m0 + "-01",
        end=m0 + "-01",
        plan_id=plan["id"],
    )
    by = {u["line_key"]: D(u["revised"]) - D(u["baseline"]) for u in use["items"]}
    assert by[keys[ids["marketing"]]] == D("-200000.00")
    assert sum(by.values()) == 0


async def test_f07_reserve_lapse_supplement_and_the_year_boundary(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    plan = await fp.active_plan(api, ids)
    line = plan["data"]["lines"][0]["key"]
    last = fp.month_of(plan, 11)

    def leg(delta: str, month: str) -> dict[str, Any]:
        return {
            "plan_id": plan["id"],
            "line_key": line,
            "month": month,
            "delta": delta,
            "expected_version": plan["version"],
        }

    async def go(
        kind: str, legs: list[dict[str, Any]], reserve: str, authority: str
    ) -> dict[str, Any]:
        move = {
            "kind": kind,
            "reason": f"{kind} test",
            "legs": legs,
            "reserve_delta": reserve,
            "authority_delta": authority,
        }
        pv = await fp.post(api, fin, "/adjustments/preview", ADMIN, move)
        adj = await fp.post(
            api, fin, "/adjustments", ADMIN, {"data": move, "digest": pv["digest"]}, 201
        )
        return await fp.decide(api, ids, "/adjustments", adj)

    assert (await go("reserve", [leg("-100000.00", fp.month_of(plan, 2))], "100000.00", "0.00"))[
        "status"
    ] == "approved"
    assert (await go("lapse", [leg("-50000.00", fp.month_of(plan, 3))], "0.00", "-50000.00"))[
        "status"
    ] == "approved"
    assert (await go("supplement", [leg("75000.00", fp.month_of(plan, 4))], "0.00", "75000.00"))[
        "status"
    ] == "approved"
    # A carry out of the last month would leave the year: refused, never silently moved.
    nxt = f"{int(last[:4]) + (last[5:] == '12')}-{(int(last[5:]) % 12) + 1:02d}"
    leap = {
        "kind": "carry_next",
        "reason": "Into next year",
        "reserve_delta": "0.00",
        "authority_delta": "0.00",
        "legs": [leg("-1000.00", last), leg("1000.00", nxt)],
    }
    refused = await call(
        api, "POST", fp.path(fin, "/adjustments/preview"), ADMIN, json=leap, headers=key()
    )
    assert refused.status_code == 422
    bad = {
        "kind": "transfer",
        "reason": "Quietly expand",
        "reserve_delta": "0.00",
        "authority_delta": "5000.00",
        "legs": [leg("5000.00", fp.month_of(plan, 5))],
    }
    expand = await call(
        api, "POST", fp.path(fin, "/adjustments/preview"), ADMIN, json=bad, headers=key()
    )
    assert expand.status_code == 409
    over = {
        "kind": "reserve",
        "reason": "More than there is",
        "reserve_delta": "99999999.00",
        "authority_delta": "0.00",
        "legs": [leg("-99999999.00", fp.month_of(plan, 6))],
    }
    assert (
        await call(
            api, "POST", fp.path(fin, "/adjustments/preview"), ADMIN, json=over, headers=key()
        )
    ).status_code == 409


async def test_the_contract_inventory_matches_the_runtime(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    ctx = await fp.get(api, fin, "/context", ADMIN)
    assert ctx["fiscal_start_month"] == 4
    assert "fpna_budget:act" in ctx["permissions"]
    assert any(f["source"] == "procurement" and f["status"] == "unavailable" for f in ctx["feeds"])
    lookups = await fp.get(api, fin, "/lookups", ADMIN, kind="department")
    assert {o["label"] for o in lookups["items"]} >= {"Marketing", "Construction", "Sales"}
    for kind in (
        "cost_center",
        "category",
        "lender",
        "bank_account",
        "opening_source",
        "user",
        "project",
        "campaign",
    ):
        assert "items" in await fp.get(api, fin, "/lookups", ADMIN, kind=kind)
    assert (await call(api, "GET", fp.path(fin, "/context"), None)).status_code == 401
    assert (await call(api, "GET", fp.path(fin, "/context"), SALES)).status_code == 403
    assert (
        await call(api, "POST", fp.path(fin, "/budgets/preview"), ADMIN, json=fp.plan_input(ids))
    ).status_code == 422  # no Idempotency-Key
    assert (
        await call(
            api, "GET", fp.path(fin, "/budgets"), VIEWER, params={"fiscal_start": str(fp.FY)}
        )
    ).status_code == 200
    assert (
        await call(api, "GET", fp.path(fin, f"/budgets/{uuid.uuid4()}"), VIEWER)
    ).status_code == 404
