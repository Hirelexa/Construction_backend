# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Real concurrency for financial planning: independent sessions, committed data, simultaneous requests."""

import asyncio
import json
import uuid
from datetime import timedelta
from decimal import Decimal as D
from typing import Any

import pytest

from app.modules.forecast.service import process_pending
from tests.sp_support import ADMIN, PM
from tests.test_planning_concurrency import TODAY, api, clean_file, conc, key, scalar, sql  # noqa: F401

pytestmark = pytest.mark.concurrency
FY = (
    TODAY.replace(month=4, day=1)
    if TODAY.month >= 4
    else TODAY.replace(year=TODAY.year - 1, month=4, day=1)
)


async def fpna(conc: dict[str, Any], method: str, tail: str, who: str = ADMIN, **kw: Any) -> Any:
    return await api(conc, method, f"/fpna{tail}", who, **kw)


async def workflow(conc: dict[str, Any], subject: str) -> None:
    approver = await scalar(conc, "select id from users where email = :e", e=PM)
    role, employee = uuid.uuid4(), uuid.uuid4()
    p = conc["site"].project
    await sql(
        conc,
        "insert into team_roles (id, organization_id, project_id, name) values (:i, :o, :p, :n)",
        i=role,
        o=conc["org"],
        p=p,
        n=f"{subject} approver",
    )
    known = await scalar(conc, "select id from employees where user_id = :u", u=approver)
    if known is None:
        await sql(
            conc,
            "insert into employees (id, organization_id, employee_code, user_id, full_name, joined_on) values (:i, :o, :c, :u, 'Approver', current_date)",
            i=employee,
            o=conc["org"],
            c=f"E{str(employee)[:6]}",
            u=approver,
        )
    else:
        employee = known
    await sql(
        conc,
        "insert into team_members (id, organization_id, project_id, number, role_id, employee_id, allocation_percent, status) values (gen_random_uuid(), :o, :p, (select coalesce(max(number), 0) + 1 from team_members where project_id = :p), :r, :e, 100, 'active')",
        o=conc["org"],
        p=p,
        r=role,
        e=employee,
    )
    flow = (
        await api(
            conc,
            "POST",
            "/approval-workflows",
            json={"name": f"{subject} flow", "subject_type": subject, "status": "draft"},
        )
    ).json()
    await api(
        conc,
        "POST",
        "/approval-levels",
        json={
            "workflow_id": flow["id"],
            "level_order": 1,
            "name": "Checker",
            "approver_role_id": str(role),
        },
    )
    await api(
        conc,
        "PUT",
        f"/approval-workflows/{flow['id']}",
        json={"name": f"{subject} flow", "subject_type": subject, "status": "active"},
    )


async def setup(conc: dict[str, Any]) -> dict[str, Any]:
    if conc.get("fpna"):
        return dict(conc["fpna"])
    org, p = conc["org"], conc["site"].project
    ids = {k: str(uuid.uuid4()) for k in ("dept", "centre", "cat", "lender")}
    await sql(
        conc,
        "insert into departments (id, organization_id, name) values (:i, :o, 'Marketing')",
        i=ids["dept"],
        o=org,
    )
    await sql(
        conc,
        "insert into cost_codes (id, organization_id, project_id, code, name, cost_type) values (:i, :o, :p, 'CC1', 'Centre', 'direct')",
        i=ids["centre"],
        o=org,
        p=p,
    )
    await sql(
        conc,
        "insert into cost_codes (id, organization_id, project_id, code, name, cost_type, parent_id) values (:i, :o, :p, 'CA', 'Cat', 'direct', :c)",
        i=ids["cat"],
        o=org,
        p=p,
        c=ids["centre"],
    )
    await sql(
        conc,
        "insert into fpna_lenders (id, organization_id, name) values (:i, :o, 'State Bank')",
        i=ids["lender"],
        o=org,
    )
    for subject in (
        "fpna_budget",
        "fpna_adjustment",
        "fpna_facility",
        "fpna_debt_event",
        "fpna_match",
        "fpna_transfer",
    ):
        await workflow(conc, subject)
    acc = (
        await api(
            conc,
            "POST",
            "/bank-accounts",
            json={
                "name": "Escrow",
                "bank_name": "SBI",
                "account_last4": "1111",
                "account_type": "current",
                "opening_balance": "1000000.00",
                "opening_date": str(TODAY - timedelta(days=100)),
            },
        )
    ).json()
    ids["account"] = acc["id"]
    ids["admin"] = str(await scalar(conc, "select id from users where email = :e", e=ADMIN))
    conc["fpna"] = ids
    return dict(ids)


