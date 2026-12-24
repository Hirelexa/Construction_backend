# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Financial concurrency on independent database sessions: simultaneous HTTP requests against committed data.

Invariants checked in every race: no deadlock (each pair finishes within seconds), exactly one coherent outcome,
no half-applied movement (the legs, the ledger, the pool and the audit agree), no double consumption of one
amount, and the right conflict response for the loser. Spending and commitments are facts from other modules, so
they are never refused: a movement is checked *against* them, and each test also shows the two orders that
decide the race, run one after the other."""

import asyncio
import itertools
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D
from typing import Any

import pytest

from app.core.clock import set_clock
from tests.sp_support import ADMIN, PM
from tests.test_fpna_concurrency import FY, decide, fpna, setup, submit
from tests.test_planning_concurrency import TODAY, api, conc, key, scalar, sql  # noqa: F401

pytestmark = pytest.mark.concurrency
_FUTURE = itertools.count(
    30
)  # a fiscal year of its own for every test: the module shares one database
_PAST = itertools.count(
    1
)  # spending only counts once its month is behind us, so those tests plan in the past


@pytest.fixture(autouse=True)
def _clock() -> Iterator[None]:
    yield
    set_clock(None)


def at(day: date, hour: int = 12) -> None:
    moment = datetime(day.year, day.month, day.day, hour, 0, tzinfo=UTC)
    set_clock(lambda: moment)


async def ready(conc: dict[str, Any], *, past: bool = False) -> dict[str, Any]:
    ids = await setup(conc)
    body = {
        "name": "FY", "fiscal_start": str(FY.replace(year=FY.year + (-next(_PAST) if past else next(_FUTURE)))), "owner_id": ids["admin"], "currency": "INR", "policy": "approval",
        "lines": [{"key": str(uuid.uuid4()), "dimensions": {"department_id": ids["dept"], "cost_center_id": ids["centre"], "category_id": ids["cat"]}, "annual": "12000000.00", "method": "equal", "months": []}],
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
    assert plan["status"] == "active", plan
    await map_sources(conc, ids)
    if not conc.get(
        "budget_policy"
    ):  # one policy for the module's shared database; every test may carry
        pol = {"name": "Policy", "actions_allowed": ["carry_forward", "surrender", "retain", "reserve", "lapse"], "same_year_only": True,
               "expiry_months": 3, "effective_from": "2020-01-01", "reason": "Test policy"}  # fmt: skip
        made = (await fpna(conc, "POST", "/budget-policies", json=pol, headers=key())).json()
        act = await fpna(conc, "POST", f"/budget-policies/{made['id']}/actions", PM, json={"expected_version": made["version"], "action": "activate", "reason": "Approved"}, headers=key())  # fmt: skip
        assert act.status_code == 200, act.text
        conc["budget_policy"] = made["id"]
    return dict(plan)


async def map_sources(conc: dict[str, Any], ids: dict[str, Any]) -> None:
    for module in ("expense", "contractor", "labour_cost"):
        await sql(
            conc,
            "insert into fpna_source_mappings (id, organization_id, project_id, module, key_id, department_id, cost_center_id, category_id)"
            " select gen_random_uuid(), :o, :p, cast(:m as varchar), null, :d, :c, :t where not exists (select 1 from fpna_source_mappings where project_id = :p and module = cast(:m as varchar))",
            o=conc["org"], p=conc["site"].project, m=module, d=ids["dept"], c=ids["centre"], t=ids["cat"],
        )  # fmt: skip


def month(plan: dict[str, Any], i: int) -> str:
    return str(plan["data"]["lines"][0]["months"][i]["month"])


def line(plan: dict[str, Any]) -> str:
    return str(plan["data"]["lines"][0]["key"])


def leg(plan: dict[str, Any], i: int, delta: str) -> dict[str, Any]:
    return {
        "plan_id": plan["id"],
        "line_key": line(plan),
        "month": month(plan, i),
        "delta": delta,
        "expected_version": plan["version"],
    }


def carry(
    plan: dict[str, Any], src: int, dst: int, amount: str, reason: str = "Carry"
) -> dict[str, Any]:
    return {"kind": "carry_next", "reason": reason, "reserve_delta": "0.00", "authority_delta": "0.00", "legs": [leg(plan, src, f"-{amount}"), leg(plan, dst, amount)]}  # fmt: skip


def surrender(plan: dict[str, Any], i: int, amount: str) -> dict[str, Any]:
    return {"kind": "lapse", "reason": "[surrender] Return to the pool", "reserve_delta": "0.00", "authority_delta": f"-{amount}", "legs": [leg(plan, i, f"-{amount}")]}  # fmt: skip


def release(plan: dict[str, Any], i: int, amount: str) -> dict[str, Any]:
    return {"kind": "supplement", "reason": "[pool_release] Fund the launch", "reserve_delta": "0.00", "authority_delta": amount, "legs": [leg(plan, i, amount)]}  # fmt: skip


async def create(
    conc: dict[str, Any], data: dict[str, Any], k: dict[str, str] | None = None
) -> Any:
    pv = await fpna(conc, "POST", "/adjustments/preview", json=data, headers=key())
    if pv.status_code != 200:
        return pv
    return await fpna(
        conc,
        "POST",
        "/adjustments",
        json={"data": data, "digest": pv.json()["digest"]},
        headers=k or key(),
    )


async def sent(conc: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    made = await create(conc, data)
    assert made.status_code == 201, made.text
    return await submit(conc, "/adjustments", made.json())


async def approved(conc: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    rec = await sent(conc, data)
    done = await decide(conc, "/adjustments", rec)
    assert done.status_code == 200, done.text
    return dict(done.json())


async def within(*calls: Any) -> list[Any]:
    """Run requests together; a deadlock would show as a timeout, not a hang."""
    return list(await asyncio.wait_for(asyncio.gather(*calls), timeout=60))


async def revised(conc: dict[str, Any], plan: dict[str, Any], i: int) -> D:
    rows = (
        await fpna(
            conc,
            "GET",
            "/utilization",
            params={
                "scope": "project",
                "start": month(plan, i) + "-01",
                "end": month(plan, i) + "-01",
                "plan_id": plan["id"],
            },
        )
    ).json()["items"]
    return D(rows[0]["revised"])


async def applied_count(conc: dict[str, Any], plan: dict[str, Any]) -> int:
    return int(await scalar(conc, "select count(distinct a.id) from fpna_adjustments a join fpna_adjustment_legs l on l.adjustment_id = a.id where a.status = 'approved' and l.plan_id = :p", p=plan["id"]))  # fmt: skip


async def spend(conc: dict[str, Any], plan: dict[str, Any], amount: str) -> None:
    head = await scalar(
        conc, "select id from expense_heads where organization_id = :o limit 1", o=conc["org"]
    )
    if head is None:
        head = uuid.uuid4()
        await sql(
            conc,
            "insert into expense_heads (id, organization_id, name, kind) values (:h, :o, 'Site', 'operating')",
            h=head,
            o=conc["org"],
        )
    await sql(
        conc,
        "insert into expenses (organization_id, project_id, head_id, amount, expense_date, payee, origin, reference) values (:o, :p, :h, :a, :d, 'Vendor', 'manual', :r)",
        o=conc["org"], p=conc["site"].project, h=head, a=D(amount), d=date.fromisoformat(month(plan, 0) + "-10"), r=f"r-{uuid.uuid4().hex[:6]}",
    )  # fmt: skip


async def commit(conc: dict[str, Any], plan: dict[str, Any], amount: str) -> None:
    c, wo, mr, d = (
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
        date.fromisoformat(month(plan, 0) + "-10"),
    )
    org, p = conc["org"], conc["site"].project
    await sql(
        conc,
        "insert into labour_contractors (id, organization_id, name, trade) values (:c, :o, :n, 'civil')",
        c=c,
        o=org,
        n=f"Sai {c.hex[:6]}",
    )
    await sql(conc, "insert into contractor_work_orders (id, organization_id, work_order_no, contractor_id, project_id, start_date, status) values (:w, :o, :n, :c, :p, :d, 'active')", w=wo, o=org, n=f"WO{wo.hex[:6]}", c=c, p=p, d=d)  # fmt: skip
    await sql(conc, "insert into muster_rolls (id, organization_id, project_id, work_date, total_wage) values (:m, :o, :p, :d, 1)", m=mr, o=org, p=p, d=d)  # fmt: skip
    await sql(conc, "insert into labour_cost_entries (organization_id, project_id, work_order_id, muster_roll_id, period, regular_wages, overtime_wages, total) values (:o, :p, :w, :m, :d, :a, 0, :a)", o=org, p=p, w=wo, m=mr, d=d.replace(day=1), a=D(amount))  # fmt: skip
    await sql(conc, "insert into forecast_settings (organization_id, project_id, contractor_payment_days) values (:o, :p, 0) on conflict do nothing", o=org, p=p)  # fmt: skip


# 1 ---------------------------------------------------------------------------------------------------


async def test_expiry_racing_the_approval_of_a_movement(conc: dict[str, Any]) -> None:
    plan = await ready(conc)
    await approved(
        conc, carry(plan, 0, 1, "200000.00")
    )  # ₹2 lakh carried into the second month, valid three months
    pending = await sent(
        conc, carry(plan, 1, 2, "1100000.00")
    )  # a movement out of that month waits for approval
    bal = (await fpna(conc, "GET", "/carry-balances")).json()["items"][0]
    expires = date.fromisoformat(bal["expiry_date"])
    at(
        date(expires.year + (expires.month == 12), expires.month % 12 + 1, 1)
    )  # the day after the last usable day

    async def expire() -> Any:
        return await fpna(
            conc,
            "POST",
            "/automation/runs",
            PM,
            json={"rules": ["carry_expiry"], "month": month(plan, 1)},
            headers=key(),
        )

    ok, run = await within(decide(conc, "/adjustments", pending), expire())
    assert run.status_code == 202, run.text
    assert ok.status_code in (200, 409), (
        ok.text
    )  # approved, or refused because the freeze came first: never both
    items = (await fpna(conc, "GET", "/carry-balances")).json()["items"]
    frozen = sum(D(b["frozen_amount"]) for b in items)
    keys = [month(plan, i) for i in range(12)]
    for b in items:  # what is frozen is never more than what the month still holds
        assert D(b["frozen_amount"]) <= await revised(
            conc, plan, keys.index(b["destination_month"])
        )
    if ok.status_code == 200:
        assert await applied_count(conc, plan) == 2  # the carry and the movement, each once
        assert await revised(conc, plan, 1) == D("100000.00")
    else:
        assert await applied_count(conc, plan) == 1
        assert frozen > 0
    # what the approval released is frozen by the next run (a pending reservation had protected it); after that
    # settles, any number of runs together change nothing and no balance expires twice
    await within(expire(), expire())
    settled = (await fpna(conc, "GET", "/carry-balances")).json()["items"]
    more = await within(expire(), expire(), expire())
    assert all(r.status_code == 202 for r in more)
    final = (await fpna(conc, "GET", "/carry-balances")).json()["items"]
    assert [(b["id"], b["frozen_amount"], b["expiry_status"]) for b in final] == [(b["id"], b["frozen_amount"], b["expiry_status"]) for b in settled]  # fmt: skip
    twice = await scalar(conc, "select count(*) from (select balance_id from fpna_carry_events where event = 'expired' group by balance_id having count(*) > 1) x")  # fmt: skip
    assert twice == 0


# 2 and 3 ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("fact", ["commitment", "expenditure"])
async def test_a_movement_racing_a_new_commitment_or_expenditure(
    conc: dict[str, Any], fact: str
) -> None:
    past = fact == "expenditure"
    plan = await ready(conc, past=past)
    add = commit if fact == "commitment" else spend
    # the two orders that decide the race, one after the other: the fact first refuses the movement ...
    first = await sent(conc, carry(plan, 0, 1, "900000.00"))
    await add(conc, plan, "200000.00")
    refused = await decide(conc, "/adjustments", first)
    assert refused.status_code == 409, (
        refused.text
    )  # ₹10 lakh - ₹2 lakh leaves ₹8 lakh: ₹9 lakh cannot move
    assert await revised(conc, plan, 0) == D("1000000.00")  # nothing was applied
    # ... and the movement first leaves the fact to be recorded (it is a fact, never refused)
    plan2 = await ready(conc, past=past)
    done = await approved(conc, carry(plan2, 0, 1, "700000.00"))
    assert done["status"] == "approved"
    await add(conc, plan2, "200000.00")
    assert await revised(conc, plan2, 0) == D("300000.00")
    # together: whichever commits first decides, never both, never half
    plan3 = await ready(conc, past=past)
    rec = await sent(conc, carry(plan3, 0, 1, "900000.00"))
    ok, _ = await within(decide(conc, "/adjustments", rec), add(conc, plan3, "200000.00"))
    assert ok.status_code in (200, 409), ok.text
    after = await revised(conc, plan3, 0)
    assert after == (D("100000.00") if ok.status_code == 200 else D("1000000.00"))
    assert await applied_count(conc, plan3) == (1 if ok.status_code == 200 else 0)
    status = await scalar(conc, "select status from fpna_adjustments where id = :i", i=rec["id"])
    assert status == ("approved" if ok.status_code == 200 else "submitted")


# 4 ---------------------------------------------------------------------------------------------------


async def test_two_requests_to_extend_the_same_expiry(conc: dict[str, Any]) -> None:
    plan = await ready(conc)
    await approved(conc, carry(plan, 0, 1, "200000.00"))
    bal = (await fpna(conc, "GET", "/carry-balances")).json()["items"][0]
    expires = date.fromisoformat(bal["expiry_date"])
    to = date(expires.year + (expires.month == 12), expires.month % 12 + 1, 28).isoformat()

    async def ask(reason: str) -> Any:
        return await fpna(
            conc,
            "POST",
            f"/carry-balances/{bal['id']}/extensions",
            json={"to_expires_on": to, "reason": reason},
            headers=key(),
        )

    a, b = await within(ask("First"), ask("Second"))
    assert sorted((a.status_code, b.status_code)) == [201, 409], (a.text, b.text)
    pending = next(r for r in (a, b) if r.status_code == 201).json()
    assert await scalar(conc, "select count(*) from fpna_carry_extensions where balance_id = :b and status = 'pending'", b=bal["id"]) == 1  # fmt: skip

    async def decide_ext(who: str) -> Any:
        return await fpna(
            conc,
            "POST",
            f"/carry-extensions/{pending['id']}/actions",
            who,
            json={"action": "approve", "reason": "Fine"},
            headers=key(),
        )

    x, y = await within(decide_ext(PM), decide_ext(PM))
    assert sorted((x.status_code, y.status_code)) == [200, 409], (x.text, y.text)
    assert await scalar(conc, "select count(*) from fpna_carry_events where balance_id = :b and event = 'extended'", b=bal["id"]) == 1  # fmt: skip
    final = (await fpna(conc, "GET", "/carry-balances")).json()["items"][0]
    assert (final["expiry_date"], final["original_expiry_date"]) == (to, bal["expiry_date"])


# 5 ---------------------------------------------------------------------------------------------------


async def test_two_simultaneous_surrenders_of_the_same_authority(conc: dict[str, Any]) -> None:
    plan = await ready(conc)
    first, second = surrender(plan, 0, "800000.00"), surrender(plan, 0, "700000.00")
    pvs = [
        (await fpna(conc, "POST", "/adjustments/preview", json=d, headers=key())).json()["digest"]
        for d in (first, second)
    ]
    results = await within(*[fpna(conc, "POST", "/adjustments", json={"data": d, "digest": g}, headers=key()) for d, g in zip((first, second), pvs, strict=True)])  # fmt: skip
    assert sorted(r.status_code for r in results) == [201, 409], [r.text for r in results]
    winner = next(r.json() for r in results if r.status_code == 201)
    done = await decide(conc, "/adjustments", await submit(conc, "/adjustments", winner))
    assert done.status_code == 200, done.text
    pool = (await fpna(conc, "GET", "/budget-pool")).json()
    assert D(pool["balance"]) in (
        D("800000.00"),
        D("700000.00"),
    )  # exactly one surrender reached the pool
    assert await revised(conc, plan, 0) == D("1000000.00") - D(pool["balance"])
    assert await scalar(conc, "select count(*) from fpna_authority_ledger where entry = 'surrender' and project_id = :p", p=conc["site"].project) == 1  # fmt: skip


# 6 ---------------------------------------------------------------------------------------------------


async def test_pool_redistribution_competing_for_the_same_authority(conc: dict[str, Any]) -> None:
    plan = await ready(conc)
    base = D(
        (await fpna(conc, "GET", "/budget-pool")).json()["balance"]
    )  # the module shares one project's pool
    await approved(conc, surrender(plan, 0, "500000.00"))
    assert D((await fpna(conc, "GET", "/budget-pool")).json()["balance"]) == base + D("500000.00")
    pool_now = base + D("500000.00")
    ask = str((pool_now * D("0.6")).quantize(D("0.01")))  # each fits alone, the two together do not
    a, b = release(plan, 1, ask), release(plan, 2, ask)
    pvs = [
        (await fpna(conc, "POST", "/adjustments/preview", json=d, headers=key())).json()["digest"]
        for d in (a, b)
    ]
    results = await within(*[fpna(conc, "POST", "/adjustments", json={"data": d, "digest": g}, headers=key()) for d, g in zip((a, b), pvs, strict=True)])  # fmt: skip
    assert sorted(r.status_code for r in results) == [201, 409], [r.text for r in results]
    winner = next(r.json() for r in results if r.status_code == 201)
    pool = (await fpna(conc, "GET", "/budget-pool")).json()
    assert (D(pool["balance"]), D(pool["asked_for"])) == (pool_now, D(ask))
    done = await decide(conc, "/adjustments", await submit(conc, "/adjustments", winner))
    assert done.status_code == 200, done.text
    assert D((await fpna(conc, "GET", "/budget-pool")).json()["balance"]) == pool_now - D(
        ask
    )  # never twice
    big = await create(conc, release(plan, 2, str(pool_now - D(ask) + D("1.00"))))
    assert big.status_code == 409, big.text  # never more than the pool holds
    assert await scalar(conc, "select coalesce(sum(pool_effect), 0) from fpna_authority_ledger where project_id = :p", p=conc["site"].project) == pool_now - D(ask)  # fmt: skip


# 7 ---------------------------------------------------------------------------------------------------


async def test_an_approval_racing_a_cancellation(conc: dict[str, Any]) -> None:
    plan = await ready(conc)
    rec = await sent(conc, carry(plan, 0, 1, "800000.00"))

    async def cancel() -> Any:
        return await fpna(conc, "POST", f"/adjustments/{rec['id']}/actions", ADMIN, json={"expected_version": rec["version"], "action": "cancel", "reason": "Changed my mind"}, headers=key())  # fmt: skip

    ok, gone = await within(decide(conc, "/adjustments", rec), cancel())
    status = await scalar(conc, "select status from fpna_adjustments where id = :i", i=rec["id"])
    codes = sorted((ok.status_code, gone.status_code))
    assert status in ("approved", "cancelled"), status
    if status == "approved":
        assert ok.status_code == 200, ok.text
        assert gone.status_code in (403, 409), gone.text
        assert await revised(conc, plan, 0) == D("200000.00")
    else:
        assert gone.status_code == 200, gone.text
        assert ok.status_code in (403, 409), ok.text
        assert await revised(conc, plan, 0) == D("1000000.00")
        assert (
            await create(conc, carry(plan, 0, 1, "800000.00"))
        ).status_code == 201  # the reservation was released
    assert codes != [200, 200]
    assert await applied_count(conc, plan) == (1 if status == "approved" else 0)


# 8 ---------------------------------------------------------------------------------------------------


async def test_a_bank_match_submitted_twice_at_once(conc: dict[str, Any]) -> None:
    ids = await setup(conc)
    p, org = conc["site"].project, conc["org"]
    cash, line_id, stmt = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    import json

    src = {"module": "sales", "entity_type": "manual", "entity_id": str(uuid.uuid4()), "project_id": p, "version": 1, "reference": "x", "hint": "contractor"}  # fmt: skip
    today = TODAY
    await sql(conc, "insert into fpna_cash (id, organization_id, project_id, obligation_key, source, direction, class, stage, amount, remaining, due_on, forecast_on, digest) values (:i, :o, :p, :k, cast(:s as jsonb), 'out', 'operating', 'invoiced', 100000, 100000, :d, :d, 'x')", i=cash, o=org, p=p, k=f"assumption:{cash}", s=json.dumps(src), d=today)  # fmt: skip
    await sql(conc, "insert into bank_statements (id, organization_id, bank_account_id, period_start, period_end, file_name, sha256, line_count) values (:s, :o, :a, :d, :d, 'x.csv', 'h', 1)", s=stmt, o=org, a=ids["account"], d=today)  # fmt: skip
    await sql(conc, "insert into bank_statement_lines (id, organization_id, bank_account_id, statement_id, txn_date, description, line_hash, debit, credit, reference) values (:l, :o, :a, :s, :d, 'Pay', 'lh2', 50000, 0, 'UTR0002222')", l=line_id, o=org, a=ids["account"], s=stmt, d=today)  # fmt: skip
    row = (
        await fpna(
            conc,
            "GET",
            "/bank-rows",
            params={"start": str(today), "end": str(today), "account_id": ids["account"]},
        )
    ).json()["items"][0]
    body = {"bank_row_id": row["id"], "bank_version": row["version"], "reason": "Match", "allocations": [{"cash_id": str(cash), "version": 1, "amount": "50000.00"}]}  # fmt: skip
    same = key()
    both = await within(
        fpna(conc, "POST", "/matches", json=body, headers=same),
        fpna(conc, "POST", "/matches", json=body, headers=same),
    )
    ok = [r for r in both if r.status_code in (200, 201)]
    assert ok
    assert len({r.json()["id"] for r in ok}) == 1  # the same retry is one match
    mid = ok[0].json()
    s1, s2 = await within(
        fpna(conc, "POST", f"/matches/{mid['id']}/actions", ADMIN, json={"expected_version": mid["version"], "action": "submit", "reason": "Send"}, headers=key()),
        fpna(conc, "POST", f"/matches/{mid['id']}/actions", ADMIN, json={"expected_version": mid["version"], "action": "submit", "reason": "Send again"}, headers=key()),
    )  # fmt: skip
    assert sorted((s1.status_code, s2.status_code)) == [200, 409], (s1.text, s2.text)
    sub = next(r.json() for r in (s1, s2) if r.status_code == 200)
    d1, d2 = await within(decide(conc, "/matches", sub), decide(conc, "/matches", sub))
    assert sorted((d1.status_code, d2.status_code)) == [200, 409], (d1.text, d2.text)
    assert (
        await scalar(conc, "select matched from fpna_cash where id = :i", i=cash) == 50000
    )  # cleared once
    assert (
        await scalar(conc, "select count(*) from fpna_matches where bank_row_id = :b", b=row["id"])
        >= 1
    )
