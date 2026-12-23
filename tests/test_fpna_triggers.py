# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Every source event that must refresh a forecast, one at a time, through the real API: the snapshot goes
stale, one worker pass queues one job and makes a fresh snapshot, the next pass is quiet, and where the
event has a clear financial effect the new snapshot shows it."""

import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.forecast.service import process_pending
from tests import finance_support as fs
from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import (
    ADMIN,
    PM,
    VIEWER,
    approval_workflow,
    call,
    first_of_month,
    key,
    ok,
    payment_plan,
    user_id,
)
from tests.test_collections_api import proof
from tests.test_fpna_consolidation import second_project
from tests.test_fpna_financing_recon import bank_line, event
from tests.test_fpna_treasury_api import TODAY, run_forecast, terms
from tests.test_sales_plans_api import act as act_plan
from tests.test_sales_plans_api import create as create_plan
from tests.test_sales_plans_api import draft

Ctx = dict[str, Any]
Flow = Callable[[Ctx], Awaitable[None]]


def total(fc: dict[str, Any], key_: str) -> D:
    return sum((D(p[key_]) for p in fc["periods"]), D(0))


async def worker(session: AsyncSession, app_role: AppRole) -> dict[str, int]:
    async with inv.tamper(session, app_role):
        return await process_pending(session)


async def stale(api: AsyncClient, ids: Ctx, forecast: str) -> bool:
    return bool((await fp.get(api, ids["fin"], f"/forecasts/{forecast}/freshness", ADMIN))["stale"])


async def newest(api: AsyncClient, ids: Ctx) -> dict[str, Any]:
    page = await fp.get(api, ids["fin"], "/forecasts", ADMIN, scope="project")
    live = [i for i in page["items"] if not await stale(api, ids, i["id"])]
    assert len(live) == 1
    return dict(live[0])


# --- setups (before the first forecast) and events (the one change) ----------------------------------


async def nothing(c: Ctx) -> None:
    return None


async def with_booking(c: Ctx) -> None:
    c["booking"] = await fs.booking(
        c["session"], c["app_role"], c["fin"], "A-0101", price="5000000.00"
    )


async def with_invoice(c: Ctx) -> None:
    await with_booking(c)
    c["invoice"] = await fs.raise_invoice(c["api"], c["fin"], c["booking"], "100000.00", days=20)


async def with_cancelled_paid(c: Ctx) -> None:
    await with_invoice(c)
    c["paid"] = await fs.pay(c["api"], c["fin"], c["booking"], "100000.00", auto_allocate=True)
    async with inv.tamper(c["session"], c["app_role"]):
        await c["session"].execute(
            text("update bookings set status = 'cancelled', cancelled_at = now(), cancel_reason = 'x', updated_at = clock_timestamp() where id = :b"),
            {"b": c["booking"]},
        )  # fmt: skip
    c["settlement"] = await ok(
        await call(c["api"], "POST", c["fin"].path(f"/bookings/{c['booking']}/settlement"), ADMIN,
                   json={"forfeited_amount": "20000.00", "reason": "Cancellation charge"}),
        201,
    )  # fmt: skip


async def with_plan(c: Ctx) -> None:
    c["pplan"] = await payment_plan(c["api"], c["fin"], stage_on=first_of_month(TODAY, 2))
    c["owner"] = await user_id(c["session"], c["app_role"], ADMIN)
    await approval_workflow(c["api"], c["session"], c["app_role"], c["fin"], "sales_plan", PM)


async def with_active_plan(c: Ctx) -> None:
    await with_plan(c)
    sales = await create_plan(c["api"], c["fin"], draft(c["fin"], c["pplan"], c["owner"]))
    for who, action in ((ADMIN, "submit"), (PM, "approve"), (PM, "activate")):
        sales = await ok(await act_plan(c["api"], c["fin"], sales, action, who=who))
    c["sales"] = sales


async def with_facility(c: Ctx) -> None:
    ids = c["ids"]
    fac = await fp.post(
        c["api"],
        ids["fin"],
        "/facilities",
        ADMIN,
        terms(ids, sanctioned="50000000.00", rate="0.100000", term=60),
        201,
    )
    c["fac"] = await fp.decide(c["api"], ids, "/facilities", fac, ("submit", "approve", "activate"))
    c["evidence"] = await proof(
        c["api"], c["session"], c["app_role"], ids["fin"], "settlement_evidence"
    )


async def with_drawn_facility(c: Ctx) -> None:
    await with_facility(c)
    await event(c["api"], c["ids"], c["fac"], c["evidence"], principal="10000000.00")
    c["fac"] = await fp.get(c["api"], c["ids"]["fin"], f"/facilities/{c['fac']['id']}", ADMIN)
    c["evidence"] = await proof(
        c["api"], c["session"], c["app_role"], c["ids"]["fin"], "settlement_evidence"
    )


async def with_budget(c: Ctx) -> None:
    c["plan"] = await fp.active_plan(c["api"], c["ids"])


async def with_recorded_receipt(c: Ctx) -> None:
    await with_invoice(c)
    c["paid"] = await fs.pay(
        c["api"],
        c["fin"],
        c["booking"],
        "100000.00",
        auto_allocate=True,
        bank_account_id=c["ids"]["account"],
    )
    c["line"] = await bank_line(c["session"], c["app_role"], c["ids"], "0", "100000.00")


async def with_second_project(c: Ctx) -> None:
    c["dest"], c["dacct"] = await second_project(c["api"], c["session"], c["app_role"], c["ids"])


async def with_mapping_targets(c: Ctx) -> None:
    return None


async def ev_expense(c: Ctx) -> None:
    head = await fs.head(c["api"], c["fin"])
    await fs.expense(c["api"], c["fin"], head["id"], "25000.00", day=TODAY)


async def ev_investment(c: Ctx) -> None:
    await ok(
        await call(c["api"], "POST", c["fin"].path("/investments"), ADMIN, headers=key(),
                   json={"kind": "equity", "source_name": "Founder", "amount": "100000.00", "invested_on": str(TODAY)}),
        201,
    )  # fmt: skip


async def ev_booking(c: Ctx) -> None:
    await with_booking(c)


async def ev_cancellation(c: Ctx) -> None:
    async with inv.tamper(c["session"], c["app_role"]):
        await c["session"].execute(
            text("update bookings set status = 'cancelled', cancelled_at = now(), cancel_reason = 'x', updated_at = clock_timestamp() where id = :b"),
            {"b": c["booking"]},
        )  # fmt: skip


async def ev_invoice(c: Ctx) -> None:
    c["invoice"] = await fs.raise_invoice(c["api"], c["fin"], c["booking"], "100000.00", days=20)


async def ev_payment(c: Ctx) -> None:
    await fs.pay(c["api"], c["fin"], c["booking"], "100000.00", auto_allocate=True)


async def ev_refund(c: Ctx) -> None:
    await ok(
        await call(c["api"], "POST", c["fin"].path("/refund-requests"), ADMIN, headers=key(),
                   json={"settlement_id": c["settlement"]["id"], "payment_id": c["paid"]["id"], "currency": "INR",
                         "amount": "80000.00", "reason": "Refund after cancellation"}),
        201,
    )  # fmt: skip


async def ev_agreement(c: Ctx) -> None:
    plan = c["pplan"]
    stages = [{"name": m["name"], "percent": m["percent"], "trigger": m["trigger"], "due_in_days": m["due_in_days"],
               **({"expected_on": str(first_of_month(TODAY, 3))} if m["trigger"] == "on_stage" else {})} for m in plan["milestones"]]  # fmt: skip
    await ok(
        await call(
            c["api"],
            "PATCH",
            c["fin"].path(f"/payment-plans/{plan['id']}"),
            ADMIN,
            json={"milestones": stages},
        )
    )


async def ev_stage_certified(c: Ctx) -> None:
    plan = c["pplan"]
    stage = next(m for m in plan["milestones"] if m["trigger"] == "on_stage")
    await ok(
        await call(c["api"], "POST", c["fin"].path(f"/payment-plans/{plan['id']}/stages/{stage['seq']}/complete"), ADMIN,
                   json={"completed_on": str(TODAY)}),
    )  # fmt: skip


async def ev_progress(c: Ctx) -> None:
    fin = c["fin"]
    report = await ok(
        await call(c["api"], "POST", fin.path("/milestones"), ADMIN,
                   json={"tower_id": fin.site.towers["A"], "name": "Foundation", "baseline_date": str(TODAY)}),
        201,
    )  # fmt: skip
    milestone = report["items"][-1]["id"]
    await ok(
        await call(c["api"], "PATCH", fin.path(f"/milestones/{milestone}/dates"), ADMIN,
                   json={"revised_forecast_date": str(TODAY + timedelta(days=20))}),
    )  # fmt: skip


async def ev_sales_plan_approval(c: Ctx) -> None:
    sales = await create_plan(c["api"], c["fin"], draft(c["fin"], c["pplan"], c["owner"]))
    c["sales"] = sales
    for who, action in ((ADMIN, "submit"), (PM, "approve"), (PM, "activate")):
        sales = await ok(await act_plan(c["api"], c["fin"], sales, action, who=who))
    c["sales"] = sales


async def ev_sales_plan_revision(c: Ctx) -> None:
    await ok(
        await act_plan(c["api"], c["fin"], c["sales"], "revise", who=ADMIN, reason="Rates moved")
    )


async def ev_budget_approval(c: Ctx) -> None:
    await fp.active_plan(c["api"], c["ids"], data=None)


async def ev_redistribution(c: Ctx) -> None:
    plan = c["plan"]
    line = plan["data"]["lines"][0]
    months = line["months"]
    move = {
        "kind": "carry_next", "reason": "Carry to next month", "reserve_delta": "0.00", "authority_delta": "0.00",
        "legs": [
            {"plan_id": plan["id"], "line_key": line["key"], "month": months[0]["month"], "delta": "-100000.00", "expected_version": plan["version"]},
            {"plan_id": plan["id"], "line_key": line["key"], "month": months[1]["month"], "delta": "100000.00", "expected_version": plan["version"]},
        ],
    }  # fmt: skip
    pv = await fp.post(c["api"], c["fin"], "/adjustments/preview", ADMIN, move)
    adj = await fp.post(
        c["api"], c["fin"], "/adjustments", ADMIN, {"data": move, "digest": pv["digest"]}, 201
    )
    await fp.decide(c["api"], c["ids"], "/adjustments", adj)


async def ev_reconciliation(c: Ctx) -> None:
    ids = c["ids"]
    rows = await fp.get(
        c["api"],
        ids["fin"],
        "/cash",
        ADMIN,
        start=str(TODAY - timedelta(days=30)),
        end=str(TODAY + timedelta(days=90)),
        scope="project",
        direction="in",
    )
    mine = [
        e
        for e in rows["items"]
        if e["source"]["entity_type"] == "payment" and e["source"]["entity_id"] == c["paid"]["id"]
    ]
    assert mine
    async with inv.tamper(c["session"], c["app_role"]):
        versions = {
            str(r.id): r.version
            for r in (
                await c["session"].execute(
                    text("select id, version from fpna_cash where id = any(:i)"),
                    {"i": [uuid.UUID(e["id"]) for e in mine]},
                )
            ).all()
        }
    row = next(
        r
        for r in (
            await fp.get(
                c["api"],
                ids["fin"],
                "/bank-rows",
                VIEWER,
                start=str(TODAY),
                end=str(TODAY),
                account_id=ids["account"],
            )
        )["items"]
        if r["id"] == str(c["line"])
    )
    match = await fp.post(
        c["api"], ids["fin"], "/matches", ADMIN,
        {"bank_row_id": row["id"], "bank_version": row["version"], "reason": "Receipt",
         "allocations": [{"cash_id": e["id"], "version": versions[e["id"]], "amount": e["remaining"]} for e in mine]},
        201,
    )  # fmt: skip
    await fp.decide(c["api"], ids, "/matches", match)


async def ev_loan_draw(c: Ctx) -> None:
    await event(c["api"], c["ids"], c["fac"], c["evidence"], principal="5000000.00")


async def ev_loan_repayment(c: Ctx) -> None:
    await event(
        c["api"],
        c["ids"],
        c["fac"],
        c["evidence"],
        kind="repayment",
        principal="100000.00",
        interest="10000.00",
        fees="500.00",
    )


async def ev_transfer(c: Ctx) -> None:
    ids = c["ids"]
    t = dict(await fp.post(c["api"], ids["fin"], "/transfers", ADMIN, {
        "destination_project_id": c["dest"], "source_account_id": ids["account"], "destination_account_id": c["dacct"],
        "amount": "500000.00", "currency": "INR", "transfer_date": str(TODAY), "reference": f"TRF-{uuid.uuid4().hex[:8]}",
        "reason": "Fund the second project"}, 201))  # fmt: skip
    await fp.decide(c["api"], ids, "/transfers", t)


async def ev_mapping(c: Ctx) -> None:
    ids = c["ids"]
    await fp.post(
        c["api"], ids["fin"], "/source-mappings", ADMIN,
        {"module": "payroll", "department_id": ids["construction"], "cost_center_id": ids["centre"], "category_id": ids["cat_a"]}, 201,
    )  # fmt: skip


def more(key_: str, amount: str) -> Callable[[dict[str, Any], dict[str, Any]], None]:
    def check(before: dict[str, Any], after: dict[str, Any]) -> None:
        assert total(after, key_) - total(before, key_) == D(amount), key_

    return check


def other_in_is(amount: str) -> Callable[[dict[str, Any], dict[str, Any]], None]:
    def check(before: dict[str, Any], after: dict[str, Any]) -> None:
        assert total(after, "other_in") == D(amount)

    return check


def debt_service_moves_not_grows(before: dict[str, Any], after: dict[str, Any]) -> None:
    """A repayment made now is the next instalment paid, not an extra one: the service is the same
    money, with the principal share that was actually paid."""

    def service(fc: dict[str, Any]) -> D:
        return total(fc, "principal") + total(fc, "interest") + total(fc, "fees")

    assert service(after) == service(before)
    assert total(after, "principal") != total(before, "principal")


def collected_grows(before: dict[str, Any], after: dict[str, Any]) -> None:
    assert total(after, "collected") > total(before, "collected")


def changed(before: dict[str, Any], after: dict[str, Any]) -> None:
    assert before["id"] != after["id"]


CASES: dict[str, tuple[Flow, Flow, Callable[[dict[str, Any], dict[str, Any]], None]]] = {
    "sales_plan_approval": (with_plan, ev_sales_plan_approval, collected_grows),
    "sales_plan_revision": (with_active_plan, ev_sales_plan_revision, changed),
    "marketing_budget_approval": (nothing, ev_budget_approval, changed),
    "budget_redistribution": (with_budget, ev_redistribution, changed),
    "customer_booking": (nothing, ev_booking, changed),
    "agreement_change": (with_plan, ev_agreement, changed),
    "construction_progress_update": (nothing, ev_progress, changed),
    "milestone_certification": (with_plan, ev_stage_certified, changed),
    "billing_demand": (with_booking, ev_invoice, more("other_in", "100000.00")),
    "customer_payment": (with_invoice, ev_payment, other_in_is("100000.00")),
    "bank_reconciliation": (with_recorded_receipt, ev_reconciliation, changed),
    "loan_disbursement": (with_facility, ev_loan_draw, more("financing_in", "5000000.00")),
    "loan_repayment": (with_drawn_facility, ev_loan_repayment, debt_service_moves_not_grows),
    "expense_approval": (nothing, ev_expense, more("operating_out", "25000.00")),
    "refund": (with_cancelled_paid, ev_refund, changed),
    "cancellation": (with_invoice, ev_cancellation, changed),
    "investment": (nothing, ev_investment, changed),
    "inter_project_transfer": (
        with_second_project,
        ev_transfer,
        more("operating_out", "500000.00"),
    ),
    "source_mapping_change": (nothing, ev_mapping, changed),
}


@pytest.mark.parametrize("name", list(CASES))
async def test_each_event_refreshes_the_forecast_by_itself(
    name: str, api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    setup, event_, check = CASES[name]
    ids = await fp.world(api, session, app_role)
    ctx: Ctx = {"api": api, "session": session, "app_role": app_role, "ids": ids, "fin": ids["fin"]}
    await setup(ctx)
    first = await run_forecast(api, session, app_role, ids)
    assert await stale(api, ids, first["id"]) is False
    assert (await worker(session, app_role))["fpna_refreshed"] == 0  # nothing moved, nothing queued
    await event_(ctx)
    assert await stale(api, ids, first["id"]) is True, name
    one = await worker(session, app_role)
    assert one["fpna_refreshed"] == 1, (name, one)
    assert one["fpna_done"] >= 1
    fresh = await newest(api, ids)
    assert fresh["id"] != first["id"]
    assert (await worker(session, app_role))["fpna_refreshed"] == 0  # and it settles
    check(first, fresh)
