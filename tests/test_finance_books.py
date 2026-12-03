"""Finance: expenses, investments, cash flow, profit and loss.

Follows docs/FINANCE_REQUIREMENTS.md section 14. The reports are checked against figures worked out by
hand. Each test runs as the superuser and as a plain role, where row level security really applies.
"""
# ruff: noqa: PT018

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fx
from tests.conftest import AppRole
from tests.finance_support import (
    ADMIN,
    PM,
    TODAY,
    VIEWER,
    account,
    add_adjustment,
    add_spend,
    booking,
    build,
    call,
    expense,
    get,
    head,
    ok,
    pay,
    post,
    raise_invoice,
)

world = fx.world
accounts = fx.accounts
api = fx.api


def D(value: Any) -> Decimal:
    return Decimal(str(value))


def keyed() -> dict[str, str]:
    return {"Idempotency-Key": uuid.uuid4().hex}


# --- expense heads and expenses ------------------------------------------------------------------------


async def test_the_system_heads_exist_and_marketing_is_not_a_head(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    heads = {h["name"]: h for h in await get(api, fin, "/expense-heads")}
    assert heads["Partner commission"]["is_system"] and heads["Customer refunds"]["is_system"]
    for name in ("Marketing", " marketing ", "MARKETING"):
        response = await call(api, "POST", fin.path("/expense-heads"), json={"name": name})
        assert response.status_code == 422, name
    await head(api, fin, "Construction")
    assert (
        await call(api, "POST", fin.path("/expense-heads"), json={"name": "Construction"})
    ).status_code == 409


async def test_a_manual_expense_cannot_use_a_head_the_system_keeps(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    heads = {h["name"]: h for h in await get(api, fin, "/expense-heads")}
    for name in ("Partner commission", "Customer refunds"):
        body = {
            "head_id": heads[name]["id"],
            "amount": "10.00",
            "expense_date": str(TODAY),
            "payee": "X",
        }
        assert (
            await call(api, "POST", fin.path("/expenses"), json=body, headers=keyed())
        ).status_code == 422


async def test_an_expense_is_a_record_voided_with_a_reason_and_left_out_of_the_total(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    h = await head(api, fin)
    keep = await expense(api, fin, h["id"], "1000.00")
    wrong = await expense(api, fin, h["id"], "9999.00")
    bad = {"action": "void", "ids": [wrong["id"]]}
    assert (await call(api, "POST", fin.path("/expenses/actions"), json=bad)).status_code == 422
    done = await post(api, fin, "/expenses/actions", {**bad, "reason": "Typed twice"})
    assert done["changed"] == 1
    again = await post(api, fin, "/expenses/actions", {**bad, "reason": "Typed twice"})
    assert again["changed"] == 0 and again["skipped_items"][0]["reason"] == "Already void."
    page = await get(api, fin, "/expenses")
    assert {e["id"] for e in page["items"]} == {
        keep["id"],
        wrong["id"],
    }  # the void one stays on record
    assert page["total_amount"] == "1000.00"
    assert [e["id"] for e in (await get(api, fin, "/expenses", voided="true"))["items"]] == [
        wrong["id"]
    ]
    assert (await get(api, fin, "/expenses", head_id=h["id"], voided="false"))[
        "total_amount"
    ] == "1000.00"


async def test_the_rules_for_creating_an_expense(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    other = await build(api, session, app_role, who=fx.BETA, code="beta")
    h = await head(api, fin)
    base = {"head_id": h["id"], "amount": "100.00", "expense_date": str(TODAY), "payee": "Acme"}

    async def status(over: dict[str, Any], key: str | None = None) -> int:
        headers = {"Idempotency-Key": key} if key else keyed()
        return (
            await call(api, "POST", fin.path("/expenses"), json={**base, **over}, headers=headers)
        ).status_code

    assert await status({"amount": "0"}) == 422
    assert await status({"amount": "-5"}) == 422
    assert await status({"amount": "100000000000.01"}) == 422
    assert await status({"expense_date": str(TODAY + timedelta(days=3))}) == 422  # future
    assert await status({"head_id": str(uuid.uuid4())}) == 404
    assert await status({"bank_account_id": str(uuid.uuid4())}) == 404
    theirs = await fx.account(api, other, "Theirs", who=fx.BETA)
    assert await status({"bank_account_id": theirs["id"]}) == 404  # another organization's account
    assert await status({"total": "1.00"}) == 422  # the client never sends a total
    assert await status({}, "spend-once-0001") == 201
    assert await status({}, "spend-once-0001") == 200  # the same key: the same entry
    assert await status({"amount": "101.00"}, "spend-once-0001") == 409
    assert (await get(api, fin, "/expenses"))["total_amount"] == "100.00"


async def test_an_expense_is_a_record_and_cannot_be_edited(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    from sqlalchemy.exc import DBAPIError, IntegrityError

    fin = await build(api, session, app_role)
    h = await head(api, fin)
    made = await expense(api, fin, h["id"], "500.00")
    with pytest.raises((DBAPIError, IntegrityError), match="cannot be edited"):
        await fx.sql(
            session,
            app_role,
            "update expenses set amount = 1 where id = :i",
            i=uuid.UUID(made["id"]),
        )
    await session.rollback()


# --- investments -----------------------------------------------------------------------------------------


async def test_investments_a_rate_is_for_loans_only_and_a_wrong_one_is_voided(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)

    async def invest(body: dict[str, Any], key: str | None = None) -> Any:
        return await call(
            api,
            "POST",
            fin.path("/investments"),
            json=body,
            headers={"Idempotency-Key": key or uuid.uuid4().hex},
        )

    base = {
        "kind": "equity",
        "source_name": "Founders",
        "amount": "1000000.00",
        "invested_on": str(TODAY),
    }
    assert (await invest({**base, "interest_rate": "9"})).status_code == 422  # equity has no rate
    assert (await invest({**base, "amount": "0"})).status_code == 422
    assert (
        await invest({**base, "invested_on": str(TODAY + timedelta(days=2))})
    ).status_code == 422
    equity = await ok(await invest(base, "invest-once-0001"), 201)
    assert (
        await invest(base, "invest-once-0001")
    ).status_code == 200  # the same key: the same entry
    loan = await ok(
        await invest(
            {
                **base,
                "kind": "loan",
                "source_name": "Bank",
                "interest_rate": "11.5",
                "amount": "400000.00",
            }
        ),
        201,
    )
    assert loan["interest_rate"] == "11.50"
    page = await get(api, fin, "/investments")
    assert page["total_amount"] == "1400000.00" and len(page["items"]) == 2
    assert (await get(api, fin, "/investments", kind="loan"))["total_amount"] == "400000.00"
    voided = await post(
        api,
        fin,
        "/investments/actions",
        {"action": "void", "ids": [equity["id"]], "reason": "Wrong amount"},
    )
    assert voided["changed"] == 1
    assert (await get(api, fin, "/investments"))["total_amount"] == "400000.00"


# --- bank accounts and completion -------------------------------------------------------------------------


async def test_bank_accounts_keep_only_the_last_four_digits(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    made = await account(api, fin, "Collections")
    assert made["account_last4"] == "1234" and "account_number" not in made
    bad = {
        "name": "Escrow",
        "bank_name": "SBI",
        "account_type": "escrow",
        "opening_date": str(TODAY),
    }
    for digits in ("123", "12345", "12ab", "1234567890123"):
        response = await call(
            api, "POST", fin.path("/bank-accounts"), json={**bad, "account_last4": digits}
        )
        assert response.status_code == 422, digits
    assert (
        await call(
            api,
            "POST",
            fin.path("/bank-accounts"),
            json={**bad, "name": "Collections", "account_last4": "9999"},
        )
    ).status_code == 409
    assert [a["name"] for a in await get(api, fin, "/bank-accounts")] == ["Collections"]


async def test_the_recorded_completion_is_one_value_per_date_and_not_in_the_future(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    body = {"as_of": str(TODAY - timedelta(days=3)), "percent_complete": "35.5"}
    assert (
        await call(api, "POST", fin.path("/completion-snapshots"), json=body)
    ).status_code == 201
    assert (
        await call(api, "POST", fin.path("/completion-snapshots"), json=body)
    ).status_code == 409
    for bad in (
        {"percent_complete": "100.01"},
        {"percent_complete": "-1"},
        {"as_of": str(TODAY + timedelta(days=1))},
    ):
        response = await call(
            api,
            "POST",
            fin.path("/completion-snapshots"),
            json={**body, "as_of": str(TODAY), **bad},
        )
        assert response.status_code == 422, bad
    assert [c["percent_complete"] for c in await get(api, fin, "/completion-snapshots")] == [
        "35.50"
    ]


async def test_books_permissions(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    h = await head(api, fin)
    body = {"head_id": h["id"], "amount": "10.00", "expense_date": str(TODAY), "payee": "X"}
    assert (
        await call(api, "POST", fin.path("/expenses"), VIEWER, json=body, headers=keyed())
    ).status_code == 403
    assert (
        await call(api, "POST", fin.path("/expenses"), PM, json=body, headers=keyed())
    ).status_code == 201
    assert (
        await call(api, "POST", fin.path("/expense-heads"), VIEWER, json={"name": "X"})
    ).status_code == 403
    assert (await call(api, "POST", fin.path("/bank-accounts"), VIEWER, json={})).status_code == 403
    assert (
        await call(api, "POST", fin.path("/completion-snapshots"), VIEWER, json={})
    ).status_code == 403
    assert (await call(api, "GET", fin.path("/expenses"), VIEWER)).status_code == 200


# --- cash flow ------------------------------------------------------------------------------------------------------


async def build_books(api: AsyncClient, session: AsyncSession, app_role: AppRole) -> fx.Fin:
    """The fixture the cash flow is checked against, worked out by hand:

    invested   1,000,000 equity + 500,000 loan                                  = 1,500,000
    inflow     payments 300,000 + 200,000, bank interest 2,500                  =   502,500
    outflow    Construction 150,000 + Admin 20,000 + bank charges 1,000
               + marketing 40,000 (from the spend log)                           =   211,000
    cash in hand  1,500,000 + 502,500 - 211,000                                  = 1,791,500
    """
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    bank = await account(api, fin)
    for kind, name, amount, days, rate in (
        ("equity", "Founders", "1000000.00", 20, None),
        ("loan", "Bank loan", "500000.00", 10, "12"),
    ):
        body = {
            "kind": kind,
            "source_name": name,
            "amount": amount,
            "invested_on": str(TODAY - timedelta(days=days)),
        }
        if rate:
            body["interest_rate"] = rate
        await ok(await call(api, "POST", fin.path("/investments"), json=body, headers=keyed()), 201)
    invoices = [await raise_invoice(api, fin, b, "100000.00", days=10) for _ in range(3)]
    await raise_invoice(api, fin, b, "80000.00", days=40)  # unpaid: expected inflow
    # one payment settles three invoices: it must be counted once, not three times
    await pay(
        api,
        fin,
        b,
        "300000.00",
        day=TODAY - timedelta(days=9),
        allocations=[{"invoice_id": i["id"], "amount": "100000.00"} for i in invoices],
    )
    await pay(api, fin, b, "200000.00", mode="upi", day=TODAY - timedelta(days=8))
    construction, admin = await head(api, fin, "Construction"), await head(api, fin, "Admin")
    await expense(
        api,
        fin,
        construction["id"],
        "150000.00",
        day=TODAY - timedelta(days=7),
        account_id=bank["id"],
    )
    await expense(api, fin, admin["id"], "20000.00", day=TODAY - timedelta(days=6))
    await add_adjustment(session, app_role, fin, bank["id"], "interest", "2500.00", 5)
    await add_adjustment(session, app_role, fin, bank["id"], "charges", "1000.00", 4)
    await add_spend(session, app_role, fin, "40000.00", 3)
    return fin


async def test_cash_flow_matches_a_hand_calculated_fixture_and_counts_everything_once(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build_books(api, session, app_role)
    window = {"from": str(TODAY - timedelta(days=30)), "to": str(TODAY + timedelta(days=60))}
    flow = await get(api, fin, "/cash-flow", **window)
    assert (flow["equity"], flow["loans"], flow["invested"]) == (
        "1000000.00",
        "500000.00",
        "1500000.00",
    )
    assert flow["inflow"] == "502500.00"  # 300,000 once, however many invoices it paid
    assert flow["outflow"] == "211000.00"
    assert flow["cash_in_hand"] == "1791500.00"
    heads = {h["head"]: h["amount"] for h in flow["outflow_by_head"]}
    assert heads == {
        "Construction": "150000.00",
        "Marketing": "40000.00",
        "Admin": "20000.00",
        "Bank charges": "1000.00",
    }
    assert sum(D(h["amount"]) for h in flow["outflow_by_head"]) == D(
        flow["outflow"]
    )  # marketing counted once
    assert sum(D(p["inflow"]) for p in flow["series"]) == D(flow["inflow"])
    # The money in by source adds up to it as well, interest and all.
    assert sum(D(s["amount"]) for s in flow["inflow_by_source"]) == D(flow["inflow"])
    assert sum(D(p["outflow"]) for p in flow["series"]) == D(flow["outflow"])
    assert flow["series"][-1]["cash_in_hand"] == flow["cash_in_hand"]
    assert sum(D(e["amount"]) for e in flow["expected_inflow"]) == Decimal(
        "80000.00"
    )  # the unpaid invoice
    quarter = await get(api, fin, "/cash-flow", granularity="quarter", **window)
    assert (
        quarter["cash_in_hand"] == flow["cash_in_hand"] and "-Q" in quarter["series"][0]["period"]
    )


async def test_cash_flow_respects_the_range_and_its_limits(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build_books(api, session, app_role)
    narrow = await get(
        api,
        fin,
        "/cash-flow",
        **{"from": str(TODAY - timedelta(days=9)), "to": str(TODAY - timedelta(days=7))},
    )
    assert narrow["inflow"] == "500000.00" and narrow["invested"] == "0.00"  # the two payments only
    for params in (
        {"from": str(TODAY), "to": str(TODAY)},
        {"from": str(TODAY), "to": str(TODAY - timedelta(days=1))},
        {"from": str(TODAY - timedelta(days=2000)), "to": str(TODAY)},
        {"granularity": "year"},
    ):
        assert (await call(api, "GET", fin.path("/cash-flow"), params=params)).status_code == 422, (
            params
        )


async def test_voided_entries_are_in_no_total(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    b = await booking(session, app_role, fin)
    p = await pay(api, fin, b, "1000.00")
    await post(
        api,
        fin,
        "/payments/actions",
        {"action": "void", "payment_id": p["id"], "reason": "Entered twice"},
    )
    h = await head(api, fin)
    e = await expense(api, fin, h["id"], "400.00")
    await post(
        api,
        fin,
        "/expenses/actions",
        {"action": "void", "ids": [e["id"]], "reason": "Entered twice"},
    )
    flow = await get(
        api,
        fin,
        "/cash-flow",
        **{"from": str(TODAY - timedelta(days=5)), "to": str(TODAY + timedelta(days=1))},
    )
    assert flow["inflow"] == "0.00" and flow["outflow"] == "0.00" and flow["cash_in_hand"] == "0.00"


# --- profit and loss ------------------------------------------------------------------------------------------------


async def test_profit_and_loss_matches_a_hand_calculated_fixture(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    """Worked out by hand (period: the last 30 days up to today):

    completion: 20% as of 60 days ago, 50% as of 10 days ago
    b1  5,000,000, booked in the period        earns 5,000,000 x 50%              = 2,500,000
    b2  3,000,000, booked 100 days ago          earns 3,000,000 x (50% - 20%)      =   900,000
    b3  2,000,000, booked 90 days ago, cancelled 5 days ago: reverses what it had
        earned before the period, 2,000,000 x 20%                                  =  -400,000
    revenue                                                                        = 3,000,000
    other income  interest 2,500 + forfeited 10,000                                =    12,500
    costs  Construction 150,000 + Admin 20,000 + bank charges 1,000 + marketing 40,000 = 211,000
           (a refund and a financing head are not costs)
    profit  3,000,000 + 12,500 - 211,000                                           = 2,801,500
    """
    fin = await build(api, session, app_role)
    bank = await account(api, fin)
    await booking(session, app_role, fin, "A-0101", price="5000000.00")
    await booking(session, app_role, fin, "A-0102", price="3000000.00", booked_days_ago=100)
    b3 = await booking(session, app_role, fin, "A-0201", price="2000000.00", booked_days_ago=90)
    for days, percent in ((60, "20"), (10, "50")):
        body = {"as_of": str(TODAY - timedelta(days=days)), "percent_complete": percent}
        await ok(await call(api, "POST", fin.path("/completion-snapshots"), json=body), 201)
    await pay(
        api, fin, b3, "50000.00", day=TODAY - timedelta(days=40)
    )  # received before the cancellation
    await fx.sql(
        session,
        app_role,
        "update bookings set status = 'cancelled', cancelled_at = now() - interval '5 days', cancel_reason = 'x' where id = :b",
        b=uuid.UUID(b3),
    )
    await post(
        api,
        fin,
        f"/bookings/{b3}/settlement",
        {"forfeited_amount": "10000.00", "reason": "Cancelled"},
        expect=201,
    )
    construction, admin = await head(api, fin, "Construction"), await head(api, fin, "Admin")
    loans = await ok(
        await call(
            api,
            "POST",
            fin.path("/expense-heads"),
            json={"name": "Loan repayment", "kind": "financing"},
        ),
        201,
    )
    await expense(api, fin, construction["id"], "150000.00", day=TODAY - timedelta(days=7))
    await expense(api, fin, admin["id"], "20000.00", day=TODAY - timedelta(days=6))
    await expense(api, fin, loans["id"], "30000.00", day=TODAY - timedelta(days=6))  # not a cost
    refund = await ok(
        await call(
            api,
            "POST",
            fin.path("/expenses"),
            json={
                "settlement_id": (await get(api, fin, f"/bookings/{b3}/settlement"))["id"],
                "amount": "40000.00",
                "expense_date": str(TODAY),
                "payee": "Buyer",
            },
            headers=keyed(),
        ),
        201,
    )
    assert refund["origin"] == "refund"  # not a cost either
    await add_adjustment(session, app_role, fin, bank["id"], "interest", "2500.00", 5)
    await add_adjustment(session, app_role, fin, bank["id"], "charges", "1000.00", 4)
    await add_spend(session, app_role, fin, "40000.00", 3)

    pl = await get(
        api,
        fin,
        "/profit-loss",
        **{"from": str(TODAY - timedelta(days=30)), "to": str(TODAY + timedelta(days=1))},
    )
    assert pl["revenue"] == "3000000.00"
    assert (pl["interest"], pl["forfeited"], pl["other_income"]) == (
        "2500.00",
        "10000.00",
        "12500.00",
    )
    costs = {c["head"]: c["amount"] for c in pl["costs"]}
    assert costs == {
        "Construction": "150000.00",
        "Marketing": "40000.00",
        "Admin": "20000.00",
        "Bank charges": "1000.00",
    }
    assert pl["total_costs"] == "211000.00" and pl["profit"] == "2801500.00"
    assert pl["completion_percent"] == "50.00"
    steps = {s["label"]: s for s in pl["waterfall"]}
    assert (
        steps["Revenue"]["amount"] == "3000000.00"
        and steps["Construction"]["amount"] == "-150000.00"
    )
    assert steps["Profit"]["kind"] == "profit" and steps["Profit"]["amount"] == "2801500.00"
    assert sum(D(s["amount"]) for s in pl["waterfall"] if s["kind"] != "profit") == D(pl["profit"])


async def test_profit_and_loss_is_zero_before_any_completion_is_recorded(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    await booking(session, app_role, fin)
    pl = await get(api, fin, "/profit-loss")
    assert pl["revenue"] == "0.00" and pl["profit"] == "0.00" and pl["completion_percent"] is None


async def test_reports_need_the_view_permission_and_are_scoped_to_the_organization(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    assert (await call(api, "GET", fin.path("/cash-flow"), fx.SALES)).status_code == 403
    assert (await call(api, "GET", fin.path("/profit-loss"), None)).status_code == 401
    assert (await call(api, "GET", fin.path("/profit-loss"), VIEWER)).status_code == 200
    await build(api, session, app_role, who=fx.BETA, code="beta")
    assert (await call(api, "GET", fin.path("/profit-loss"), fx.BETA)).status_code == 404
    assert ADMIN


async def test_the_money_in_is_shown_by_the_milestone_it_paid(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    fin = await build(api, session, app_role)
    await fx.make_plan(api, fin)
    b1 = await booking(session, app_role, fin, "A-0101", buyer="Ravi Kumar")
    b2 = await booking(session, app_role, fin, "A-0102", buyer="Sita Rao")
    for b in (b1, b2):
        stage = next(m for m in await fx.apply_plan(api, fin, b) if m["name"] == "Foundation")
        await post(
            api, fin, "/milestones/actions", {"action": "complete", "milestone_ids": [stage["id"]]}
        )
    foundation = {  # the plan also raises its "On booking" invoice, so pick the stage by name
        i["booking_id"]: i
        for i in (await get(api, fin, "/invoices"))["items"]
        if i["milestone_name"] == "Foundation"
    }
    ad_hoc = await raise_invoice(api, fin, b1, "50000.00")
    # Two buyers pay the same milestone; one pays an ad hoc invoice; one payment is not applied yet.
    await pay(api, fin, b1, "400000.00",
              allocations=[{"invoice_id": foundation[b1]["id"], "amount": "400000.00"}])  # fmt: skip
    await pay(api, fin, b2, "300000.00",
              allocations=[{"invoice_id": foundation[b2]["id"], "amount": "300000.00"}])  # fmt: skip
    await pay(api, fin, b1, "50000.00",
              allocations=[{"invoice_id": ad_hoc["id"], "amount": "50000.00"}])  # fmt: skip
    await pay(api, fin, b2, "20000.00")  # an advance, not applied to any invoice
    window = {"from": str(TODAY - timedelta(days=30)), "to": str(TODAY + timedelta(days=60))}

    flow = await get(api, fin, "/cash-flow", **window)
    sources = {s["head"]: s["amount"] for s in flow["inflow_by_source"]}
    assert sources == {
        "Foundation": "700000.00",  # both buyers, one stage
        "Other invoices": "50000.00",
        "Not yet applied to an invoice": "20000.00",
    }
    assert next(s["head"] for s in flow["inflow_by_source"]) == "Foundation"  # biggest first
    assert sum(D(s["amount"]) for s in flow["inflow_by_source"]) == D(flow["inflow"])
    assert flow["inflow"] == "770000.00"

    nothing = await get(
        api,
        fin,
        "/cash-flow",
        **{"from": str(TODAY + timedelta(days=100)), "to": str(TODAY + timedelta(days=130))},
    )
    assert nothing["inflow"] == "0.00" and nothing["inflow_by_source"] == []
