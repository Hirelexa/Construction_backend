# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Budget movement races on independent sessions (D-05): a month's authority is reserved under a row lock taken
in one order (plan, then adjustment), so racing requests either both apply in order or one is refused; nothing
deadlocks, nothing is taken twice, and a rejected or cancelled movement gives its reservation back."""

import asyncio
import itertools
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio

from app.core.clock import set_clock
from tests.sp_support import ADMIN, PM
from tests.test_fpna_concurrency import FY, decide, fpna, setup, submit
from tests.test_planning_concurrency import api, conc, key, scalar, sql  # noqa: F401

pytestmark = pytest.mark.concurrency


def move(plan: dict[str, Any], kind: str, to: int, amount: str = "800000.00") -> dict[str, Any]:
    line, months = plan["data"]["lines"][0]["key"], plan["data"]["lines"][0]["months"]
    legs = [{"plan_id": plan["id"], "line_key": line, "month": months[0]["month"], "delta": f"-{amount}", "expected_version": plan["version"]}]  # fmt: skip
    if kind != "lapse":
        legs.append({"plan_id": plan["id"], "line_key": line, "month": months[to]["month"], "delta": amount, "expected_version": plan["version"]})  # fmt: skip
    return {
        "kind": kind,
        "reason": "Race",
        "reserve_delta": "0.00",
        "authority_delta": f"-{amount}" if kind == "lapse" else "0.00",
        "legs": legs,
    }


async def create(conc: dict[str, Any], data: dict[str, Any], k: str | None = None) -> Any:
    pv = await fpna(conc, "POST", "/adjustments/preview", json=data, headers=key())
    if pv.status_code != 200:
        return pv  # the held authority is already refused at preview
    return await fpna(
        conc,
        "POST",
        "/adjustments",
        json={"data": data, "digest": pv.json()["digest"]},
        headers={"Idempotency-Key": k} if k else key(),
    )


_YEARS = itertools.count(
    4
)  # each test gets its own fiscal year: the database is shared by the module


async def ready(conc: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    ids = await setup(conc)
    body = {
        "name": "FY", "fiscal_start": str(FY.replace(year=FY.year + next(_YEARS))), "owner_id": ids["admin"], "currency": "INR", "policy": "approval",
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
    return ids, dict(plan)


async def test_a_carry_and_a_lapse_of_the_same_authority_cannot_both_be_created(
    conc: dict[str, Any],
) -> None:
    _, plan = await ready(conc)
    both = await asyncio.gather(
        create(conc, move(plan, "carry_next", 1)), create(conc, move(plan, "lapse", 0))
    )
    assert sorted(r.status_code for r in both) == [201, 409], [r.text for r in both]


async def test_the_same_request_retried_together_makes_one_movement(conc: dict[str, Any]) -> None:
    _, plan = await ready(conc)
    data = move(plan, "carry_next", 1)
    pv = (await fpna(conc, "POST", "/adjustments/preview", json=data, headers=key())).json()
    k = key()["Idempotency-Key"]
    body = {"data": data, "digest": pv["digest"]}
    rs = await asyncio.gather(
        *[
            fpna(conc, "POST", "/adjustments", json=body, headers={"Idempotency-Key": k})
            for _ in range(4)
        ]
    )
    ok = [r for r in rs if r.status_code in (200, 201)]
    assert ok, [r.text for r in rs]
    assert {r.json()["id"] for r in ok} == {
        ok[0].json()["id"]
    }  # one movement, however often it is sent


async def test_a_cancelled_movement_gives_its_reservation_back(conc: dict[str, Any]) -> None:
    _, plan = await ready(conc)
    first = await create(conc, move(plan, "carry_next", 1))
    assert first.status_code == 201
    blocked = await create(conc, move(plan, "carry_next", 2))
    assert blocked.status_code == 409  # the first still holds the ₹8 lakh
    rec = first.json()
    gone = await fpna(
        conc,
        "POST",
        f"/adjustments/{rec['id']}/actions",
        json={"expected_version": rec["version"], "action": "cancel", "reason": "Not needed"},
        headers=key(),
    )
    assert gone.status_code == 200, gone.text
    assert (
        await create(conc, move(plan, "carry_next", 2))
    ).status_code == 201  # the authority is free again


async def test_a_rejected_movement_gives_its_reservation_back(conc: dict[str, Any]) -> None:
    _, plan = await ready(conc)
    rec = await submit(
        conc, "/adjustments", (await create(conc, move(plan, "carry_next", 1))).json()
    )
    assert (await create(conc, move(plan, "carry_next", 2))).status_code == 409
    no = await fpna(
        conc, "POST", f"/adjustments/{rec['id']}/actions", PM,
        json={"expected_version": rec["version"], "action": "reject", "reason": "Not wanted", "approval_id": rec["approval_id"]},
        headers=key(),
    )  # fmt: skip
    assert no.status_code == 200, no.text
    assert (await create(conc, move(plan, "carry_next", 2))).status_code == 201


async def test_approving_one_movement_while_another_is_created_never_takes_the_month_twice(
    conc: dict[str, Any],
) -> None:
    _, plan = await ready(conc)
    other = move(plan, "carry_next", 2)
    pv = (
        await fpna(conc, "POST", "/adjustments/preview", json=other, headers=key())
    ).json()  # fine: nothing held yet
    rec = await submit(
        conc, "/adjustments", (await create(conc, move(plan, "carry_next", 1))).json()
    )

    async def approve() -> Any:
        return await fpna(
            conc, "POST", f"/adjustments/{rec['id']}/actions", PM,
            json={"expected_version": rec["version"], "action": "approve", "reason": "Approved together", "approval_id": rec["approval_id"]},
            headers=key(),
        )  # fmt: skip

    async def make() -> Any:
        return await fpna(
            conc,
            "POST",
            "/adjustments",
            json={"data": other, "digest": pv["digest"]},
            headers=key(),
        )

    ok, made = await asyncio.gather(approve(), make())
    assert ok.status_code == 200, ok.text
    assert made.status_code == 409, (
        made.text
    )  # the ₹8 lakh is taken once, whichever request arrives first


# --- the carry expiry job against an extension decision on the same balance ---------------------------


def _at(local: str) -> None:
    moment = datetime.fromisoformat(f"{local}+05:30").astimezone(UTC)
    set_clock(lambda: moment)


@pytest_asyncio.fixture
async def clock() -> AsyncIterator[None]:
    yield
    set_clock(None)


async def _carried_balance(conc: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str]:
    """A three-month policy, ₹2,00,000 carried April to May and approved on 20 May: valid through 31 July."""
    _, plan = await ready(conc)
    year = plan["data"]["lines"][0]["months"][1]["month"][:4]
    _at(f"{year}-05-20 10:00")
    await sql(
        conc,
        "update fpna_budget_policies set status = 'retired' where status in ('draft', 'active')",
    )  # one policy per scope: the earlier test's is done
    body = {"name": f"Three-month carry {uuid.uuid4().hex[:6]}", "actions_allowed": ["carry_forward", "surrender", "retain"], "same_year_only": True,
            "expiry_months": 3, "effective_from": "2020-01-01", "reason": "Illustrative test policy"}  # fmt: skip
    pol = (await fpna(conc, "POST", "/budget-policies", ADMIN, json=body, headers=key())).json()
    act = await fpna(
        conc, "POST", f"/budget-policies/{pol['id']}/actions", PM,
        json={"expected_version": pol["version"], "action": "activate", "reason": "Approved"},
        headers=key(),
    )  # fmt: skip
    assert act.status_code == 200, act.text
    made = await create(conc, move(plan, "carry_next", 1, "200000.00"))
    assert made.status_code == 201, made.text
    rec = await submit(conc, "/adjustments", made.json())
    assert (await decide(conc, "/adjustments", rec)).status_code == 200
    items = (await fpna(conc, "GET", "/carry-balances")).json()["items"]
    mine = [
        b
        for b in items
        if b["expiry_date"] == f"{year}-07-31" and b["carried_amount"] == "200000.00"
    ]
    assert len(mine) == 1, items
    return plan, mine[0], year


async def _run_expiry(conc: dict[str, Any], year: str) -> Any:
    return await fpna(
        conc, "POST", "/automation/runs", PM,
        json={"rules": ["carry_expiry"], "month": f"{year}-05"}, headers=key(),
    )  # fmt: skip


async def _balance(conc: dict[str, Any], bid: str) -> dict[str, Any]:
    items = (await fpna(conc, "GET", "/carry-balances")).json()["items"]
    return next(dict(b) for b in items if b["id"] == bid)


async def _assert_ledger_balanced(conc: dict[str, Any], plan: dict[str, Any]) -> None:
    # carries, extensions and expiry never change the annual authority or the central pool
    rec = (await fpna(conc, "GET", f"/budgets/{plan['id']}/annual-reconciliation")).json()
    assert rec["annual_unchanged"] is True, rec
    net = await scalar(
        conc,
        "select coalesce(sum(l.delta), 0) from fpna_adjustment_legs l join fpna_adjustments a on a.id = l.adjustment_id where l.plan_id = :p and a.status = 'approved'",
        p=plan["id"],
    )
    assert Decimal(net) == 0
    pool = await scalar(
        conc,
        "select coalesce(sum(pool_effect), 0) from fpna_authority_ledger where adjustment_id in (select adjustment_id from fpna_adjustment_legs where plan_id = :p)",
        p=plan["id"],
    )
    assert Decimal(pool) == 0


async def test_the_expiry_job_and_an_extension_decided_together_never_both_win_after_expiry(
    conc: dict[str, Any], clock: None
) -> None:
    plan, bal, year = await _carried_balance(conc)
    _at(f"{year}-07-30 09:00")
    ext = await fpna(
        conc, "POST", f"/carry-balances/{bal['id']}/extensions", ADMIN,
        json={"to_expires_on": f"{year}-08-31", "reason": "Launch moved"}, headers=key(),
    )  # fmt: skip
    assert ext.status_code == 201, ext.text
    _at(f"{year}-08-01 00:30")  # the day after the last usable day: the job expires it
    ran, decided = await asyncio.gather(
        _run_expiry(conc, year),
        fpna(conc, "POST", f"/carry-extensions/{ext.json()['id']}/actions", PM,
             json={"action": "approve", "reason": "Together"}, headers=key()),
    )  # fmt: skip
    assert ran.status_code == 202, ran.text
    assert decided.status_code == 409, decided.text  # expired authority is never revived
    after = await _balance(conc, bal["id"])
    assert (after["expiry_status"], after["expiry_date"], after["frozen_amount"]) == ("expired", f"{year}-07-31", "200000.00")  # fmt: skip
    events = [e["event"] for e in after["events"]]
    assert "extended" not in events, events
    assert events.count("expired") == 1, events
    # the waiting request can only be rejected, and the balance stays expired
    rejected = await fpna(
        conc, "POST", f"/carry-extensions/{ext.json()['id']}/actions", PM,
        json={"action": "reject", "reason": "Too late"}, headers=key(),
    )  # fmt: skip
    assert rejected.status_code == 200, rejected.text
    assert (await _balance(conc, bal["id"]))["expiry_status"] == "expired"
    await _assert_ledger_balanced(conc, plan)


async def test_the_expiry_job_and_an_extension_decided_together_inside_the_warning_window_extend_once(
    conc: dict[str, Any], clock: None
) -> None:
    plan, bal, year = await _carried_balance(conc)
    _at(f"{year}-07-25 09:00")  # six days before expiry: the job would warn
    ext = await fpna(
        conc, "POST", f"/carry-balances/{bal['id']}/extensions", ADMIN,
        json={"to_expires_on": f"{year}-08-31", "reason": "Launch moved"}, headers=key(),
    )  # fmt: skip
    assert ext.status_code == 201, ext.text
    ran, decided = await asyncio.gather(
        _run_expiry(conc, year),
        fpna(conc, "POST", f"/carry-extensions/{ext.json()['id']}/actions", PM,
             json={"action": "approve", "reason": "Together"}, headers=key()),
    )  # fmt: skip
    assert ran.status_code == 202, ran.text
    assert decided.status_code == 200, (
        decided.text
    )  # nothing has expired: the extension is never lost
    after = await _balance(conc, bal["id"])
    assert (after["expiry_status"], after["expiry_date"], after["frozen_amount"]) == ("active", f"{year}-08-31", "0.00")  # fmt: skip
    events = [e["event"] for e in after["events"]]
    assert events.count("extended") == 1, events
    assert "expired" not in events, events
    # a repeat of either request changes nothing
    assert (
        await fpna(
            conc,
            "POST",
            f"/carry-extensions/{ext.json()['id']}/actions",
            PM,
            json={"action": "approve", "reason": "Again"},
            headers=key(),
        )
    ).status_code == 409
    await _run_expiry(conc, year)
    again = await _balance(conc, bal["id"])
    assert [e["event"] for e in again["events"]].count("extended") == 1
    assert again["expiry_date"] == f"{year}-08-31"
    await _assert_ledger_balanced(conc, plan)