async def decide(conc: dict[str, Any], base: str, rec: dict[str, Any], who: str = PM) -> Any:
    return await fpna(
        conc,
        "POST",
        f"{base}/{rec['id']}/actions",
        who,
        json={
            "expected_version": rec["version"],
            "action": "approve",
            "reason": "Approved together",
            "approval_id": rec["approval_id"],
        },
        headers=key(),
    )


async def submit(conc: dict[str, Any], base: str, rec: dict[str, Any]) -> dict[str, Any]:
    r = await fpna(
        conc,
        "POST",
        f"{base}/{rec['id']}/actions",
        ADMIN,
        json={"expected_version": rec["version"], "action": "submit", "reason": "Send it"},
        headers=key(),
    )
    assert r.status_code == 200, r.text
    return dict(r.json())


async def test_the_same_movement_approved_together_is_applied_once(conc: dict[str, Any]) -> None:
    ids = await setup(conc)
    body = {
        "name": "FY",
        "fiscal_start": str(FY),
        "owner_id": ids["admin"],
        "currency": "INR",
        "policy": "approval",
        "lines": [
            {
                "key": str(uuid.uuid4()),
                "dimensions": {
                    "department_id": ids["dept"],
                    "cost_center_id": ids["centre"],
                    "category_id": ids["cat"],
                },
                "annual": "12000000.00",
                "method": "equal",
                "months": [],
            }
        ],
    }
    pv = (await fpna(conc, "POST", "/budgets/preview", json=body, headers=key())).json()
    plan = (
        await fpna(
            conc,
            "POST",
            "/budgets",
            json={"data": pv["normalized"], "digest": pv["digest"]},
            headers=key(),
        )
    ).json()
    for action in ("submit", "approve", "activate"):
        who = ADMIN if action == "submit" else PM
        payload = {"expected_version": plan["version"], "action": action, "reason": action + " it"}
        if action == "approve":
            payload["approval_id"] = plan["approval_id"]
        plan = (
            await fpna(
                conc, "POST", f"/budgets/{plan['id']}/actions", who, json=payload, headers=key()
            )
        ).json()
    assert plan["status"] == "active"
    line, months = plan["data"]["lines"][0]["key"], plan["data"]["lines"][0]["months"]
    move = {
        "kind": "carry_next",
        "reason": "Carry",
        "reserve_delta": "0.00",
        "authority_delta": "0.00",
        "legs": [
            {
                "plan_id": plan["id"],
                "line_key": line,
                "month": months[0]["month"],
                "delta": "-800000.00",
                "expected_version": plan["version"],
            },
            {
                "plan_id": plan["id"],
                "line_key": line,
                "month": months[1]["month"],
                "delta": "800000.00",
                "expected_version": plan["version"],
            },
        ],
    }
    mv = (await fpna(conc, "POST", "/adjustments/preview", json=move, headers=key())).json()
    adj = (
        await fpna(
            conc, "POST", "/adjustments", json={"data": move, "digest": mv["digest"]}, headers=key()
        )
    ).json()
    adj = await submit(conc, "/adjustments", adj)
    results = await asyncio.gather(*[decide(conc, "/adjustments", adj) for _ in range(4)])
    assert sorted(r.status_code for r in results).count(200) == 1, [r.status_code for r in results]
    assert all(r.status_code in (200, 409) for r in results)
    assert (
        await scalar(
            conc,
            "select count(*) from fpna_adjustment_legs l join fpna_adjustments a on a.id = l.adjustment_id where a.status = 'approved' and a.id = :a",
            a=adj["id"],
        )
        == 2
    )
    revised = (
        await fpna(
            conc,
            "GET",
            "/utilization",
            params={
                "scope": "project",
                "start": months[0]["month"] + "-01",
                "end": months[1]["month"] + "-01",
                "plan_id": plan["id"],
            },
        )
    ).json()["items"]
    assert [u["revised"] for u in revised] == ["200000.00", "1800000.00"]


