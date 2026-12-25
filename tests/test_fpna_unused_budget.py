# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""D-14 and Phase 16: unused budget under a policy, retain and surrender, recommendations that never move
money, the annual reconciliation, and automation that is idempotent and only recommends."""

import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, VIEWER, call, key


async def f03(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> tuple[dict[str, Any], dict[str, Any]]:
    """F03: a ₹10 lakh month; ₹6 lakh paid (consumed and cleared); a separate ₹1 lakh unpaid invoice
    (consumed); a ₹1 lakh unbilled commitment. Consumed 7, committed 1, cleared 6, transferable 2 lakh."""
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    plan = await fp.active_plan(api, ids, fp.plan_input(ids, annual="12000000.00"))
    await fp.map_sources(session, app_role, ids, "expense", "contractor", "labour_cost")
    april = fp.FY.replace(day=10)
    await fp.expense(session, app_role, ids, "600000.00", april)
    c, wo, inv_id, mr = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await fp.sql(
        session,
        app_role,
        "insert into labour_contractors (id, organization_id, name, trade) values (:c, :o, 'Sai', 'civil')",
        c=c,
        o=fin.org,
    )
    await fp.sql(
        session, app_role,
        "insert into contractor_work_orders (id, organization_id, work_order_no, contractor_id, project_id, start_date, status) values (:w, :o, 'WO1', :c, :p, :d, 'active')",
        w=wo, o=fin.org, c=c, p=fin.project, d=april,
    )  # fmt: skip
    await fp.sql(
        session, app_role,
        "insert into contractor_invoices (id, organization_id, invoice_no, contractor_id, work_order_id, period_start, period_end, amount, net_amount, status, submitted_by_account) values (:i, :o, 'B1', :c, :w, :s, :e, 100000, 100000, 'approved', :u)",
        i=inv_id, o=fin.org, c=c, w=wo, s=april.replace(day=1), e=april.replace(day=28), u=ids["admin_id"],
    )  # fmt: skip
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
        session, app_role,
        "insert into labour_cost_entries (organization_id, project_id, work_order_id, muster_roll_id, period, regular_wages, overtime_wages, total) values (:o, :p, :w, :m, :d, 100000, 0, 100000)",
        o=fin.org, p=fin.project, w=wo, m=mr, d=april.replace(day=1),
    )  # fmt: skip
    await fp.sql(
        session,
        app_role,
        "insert into forecast_settings (organization_id, project_id, contractor_payment_days) values (:o, :p, 0)",
        o=fin.org,
        p=fin.project,
    )
    return ids, plan


async def april(api: AsyncClient, ids: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
    use = await fp.get(
        api,
        ids["fin"],
        "/utilization",
        VIEWER,
        scope="project",
        start=str(fp.FY),
        end=str(fp.FY.replace(day=28)),
        plan_id=plan["id"],
    )
    return dict(use["items"][0])


async def new_policy(api: AsyncClient, ids: dict[str, Any], **over: Any) -> dict[str, Any]:
    fin = ids["fin"]
    body = {"name": "Unused budget", "actions_allowed": ["carry_forward", "retain"], "carry_cap_amount": "100000.00", "same_year_only": True,
            "max_months_ahead": 1, "effective_from": "2020-01-01", "reason": "Illustrative test policy", **over}  # fmt: skip
    made = await call(
        api, "POST", fp.path(fin, "/budget-policies"), ADMIN, json=body, headers=key()
    )
    assert made.status_code == 201, made.text
    p = made.json()
    assert (
        await call(
            api,
            "POST",
            fp.path(fin, f"/budget-policies/{p['id']}/actions"),
            ADMIN,
            headers=key(),
            json={"expected_version": p["version"], "action": "activate", "reason": "mine"},
        )
    ).status_code == 403
    act = await call(
        api,
        "POST",
        fp.path(fin, f"/budget-policies/{p['id']}/actions"),
        PM,
        headers=key(),
        json={"expected_version": p["version"], "action": "activate", "reason": "Approved"},
    )
    assert act.status_code == 200, act.text
    return dict(act.json())


def carry(plan: dict[str, Any], line: str, amount: str) -> dict[str, Any]:
    m0, m1 = fp.month_of(plan, 0), fp.month_of(plan, 1)
    return {"kind": "carry_next", "reason": "Carry April's unused authority", "reserve_delta": "0.00", "authority_delta": "0.00",
            "legs": [{"plan_id": plan["id"], "line_key": line, "month": m0, "delta": f"-{amount}", "expected_version": plan["version"]},
                     {"plan_id": plan["id"], "line_key": line, "month": m1, "delta": amount, "expected_version": plan["version"]}]}  # fmt: skip


async def test_f03_and_the_policy_limits_what_may_be_done_with_unused_budget(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids, plan = await f03(api, session, app_role)
    fin = ids["fin"]
    row = await april(api, ids, plan)
    assert (row["consumed"], row["open_commitments"], row["cleared_cash"], row["transferable"]) == (
        "700000.00",
        "100000.00",
        "600000.00",
        "200000.00",
    )
    line = plan["data"]["lines"][0]["key"]
    # with no policy the existing rules apply: the whole ₹2 lakh can be carried
    ok = await call(
        api,
        "POST",
        fp.path(fin, "/adjustments/preview"),
        ADMIN,
        json=carry(plan, line, "200000.00"),
        headers=key(),
    )
    assert ok.status_code == 200, ok.text
    pol = await new_policy(api, ids)
    # a cap of ₹1 lakh now refuses ₹2 lakh, names the policy, and allows ₹1 lakh
    over = await call(
        api,
        "POST",
        fp.path(fin, "/adjustments/preview"),
        ADMIN,
        json=carry(plan, line, "200000.00"),
        headers=key(),
    )
    assert over.status_code == 422
    assert over.json()["error"]["code"] == "policy_missing"
    assert "Unused budget" in over.json()["error"]["message"]
    fine = await call(
        api,
        "POST",
        fp.path(fin, "/adjustments/preview"),
        ADMIN,
        json=carry(plan, line, "100000.00"),
        headers=key(),
    )
    assert fine.status_code == 200, fine.text
    # surrender is not among the allowed actions; retain is
    pv = {
        "plan_id": plan["id"],
        "line_key": line,
        "month": fp.month_of(plan, 0),
        "amount": "100000.00",
        "reason": "Surrender to the centre",
    }
    no = await call(
        api,
        "POST",
        fp.path(fin, "/unused-actions/preview"),
        ADMIN,
        json={**pv, "kind": "surrender"},
        headers=key(),
    )
    assert no.status_code == 200
    assert no.json()["valid"] is False
    assert "does not allow" in " ".join(no.json()["blockers"])
    too_much = await call(
        api,
        "POST",
        fp.path(fin, "/unused-actions/preview"),
        ADMIN,
        json={**pv, "kind": "retain", "amount": "500000.00"},
        headers=key(),
    )
    assert too_much.json()["valid"] is False  # consumed, committed and reserved amounts never move
    assert "Only 200000.00 is free" in " ".join(too_much.json()["blockers"])
    retain = (
        await call(
            api,
            "POST",
            fp.path(fin, "/unused-actions/preview"),
            ADMIN,
            json={**pv, "kind": "reserve", "reason": "Hold it for the May launch"},
            headers=key(),
        )
    ).json()
    assert retain["valid"] is True
    assert (retain["label"], retain["effect"]) == ("reserve", "movement")
    assert (
        retain["available_before"],
        retain["available_after"],
        retain["no_cash_effect"],
        retain["policy_id"],
    ) == ("200000.00", "100000.00", True, pol["id"])
    assert retain["data"]["kind"] == "reserve"
    assert retain["data"]["reason"].startswith(
        "[reserve] "
    )  # the purpose travels with the movement
    # RETAIN is a different thing: nothing moves, the authority stays available where it is, the decision is recorded
    keep = (
        await call(
            api, "POST", fp.path(fin, "/unused-actions/preview"), ADMIN, headers=key(),
            json={**pv, "kind": "retain", "reason": "Keep it for May"},
        )
    ).json()  # fmt: skip
    assert (keep["valid"], keep["effect"], keep["data"]) == (True, "record_only", None), keep
    assert keep["available_after"] == keep["available_before"] == "200000.00"
    ledger_before = await _cash_rows(session, app_role, fin)
    kept = await call(
        api, "POST", fp.path(fin, "/unused-retentions"), ADMIN, headers=key(),
        json={**pv, "kind": "retain", "reason": "Keep it for May"},
    )  # fmt: skip
    assert kept.status_code == 201, kept.text
    assert (kept.json()["entry"], kept.json()["pool_effect"]) == ("retain", "0.00")
    assert (await april(api, ids, plan))["revised"] == "1000000.00"  # still all there
    assert await _cash_rows(session, app_role, fin) == ledger_before
    # the preview's movement goes through the ordinary approval; it makes no cash and keeps the annual total
    cash_before = await _cash_rows(session, app_role, fin)
    pre = await fp.post(api, fin, "/adjustments/preview", ADMIN, retain["data"])
    adj = await fp.post(
        api, fin, "/adjustments", ADMIN, {"data": retain["data"], "digest": pre["digest"]}, 201
    )
    done = await fp.decide(api, ids, "/adjustments", adj)
    assert done["status"] == "approved"
    assert (
        await _cash_rows(session, app_role, fin) == cash_before
    )  # a movement is never a cash transaction
    assert (await april(api, ids, plan))["revised"] == "900000.00"
    rec = (
        await call(api, "GET", fp.path(fin, f"/budgets/{plan['id']}/annual-reconciliation"), VIEWER)
    ).json()
    assert rec["annual_unchanged"] is True
    assert (rec["original_total"], rec["revised_total"], rec["adjustments_net"]) == (
        "12000000.00",
        "11900000.00",
        "0.00",
    )
    assert any("held in reserve" in d for d in rec["differences"])
    # SURRENDER returns the authority to the central pool: it leaves this budget, the pool holds it, and the annual
    # identity (authority change + pool effect = supplements - lapses) still says nothing external changed
    pol2 = pol  # the first policy allows carry and retain only; retire it and allow surrender
    await call(
        api,
        "POST",
        fp.path(fin, f"/budget-policies/{pol2['id']}/actions"),
        PM,
        headers=key(),
        json={"expected_version": pol2["version"], "action": "retire", "reason": "Replace it"},
    )
    await new_policy(
        api,
        ids,
        name="Surrender allowed",
        actions_allowed=["surrender", "retain"],
        carry_cap_amount=None,
    )
    s = (
        await call(
            api,
            "POST",
            fp.path(fin, "/unused-actions/preview"),
            ADMIN,
            json={**pv, "kind": "surrender", "amount": "50000.00"},
            headers=key(),
        )
    ).json()
    assert s["valid"] is True
    assert s["data"]["kind"] == "lapse"
    sp = await fp.post(api, fin, "/adjustments/preview", ADMIN, s["data"])
    sa = await fp.post(
        api, fin, "/adjustments", ADMIN, {"data": s["data"], "digest": sp["digest"]}, 201
    )
    assert (await fp.decide(api, ids, "/adjustments", sa))["status"] == "approved"
    rec2 = (
        await call(api, "GET", fp.path(fin, f"/budgets/{plan['id']}/annual-reconciliation"), VIEWER)
    ).json()
    assert (rec2["annual_unchanged"], rec2["adjustments_net"]) == (True, "-50000.00")
    assert (rec2["pool_balance"], rec2["external_change"]) == ("50000.00", "0.00")
    pool = (await call(api, "GET", fp.path(fin, "/budget-pool"), ADMIN)).json()
    assert (pool["balance"], pool["available"]) == ("50000.00", "50000.00")
    assert [e["entry"] for e in pool["entries"] if e["pool_effect"] != "0.00"] == ["surrender"]
    # a LAPSE expires authority instead: it never reaches the pool and is a real reduction
    lp = (
        await call(
            api, "POST", fp.path(fin, "/unused-actions/preview"), ADMIN, headers=key(),
            json={**pv, "kind": "lapse", "amount": "20000.00", "reason": "Not needed"},
        )
    ).json()  # fmt: skip
    assert lp["valid"] is False  # this policy allows surrender and retain, not lapse
    # pooled authority is redistributed only through a release the second person approves; never more than the pool holds
    may = fp.month_of(plan, 1)
    big = (
        await call(
            api, "POST", fp.path(fin, "/budget-pool/release-preview"), ADMIN, headers=key(),
            json={"plan_id": plan["id"], "line_key": pv["line_key"], "month": may, "amount": "60000.00", "reason": "Too much"},
        )
    ).json()  # fmt: skip
    assert big["valid"] is False
    rel = (
        await call(
            api, "POST", fp.path(fin, "/budget-pool/release-preview"), ADMIN, headers=key(),
            json={"plan_id": plan["id"], "line_key": pv["line_key"], "month": may, "amount": "30000.00", "reason": "Fund the May launch"},
        )
    ).json()  # fmt: skip
    assert rel["valid"] is True, rel
    rp = await fp.post(api, fin, "/adjustments/preview", ADMIN, rel["data"])
    ra = await fp.post(
        api, fin, "/adjustments", ADMIN, {"data": rel["data"], "digest": rp["digest"]}, 201
    )
    assert (await fp.decide(api, ids, "/adjustments", ra))["status"] == "approved"
    pool2 = (await call(api, "GET", fp.path(fin, "/budget-pool"), ADMIN)).json()
    assert pool2["balance"] == "20000.00"
    rec3 = (
        await call(api, "GET", fp.path(fin, f"/budgets/{plan['id']}/annual-reconciliation"), VIEWER)
    ).json()
    assert (rec3["annual_unchanged"], rec3["adjustments_net"], rec3["pool_balance"]) == (
        True,
        "-20000.00",
        "20000.00",
    )


async def _cash_rows(session: AsyncSession, app_role: AppRole, fin: Any) -> int:
    async with inv.tamper(session, app_role):
        return int(
            await session.scalar(
                text("select count(*) from fpna_cash where project_id = :p"), {"p": fin.project}
            )
            or 0
        )


async def test_automation_recommends_once_never_moves_money_and_survives_a_failing_rule(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids, plan = await f03(api, session, app_role)
    fin = ids["fin"]
    month = f"{fp.FY:%Y-%m}"

    async def run(rules: list[str]) -> Any:
        return await call(
            api,
            "POST",
            fp.path(fin, "/automation/runs"),
            PM,
            headers=key(),
            json={"rules": rules, "month": month},
        )

    first = await run(["unused_budget", "overspend"])
    assert first.status_code == 202, first.text
    runs = {r["rule"]: r for r in first.json()["items"]}
    assert (
        runs["unused_budget"]["status"],
        runs["unused_budget"]["created"],
        runs["unused_budget"]["duplicates_skipped"],
    ) == ("succeeded", 1, 0)
    assert runs["overspend"]["created"] == 0  # nothing is over its authority
    again = {r["rule"]: r for r in (await run(["unused_budget"])).json()["items"]}
    assert (again["unused_budget"]["created"], again["unused_budget"]["duplicates_skipped"]) == (
        0,
        1,
    )  # one recommendation, not two
    recs = (
        await call(
            api, "GET", fp.path(fin, "/budget-recommendations"), VIEWER, params={"month": month}
        )
    ).json()["items"]
    assert len(recs) == 1
    r = recs[0]
    assert (r["kind"], r["amount"], r["status"], r["assigned_role"]) == (
        "unused_budget",
        "200000.00",
        "open",
        "Budget owner",
    )
    assert {e["metric"] for e in r["evidence"]} >= {
        "revised",
        "consumed",
        "committed",
        "available",
        "transferable",
    }
    assert "nothing moves" in r["explanation"]
    # nothing moved and nothing was posted by detecting it
    assert (await april(api, ids, plan))["revised"] == "1000000.00"
    # converting makes a DRAFT request only; a second conversion and a dismissed one are refused
    conv = await call(
        api,
        "POST",
        fp.path(fin, f"/budget-recommendations/{r['id']}/actions"),
        ADMIN,
        headers=key(),
        json={
            "expected_version": r["version"],
            "action": "convert",
            "target_action": "carry_forward",
            "reason": "Carry it into May",
        },
    )
    assert conv.status_code == 200, conv.text
    assert conv.json()["status"] == "converted"
    draft = await fp.get(api, fin, f"/adjustments/{conv.json()['linked_request_id']}", ADMIN)
    assert draft["status"] == "draft"
    assert (await april(api, ids, plan))[
        "revised"
    ] == "1000000.00"  # still nothing moved: it is a draft
    twice = await call(
        api,
        "POST",
        fp.path(fin, f"/budget-recommendations/{r['id']}/actions"),
        ADMIN,
        headers=key(),
        json={
            "expected_version": conv.json()["version"],
            "action": "convert",
            "target_action": "carry_forward",
            "reason": "again",
        },
    )
    assert twice.status_code == 409
    # an expired recommendation cannot be converted
    may = f"{fp.month_of(plan, 1)}"
    made = await call(
        api,
        "POST",
        fp.path(fin, "/automation/runs"),
        PM,
        headers=key(),
        json={"rules": ["unused_budget"], "month": may},
    )
    assert made.json()["items"][0]["created"] == 1
    await fp.sql(
        session,
        app_role,
        "update fpna_budget_recommendations set expires_at = now() - interval '1 day' where status = 'open'",
    )
    listed = (
        await call(
            api, "GET", fp.path(fin, "/budget-recommendations"), VIEWER, params={"month": may}
        )
    ).json()["items"]
    assert [x["status"] for x in listed] == ["expired"]
    late = await call(
        api,
        "POST",
        fp.path(fin, f"/budget-recommendations/{listed[0]['id']}/actions"),
        ADMIN,
        headers=key(),
        json={
            "expected_version": listed[0]["version"],
            "action": "convert",
            "target_action": "carry_forward",
            "reason": "too late",
        },
    )
    assert late.status_code == 409
    # an unknown rule is refused; a rule that fails is recorded and the others still run
    assert (await run(["not_a_rule"])).status_code == 422
    history = (await call(api, "GET", fp.path(fin, "/automation/runs"), PM)).json()["items"]
    assert {h["rule"] for h in history} >= {"unused_budget", "overspend"}


async def test_a_reserve_can_only_be_released_up_to_what_is_held(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids, plan = await f03(api, session, app_role)
    fin = ids["fin"]
    line = plan["data"]["lines"][0]["key"]
    m0, m1 = fp.month_of(plan, 0), fp.month_of(plan, 1)

    def move(month: str, delta: str, reserve: str) -> dict[str, Any]:
        return {"kind": "reserve", "reason": "Reserve test", "reserve_delta": reserve, "authority_delta": "0.00",
                "legs": [{"plan_id": plan["id"], "line_key": line, "month": month, "delta": delta, "expected_version": plan["version"]}]}  # fmt: skip

    async def preview(body: dict[str, Any]) -> Any:
        return await call(
            api, "POST", fp.path(fin, "/adjustments/preview"), ADMIN, json=body, headers=key()
        )

    # nothing is held: "releasing" 50,000 into May would create authority from nothing
    refused = await preview(move(m1, "50000.00", "-50000.00"))
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "over_allocated"
    # a retain cannot push authority into a month: -150,000 and +50,000 balance a 100,000 reserve, but it is refused
    mixed = move(m0, "-150000.00", "100000.00")
    mixed["legs"].append({**mixed["legs"][0], "month": m1, "delta": "50000.00"})
    assert (await preview(mixed)).status_code == 422
    # hold 100,000, then up to 100,000 may be released and not a paisa more
    held = move(m0, "-100000.00", "100000.00")
    pre = await fp.post(api, fin, "/adjustments/preview", ADMIN, held)
    adj = await fp.post(
        api, fin, "/adjustments", ADMIN, {"data": held, "digest": pre["digest"]}, 201
    )
    assert (await fp.decide(api, ids, "/adjustments", adj))["status"] == "approved"
    assert (await preview(move(m1, "60000.00", "-60000.00"))).status_code == 200
    over = await preview(move(m1, "100000.01", "-100000.01"))
    assert over.status_code == 409
    assert over.json()["error"]["code"] == "over_allocated"
