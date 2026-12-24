# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Carried-forward authority has a validity period (D-14). The worked example: April's unused ₹2,00,000 is carried
into May under a three-month policy; ₹75,000 is spent in May; only the remaining ₹1,25,000 can expire, on the day
after 31 July (the validity period includes the destination month). The clock is controlled; nothing posts."""

from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import set_clock
from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, call, key

FY = date(2026, 4, 1)


@pytest.fixture
def at() -> Iterator[Callable[[str], None]]:
    def go(local: str) -> None:
        moment = datetime.fromisoformat(f"{local}+05:30").astimezone(UTC)
        set_clock(lambda: moment)

    yield go
    set_clock(None)


async def policy(api: AsyncClient, fin: Any, **over: Any) -> dict[str, Any]:
    body = {"name": "Three-month carry", "actions_allowed": ["carry_forward", "surrender", "retain"], "same_year_only": True,
            "expiry_months": 3, "effective_from": "2020-01-01", "reason": "Illustrative test policy", **over}  # fmt: skip
    made = (
        await call(api, "POST", fp.path(fin, "/budget-policies"), ADMIN, json=body, headers=key())
    ).json()
    act = await call(
        api,
        "POST",
        fp.path(fin, f"/budget-policies/{made['id']}/actions"),
        PM,
        headers=key(),
        json={"expected_version": made["version"], "action": "activate", "reason": "Approved"},
    )
    assert act.status_code == 200, act.text
    return dict(act.json())


def move(
    plan: dict[str, Any], line: str, frm: int, to: int, amount: str, kind: str = "carry_next"
) -> dict[str, Any]:
    return {"kind": kind, "reason": "Carry unused authority", "reserve_delta": "0.00", "authority_delta": "0.00",
            "legs": [{"plan_id": plan["id"], "line_key": line, "month": fp.month_of(plan, frm), "delta": f"-{amount}", "expected_version": plan["version"]},
                     {"plan_id": plan["id"], "line_key": line, "month": fp.month_of(plan, to), "delta": amount, "expected_version": plan["version"]}]}  # fmt: skip


async def approved(api: AsyncClient, ids: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    pv = await fp.post(api, ids["fin"], "/adjustments/preview", ADMIN, data)
    adj = await fp.post(
        api, ids["fin"], "/adjustments", ADMIN, {"data": data, "digest": pv["digest"]}, 201
    )
    return await fp.decide(api, ids, "/adjustments", adj)


async def balances(api: AsyncClient, fin: Any, **params: Any) -> list[dict[str, Any]]:
    return list(
        (await call(api, "GET", fp.path(fin, "/carry-balances"), ADMIN, params=params)).json()[
            "items"
        ]
    )


async def run(api: AsyncClient, fin: Any) -> dict[str, Any]:
    r = await call(
        api,
        "POST",
        fp.path(fin, "/automation/runs"),
        PM,
        headers=key(),
        json={"rules": ["carry_expiry"], "month": "2026-05"},
    )
    assert r.status_code == 202, r.text
    return dict(r.json()["items"][0])


async def setup(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, at: Callable[[str], None]
) -> tuple[dict[str, Any], dict[str, Any], str]:
    at("2026-05-20 10:00")
    ids = await fp.world(api, session, app_role)
    plan = await fp.active_plan(api, ids, fp.plan_input(ids, annual="12000000.00", fiscal=FY))
    await fp.map_sources(session, app_role, ids, "expense", "contractor", "labour_cost")
    await policy(api, ids["fin"])
    return ids, plan, plan["data"]["lines"][0]["key"]


async def test_the_worked_example_and_its_boundary_dates(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, at: Callable[[str], None]
) -> None:
    ids, plan, line = await setup(api, session, app_role, at)
    fin = ids["fin"]
    await approved(
        api, ids, move(plan, line, 0, 1, "200000.00")
    )  # April's ₹2,00,000 into May, approved on 20 May
    await fp.expense(session, app_role, ids, "75000.00", date(2026, 5, 10))  # ₹75,000 spent in May
    b = (await balances(api, fin))[0]
    assert (b["source_month"], b["destination_month"], b["expiry_date"]) == (
        "2026-04",
        "2026-05",
        "2026-07-31",
    )  # May, June, July
    assert (
        b["original_allocation"],
        b["carried_amount"],
        b["consumed_amount"],
        b["remaining_carried_balance"],
    ) == ("1000000.00", "200000.00", "75000.00", "125000.00")
    assert (b["expiry_status"], b["frozen_amount"], b["policy_version"] is not None) == (
        "active",
        "0.00",
        True,
    )
    # a distant date: nothing to warn about yet, and running again changes nothing
    at("2026-06-15 12:00")
    quiet = await run(api, fin)
    assert (quiet["created"], quiet["duplicates_skipped"]) == (0, 0)
    # 31 July is the LAST usable day (the validity includes the destination month): 23:59 IST is still active,
    # and the 14-day warning has been raised once
    at("2026-07-31 23:59")
    warn = await run(api, fin)
    assert warn["created"] == 1
    again = await run(api, fin)
    assert (again["created"], again["duplicates_skipped"]) == (
        0,
        0,
    )  # warned once; the balance remembers it
    b = (await balances(api, fin))[0]
    assert (b["expiry_status"], b["frozen_amount"], b["remaining_carried_balance"]) == (
        "expiring_soon",
        "0.00",
        "125000.00",
    )
    # the next project day: only the remaining eligible ₹1,25,000 expires and is frozen; repeated runs are idempotent
    at("2026-08-01 00:00")
    gone = await run(api, fin)
    assert gone["created"] == 1
    at("2026-08-01 05:30")  # UTC midnight changes nothing
    for _ in range(3):
        rerun = await run(api, fin)
        assert rerun["created"] == 0
    b = (await balances(api, fin))[0]
    assert (b["expiry_status"], b["frozen_amount"]) == ("expired", "125000.00")
    assert [e["event"] for e in b["events"]] == [
        "created",
        "warned",
        "expired",
    ]  # immutable history, no duplicates
    recs = (
        await call(
            api, "GET", fp.path(fin, "/budget-recommendations"), ADMIN, params={"month": "2026-05"}
        )
    ).json()["items"]
    expiry = [r for r in recs if r["kind"] == "carry_expiry"]
    assert sorted(r["status"] for r in expiry) == ["open", "open"]  # the warning and the expiry
    assert {r["suggested_action"] for r in expiry} == {"review", "surrender"}
    assert all(r["amount"] == "125000.00" for r in expiry)
    # nothing was posted: no cash row, no bank movement, the annual authority is unchanged
    async with inv.tamper(session, app_role):
        assert (
            await session.scalar(
                text(
                    "select count(*) from fpna_cash where project_id = :p and obligation_key like 'carry%'"
                ),
                {"p": fin.project},
            )
            == 0
        )
    rec = (
        await call(api, "GET", fp.path(fin, f"/budgets/{plan['id']}/annual-reconciliation"), ADMIN)
    ).json()
    assert rec["annual_unchanged"] is True, rec
    # an event cannot be changed or removed
    async with inv.tamper(session, app_role):
        with pytest.raises(Exception, match="never changed or removed"):
            await session.execute(text("update fpna_carry_events set amount = 1"))
        await session.rollback()


async def test_expired_authority_cannot_be_moved_again_only_surrendered(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, at: Callable[[str], None]
) -> None:
    ids, plan, line = await setup(api, session, app_role, at)
    fin = ids["fin"]
    await approved(api, ids, move(plan, line, 0, 1, "200000.00"))
    await fp.expense(session, app_role, ids, "75000.00", date(2026, 5, 10))
    at("2026-08-01 00:01")
    await run(api, fin)
    # May holds ₹11,25,000 available of which ₹1,25,000 is frozen: ₹10,00,000 can still move, no more
    data = move(plan, line, 1, 2, "1050000.00")
    refused = await call(
        api, "POST", fp.path(fin, "/adjustments/preview"), ADMIN, json=data, headers=key()
    )
    assert refused.status_code == 409
    assert "has only 1000000.00 that can move" in refused.text
    fine = await call(
        api,
        "POST",
        fp.path(fin, "/adjustments/preview"),
        ADMIN,
        json=move(plan, line, 1, 2, "1000000.00"),
        headers=key(),
    )
    assert fine.status_code == 200, fine.text
    # beyond the free ₹10,00,000 only a surrender may reach: the frozen ₹1,25,000 can be given back, never kept or moved
    pv = {
        "plan_id": plan["id"],
        "line_key": line,
        "month": fp.month_of(plan, 1),
        "amount": "1125000.00",
        "reason": "Expired authority",
    }
    keep = (
        await call(
            api,
            "POST",
            fp.path(fin, "/unused-actions/preview"),
            ADMIN,
            json={**pv, "kind": "retain"},
            headers=key(),
        )
    ).json()
    assert keep["valid"] is False
    give = (
        await call(
            api,
            "POST",
            fp.path(fin, "/unused-actions/preview"),
            ADMIN,
            json={**pv, "kind": "surrender"},
            headers=key(),
        )
    ).json()
    assert give["valid"] is True, give
    done = await approved(api, ids, give["data"])  # surrendered through the ordinary approval
    assert done["status"] == "approved"
    b = (await balances(api, fin))[0]
    assert (b["expiry_status"], b["frozen_amount"]) == ("closed", "0.00")
    assert [e["event"] for e in b["events"]] == ["created", "expired", "released", "closed"]
    rec = (
        await call(api, "GET", fp.path(fin, f"/budgets/{plan['id']}/annual-reconciliation"), ADMIN)
    ).json()
    assert (
        (rec["annual_unchanged"], rec["adjustments_net"], rec["pool_balance"])
        == (
            True,
            "-1125000.00",
            "1125000.00",
        )
    )  # surrendered into the central pool: the authority is not lost  # the surrender is a recorded reduction


async def test_spending_commitments_and_chains_are_protected(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, at: Callable[[str], None]
) -> None:
    ids, plan, line = await setup(api, session, app_role, at)
    fin = ids["fin"]
    await approved(api, ids, move(plan, line, 0, 1, "200000.00"))
    # chaining: carrying May's authority into June before expiry inherits the 31 July expiry, not 31 August
    at("2026-06-10 09:00")
    await approved(api, ids, move(plan, line, 1, 2, "100000.00"))
    june = next(b for b in await balances(api, fin) if b["destination_month"] == "2026-06")
    assert june["expiry_date"] == "2026-07-31"
    # spending of ₹2,50,000 in May uses the carried ₹2,00,000 first: nothing is left to expire
    await fp.expense(session, app_role, ids, "250000.00", date(2026, 5, 12))
    at("2026-08-02 10:00")
    await run(api, fin)
    may = next(b for b in await balances(api, fin) if b["destination_month"] == "2026-05")
    assert (may["expiry_status"], may["frozen_amount"], may["remaining_carried_balance"]) == (
        "closed",
        "0.00",
        "0.00",
    )
    recs = [
        r
        for r in (
            await call(
                api,
                "GET",
                fp.path(fin, "/budget-recommendations"),
                ADMIN,
                params={"month": "2026-05"},
            )
        ).json()["items"]
        if r["kind"] == "carry_expiry"
    ]
    assert recs == []  # valid spending is never frozen and raises no expiry recommendation


async def extension(
    api: AsyncClient,
    fin: Any,
    balance: dict[str, Any],
    to: str,
    who: str = ADMIN,
    expect: int = 201,
) -> Any:
    r = await call(api, "POST", fp.path(fin, f"/carry-balances/{balance['id']}/extensions"), who, headers=key(), json={"to_expires_on": to, "reason": "Launch moved to August"})  # fmt: skip
    assert r.status_code == expect, r.text
    return r.json()


async def decide_extension(
    api: AsyncClient,
    fin: Any,
    ext: dict[str, Any],
    who: str,
    action: str = "approve",
    expect: int = 200,
) -> Any:
    r = await call(api, "POST", fp.path(fin, f"/carry-extensions/{ext['id']}/actions"), who, headers=key(), json={"action": action, "reason": "Decided"})  # fmt: skip
    assert r.status_code == expect, r.text
    return r.json()


async def test_an_extension_needs_a_second_person_keeps_the_original_date_and_never_revives_expired_authority(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, at: Callable[[str], None]
) -> None:
    ids, plan, line = await setup(api, session, app_role, at)
    fin = ids["fin"]
    await approved(api, ids, move(plan, line, 0, 1, "200000.00"))
    await fp.expense(session, app_role, ids, "75000.00", date(2026, 5, 10))
    b = (await balances(api, fin))[0]
    assert b["expiry_date"] == b["original_expiry_date"] == "2026-07-31"
    # rules at the request: later only, within the cap, one waiting request at a time
    await extension(api, fin, b, "2026-07-15", expect=422)
    await extension(
        api, fin, b, "2027-03-31", expect=422
    )  # at most three months beyond the original date
    ext = await extension(api, fin, b, "2026-08-31")
    assert ext["status"] == "pending"
    await extension(api, fin, b, "2026-08-15", expect=409)
    # the person who asked cannot decide it; a second person can
    await decide_extension(api, fin, ext, ADMIN, expect=403)
    done = await decide_extension(api, fin, ext, PM)
    assert (done["status"], done["from_expires_on"], done["to_expires_on"]) == (
        "approved",
        "2026-07-31",
        "2026-08-31",
    )
    await decide_extension(api, fin, ext, PM, expect=409)  # decided once
    b = (await balances(api, fin))[0]
    assert (b["expiry_date"], b["original_expiry_date"]) == ("2026-08-31", "2026-07-31")
    assert [e["event"] for e in b["events"]] == ["created", "extended"]
    assert [x["status"] for x in b["extensions"]] == ["approved"]
    # the old date no longer expires it; the new one does
    at("2026-08-01 00:00")
    await run(api, fin)
    assert (await balances(api, fin))[0]["expiry_status"] != "expired"
    at("2026-09-01 00:00")
    await run(api, fin)
    b = (await balances(api, fin))[0]
    assert (b["expiry_status"], b["frozen_amount"]) == ("expired", "125000.00")
    # expired authority is never revived: no new extension, and nothing waiting can be approved
    await extension(api, fin, b, "2026-10-31", expect=409)


async def test_an_extension_requested_before_expiry_cannot_be_approved_after_it(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, at: Callable[[str], None]
) -> None:
    ids, plan, line = await setup(api, session, app_role, at)
    fin = ids["fin"]
    await approved(api, ids, move(plan, line, 0, 1, "200000.00"))
    b = (await balances(api, fin))[0]
    at("2026-07-30 09:00")
    ext = await extension(api, fin, b, "2026-08-31")
    at("2026-08-02 09:00")
    await run(api, fin)  # it expires first
    await decide_extension(api, fin, ext, PM, expect=409)
    rejected = await decide_extension(api, fin, ext, PM, action="reject")
    assert rejected["status"] == "rejected"
    b = (await balances(api, fin))[0]
    assert (b["expiry_status"], b["expiry_date"]) == ("expired", "2026-07-31")