async def test_two_draws_that_do_not_both_fit_the_sanction_are_not_both_approved(
    conc: dict[str, Any],
) -> None:
    ids = await setup(conc)
    terms = {
        "lender_id": ids["lender"],
        "reference": f"FAC-{uuid.uuid4().hex[:6]}",
        "purpose": "Build",
        "sanctioned": "50000000.00",
        "currency": "INR",
        "annual_rate": "0.100000",
        "term_months": 60,
        "first_due": str(TODAY + timedelta(days=30)),
        "method": "emi",
        "moratorium_months": 0,
        "interest_treatment": "pay",
        "fees": "0.00",
    }
    fac = (await fpna(conc, "POST", "/facilities", json=terms, headers=key())).json()
    fac = await submit(conc, "/facilities", fac)
    fac = (await decide(conc, "/facilities", fac)).json()
    fac = (
        await fpna(
            conc,
            "POST",
            f"/facilities/{fac['id']}/actions",
            PM,
            json={"expected_version": fac["version"], "action": "activate", "reason": "Go live"},
            headers=key(),
        )
    ).json()
    events = []
    for n in range(2):
        evidence = await clean_file(conc, "settlement_evidence")
        ev = await fpna(
            conc,
            "POST",
            f"/facilities/{fac['id']}/events",
            json={
                "expected_version": fac["version"],
                "kind": "draw",
                "on": str(TODAY),
                "principal": "30000000.00",
                "interest": "0.00",
                "fees": "0.00",
                "reference": f"DRAW-{n}",
                "evidence_id": evidence,
                "reason": "Draw",
            },
            headers=key(),
        )
        assert ev.status_code == 201, ev.text
        events.append(await submit(conc, "/debt-events", ev.json()))
    results = await asyncio.gather(*[decide(conc, "/debt-events", e) for e in events])
    assert sorted(r.status_code for r in results) == [200, 409], [
        (r.status_code, r.text[:120]) for r in results
    ]
    got = (await fpna(conc, "GET", f"/facilities/{fac['id']}")).json()
    assert (got["drawn"], got["undrawn"]) == (
        "30000000.00",
        "20000000.00",
    )  # never 6 crore of a 5 crore sanction
    assert (
        await scalar(
            conc,
            "select count(*) from fpna_cash where obligation_key like 'debt:%' and project_id = :p",
            p=conc["site"].project,
        )
        == 1
    )


async def test_a_bank_row_cannot_be_cleared_twice_by_matches_approved_together(
    conc: dict[str, Any],
) -> None:
    ids = await setup(conc)
    p, org = conc["site"].project, conc["org"]
    cash, line, stmt = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    src = {
        "module": "sales",
        "entity_type": "manual",
        "entity_id": str(uuid.uuid4()),
        "project_id": p,
        "version": 1,
        "reference": "x",
        "hint": "contractor",
    }
    await sql(
        conc,
        "insert into fpna_cash (id, organization_id, project_id, obligation_key, source, direction, class, stage, amount, remaining, due_on, forecast_on, digest) values (:i, :o, :p, :k, cast(:s as jsonb), 'out', 'operating', 'invoiced', 100000, 100000, :d, :d, 'x')",
        i=cash,
        o=org,
        p=p,
        k=f"assumption:{cash}",
        s=json.dumps(src),
        d=TODAY,
    )
    await sql(
        conc,
        "insert into bank_statements (id, organization_id, bank_account_id, period_start, period_end, file_name, sha256, line_count) values (:s, :o, :a, :d, :d, 'x.csv', 'h', 1)",
        s=stmt,
        o=org,
        a=ids["account"],
        d=TODAY,
    )
    await sql(
        conc,
        "insert into bank_statement_lines (id, organization_id, bank_account_id, statement_id, txn_date, description, line_hash, debit, credit, reference) values (:l, :o, :a, :s, :d, 'Pay', 'lh', 50000, 0, 'UTR0001111')",
        l=line,
        o=org,
        a=ids["account"],
        s=stmt,
        d=TODAY,
    )
    row = (
        await fpna(
            conc,
            "GET",
            "/bank-rows",
            params={"start": str(TODAY), "end": str(TODAY), "account_id": ids["account"]},
        )
    ).json()["items"][0]
    matches = []
    for n in range(2):
        m = await fpna(
            conc,
            "POST",
            "/matches",
            json={
                "bank_row_id": row["id"],
                "bank_version": row["version"],
                "reason": f"Match {n}",
                "allocations": [{"cash_id": str(cash), "version": 1, "amount": "50000.00"}],
            },
            headers=key(),
        )
        assert m.status_code == 201, m.text
        matches.append(await submit(conc, "/matches", m.json()))
    results = await asyncio.gather(*[decide(conc, "/matches", m) for m in matches])
    assert sorted(r.status_code for r in results) == [200, 409], [
        (r.status_code, r.text[:140]) for r in results
    ]
    assert await scalar(conc, "select matched from fpna_cash where id = :i", i=cash) == 50000
    assert (
        await scalar(
            conc,
            "select count(*) from crm_domain_events_outbox where event_type = 'fpna.cash.cleared' and project_id = :p",
            p=p,
        )
        == 1
    )


async def test_forecast_runs_asked_together_are_one_job_and_workers_make_one_snapshot(
    conc: dict[str, Any],
) -> None:
    ids = await setup(conc)
    body = {
        "scope": "project",
        "as_of": str(TODAY),
        "start": str(TODAY.replace(day=1)),
        "months": 3,
        "grain": "month",
        "opening_source_id": ids["account"],
        "reserve": "0.00",
        "include_financing": True,
    }
    results = await asyncio.gather(
        *[fpna(conc, "POST", "/forecasts/run", json=body, headers=key()) for _ in range(5)]
    )
    assert {r.status_code for r in results} == {202}
    assert len({r.json()["id"] for r in results}) == 1

    async def worker() -> dict[str, int]:
        from sqlalchemy.ext.asyncio import AsyncSession

        async with AsyncSession(conc["engine"], expire_on_commit=False) as s:
            return await process_pending(s)

    runs = await asyncio.gather(*[worker() for _ in range(3)])
    assert sum(r["fpna_done"] for r in runs) == 1, runs
    job = (await fpna(conc, "GET", f"/jobs/{results[0].json()['id']}")).json()
    assert job["state"] == "succeeded"
    assert (
        await scalar(conc, "select count(*) from fpna_forecasts where id = :i", i=job["result_id"])
        == 1
    )


async def test_two_approvals_of_one_transfer_post_one_pair_of_legs(conc: dict[str, Any]) -> None:
    from tests import test_inventory_api as inv

    ids = await setup(conc)
    other = (
        await inv.call(
            conc["client"], "POST", "/projects", ADMIN, json={"code": "birch", "name": "Birch"}
        )
    ).json()
    acct = (
        await inv.call(
            conc["client"], "POST", f"/projects/{other['id']}/bank-accounts", ADMIN,
            json={
                "name": "Birch", "bank_name": "SBI", "account_last4": "9999", "account_type": "current",
                "opening_balance": "1000000.00", "opening_date": str(TODAY - timedelta(days=100)),
            },
        )
    ).json()  # fmt: skip
    made = (
        await fpna(
            conc, "POST", "/transfers",
            json={
                "destination_project_id": other["id"], "source_account_id": ids["account"],
                "destination_account_id": acct["id"], "amount": "250000.00", "currency": "INR",
                "transfer_date": str(TODAY), "reference": f"TRF-{uuid.uuid4().hex[:8]}", "reason": "Site works",
            },
            headers=key(),
        )
    ).json()  # fmt: skip
    t = await submit(conc, "/transfers", made)
    results = await asyncio.gather(*[decide(conc, "/transfers", t) for _ in range(4)])
    assert sorted(r.status_code for r in results).count(200) == 1, [r.status_code for r in results]
    assert all(r.status_code in (200, 409) for r in results)
    assert (
        await scalar(
            conc,
            "select count(*) from fpna_cash where obligation_key = :k",
            k=f"transfer:{t['reference']}",
        )
        == 2
    )


async def _active_plan(conc: dict[str, Any], ids: dict[str, Any]) -> dict[str, Any]:
    body = {
        "name": "FY", "fiscal_start": str(FY.replace(year=FY.year + 3)), "owner_id": ids["admin"], "currency": "INR", "policy": "approval",
        "lines": [{
            "key": str(uuid.uuid4()),
            "dimensions": {"department_id": ids["dept"], "cost_center_id": ids["centre"], "category_id": ids["cat"]},
            "annual": "12000000.00", "method": "equal", "months": [],
        }],
    }  # fmt: skip
    pv = (await fpna(conc, "POST", "/budgets/preview", json=body, headers=key())).json()
    plan = (
        await fpna(
            conc,
            "POST",
            "/budgets",
            json={"data": pv["normalized"], "digest": pv["digest"]},
            headers=key(),
        )
    ).json()
    for action in ("submit", "approve", "activate"):
        payload = {"expected_version": plan["version"], "action": action, "reason": action + " it"}
        if action == "approve":
            payload["approval_id"] = plan["approval_id"]
        plan = (
            await fpna(
                conc,
                "POST",
                f"/budgets/{plan['id']}/actions",
                ADMIN if action == "submit" else PM,
                json=payload,
                headers=key(),
            )
        ).json()
    assert plan["status"] == "active"
    return dict(plan)


async def test_two_movements_that_do_not_both_fit_the_available_budget_are_not_both_created(
    conc: dict[str, Any],
) -> None:
    """D-05: a month's budget is reserved when a movement is created, under lock. Two different
    movements each take ₹8 lakh of a month's ₹10 lakh; created at the same instant, exactly one is, and
    only that one can then be approved. The same ₹8 lakh is never taken twice."""
    ids = await setup(conc)
    plan = await _active_plan(conc, ids)
    line, months = plan["data"]["lines"][0]["key"], plan["data"]["lines"][0]["months"]
    previews: list[tuple[dict[str, Any], str]] = []
    for target in (1, 2):  # carry the same ₹8 lakh into two different months
        move = {
            "kind": "carry_next", "reason": "Carry", "reserve_delta": "0.00", "authority_delta": "0.00",
            "legs": [
                {"plan_id": plan["id"], "line_key": line, "month": months[0]["month"], "delta": "-800000.00", "expected_version": plan["version"]},
                {"plan_id": plan["id"], "line_key": line, "month": months[target]["month"], "delta": "800000.00", "expected_version": plan["version"]},
            ],
        }  # fmt: skip
        pr = await fpna(conc, "POST", "/adjustments/preview", json=move, headers=key())
        assert pr.status_code == 200, pr.text  # both look fine while neither exists yet
        previews.append((move, pr.json()["digest"]))

    async def create(move: dict[str, Any], digest: str) -> Any:
        return await fpna(
            conc, "POST", "/adjustments", json={"data": move, "digest": digest}, headers=key()
        )

    results = await asyncio.gather(*[create(m, d) for m, d in previews])
    codes = sorted(r.status_code for r in results)
    assert codes.count(201) == 1, codes  # the budget is reserved under lock: only one fits
    assert all(c in (201, 409) for c in codes), codes
    winner = await submit(
        conc, "/adjustments", next(r.json() for r in results if r.status_code == 201)
    )
    done = await decide(conc, "/adjustments", winner)
    assert done.status_code == 200, done.text
    assert (
        await scalar(
            conc,
            "select count(distinct a.id) from fpna_adjustments a join fpna_adjustment_legs l on l.adjustment_id = a.id"
            " where a.status = 'approved' and l.plan_id = :p",
            p=plan["id"],
        )
        == 1
    )  # this plan only: other tests share the database
    revised = (
        await fpna(
            conc,
            "GET",
            "/utilization",
            params={
                "scope": "project",
                "start": months[0]["month"] + "-01",
                "end": months[2]["month"] + "-01",
                "plan_id": plan["id"],
            },
        )
    ).json()["items"]
    assert D(revised[0]["revised"]) == D("200000.00")  # the month was never taken twice
    assert sum(D(u["revised"]) for u in revised) == D("3000000.00")  # the three months still add up


async def test_two_worker_processes_recalculate_one_forecast_once(conc: dict[str, Any]) -> None:
    """Two real operating-system processes run the worker command at the same moment: one snapshot."""
    import os
    import sys

    ids = await setup(conc)
    body = {
        "scope": "project", "as_of": str(TODAY), "start": str(TODAY.replace(day=1)), "months": 3, "grain": "month",
        "opening_source_id": ids["account"], "reserve": "0.00", "include_financing": True,
    }  # fmt: skip
    job = (await fpna(conc, "POST", "/forecasts/run", json=body, headers=key())).json()
    url = conc["engine"].url.render_as_string(hide_password=False)  # the fixture's own database
    env = {**os.environ, "DATABASE_URL": url, "ENVIRONMENT": "test"}
    procs = [
        await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.cli", "run-forecasts", env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        for _ in range(2)
    ]  # fmt: skip
    outs = [(await p.communicate())[0].decode() for p in procs]
    assert [p.returncode for p in procs] == [0, 0], outs
    state = (await fpna(conc, "GET", f"/jobs/{job['id']}")).json()
    assert state["state"] == "succeeded"
    assert (
        await scalar(
            conc, "select count(*) from fpna_forecasts where id = :i", i=state["result_id"]
        )
        == 1
    )
    assert (
        await scalar(conc, "select count(*) from fpna_forecasts where job_id = :j", j=job["id"])
        == 1
    )
