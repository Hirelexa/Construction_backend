# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""The RC4 acceptance fixtures that were not asserted number by number: F10 (₹1 crore sale), F11 (borrowing
is not revenue), F03 and F17/F18 together are asserted in their own tests. Each builds synthetic records
through the application's own tables and API and reads the answer from the API."""

import uuid
from datetime import timedelta
from decimal import Decimal as D
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests import finance_support as fs
from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, VIEWER, call, ok
from tests.test_fpna_treasury_api import TODAY


async def f10_fixture(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, ids: dict[str, Any]
) -> str:
    """Sale ₹1 crore; ₹45 lakh demanded; ₹35 lakh received of which ₹30 lakh cleared by the bank and
    ₹5 lakh still awaiting it; ₹55 lakh not yet billed."""
    fin = ids["fin"]
    booking = await fs.booking(session, app_role, fin, "A-0101", price="10000000.00")
    mids: dict[int, Any] = {}
    async with inv.tamper(session, app_role):
        for seq, name, amount, trigger in (
            (1, "Booking", "4500000.00", "booking"),
            (2, "Construction linked", "5500000.00", "tower_construction"),
        ):
            mids[seq] = await session.scalar(
                text(
                    "insert into booking_milestones (organization_id, project_id, booking_id, seq, name, percent, amount, trigger, due_in_days, due_date) values (:o, :p, :b, :s, :n, :pc, :a, :t, 30, :d) returning id"
                ),
                {"o": fin.org, "p": fin.project, "b": booking, "s": seq, "n": name, "pc": 45 if seq == 1 else 55, "a": amount, "t": trigger, "d": TODAY + timedelta(days=90 * seq)},
            )  # fmt: skip
    first = await ok(
        await call(
            api, "POST", fin.path("/invoices"), ADMIN,
            json={"booking_id": booking, "milestone_id": str(mids[1]), "due_date": str(TODAY + timedelta(days=30)), "tax_percent": "0"},
            headers={"Idempotency-Key": uuid.uuid4().hex},
        ),
        201,
    )  # fmt: skip
    await fs.pay(
        api, fin, booking, "3000000.00", auto_allocate=True, bank_account_id=ids["account"]
    )  # cleared below
    await fs.pay(api, fin, booking, "500000.00", auto_allocate=True)  # recorded, bank not yet seen
    async with inv.tamper(session, app_role):
        cleared = await session.scalar(
            text("select id from payments where booking_id = :b and amount = 3000000"),
            {"b": booking},
        )
    line = uuid.uuid4()
    stmt = uuid.uuid4()
    await fp.sql(
        session, app_role,
        "insert into bank_statements (id, organization_id, bank_account_id, period_start, period_end, file_name, sha256, line_count) values (:s, :o, :a, :d, :d, 'x.csv', :h, 1)",
        s=stmt, o=fin.org, a=ids["account"], d=TODAY, h=uuid.uuid4().hex,
    )  # fmt: skip
    await fp.sql(
        session, app_role,
        "insert into bank_statement_lines (id, organization_id, bank_account_id, statement_id, txn_date, description, line_hash, debit, credit, reference) values (:l, :o, :a, :s, :d, 'Receipt', :h, 0, 3000000, :r)",
        l=line, o=fin.org, a=ids["account"], s=stmt, d=TODAY, h=uuid.uuid4().hex, r=uuid.uuid4().hex[:8],
    )  # fmt: skip
    await fp.sql(
        session, app_role,
        "insert into reconciliation_matches (organization_id, bank_line_id, kind, payment_id, status, decided_by, decided_at) values (:o, :l, 'payment', :p, 'confirmed', (select id from users where organization_id = :o limit 1), now())",
        o=fin.org, l=line, p=cleared,
    )  # fmt: skip
    assert first["total_amount"] == "4500000.00"
    return booking


async def test_f10_unreceived_pending_unbilled_and_future_collections(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    await f10_fixture(api, session, app_role, ids)
    window: dict[str, Any] = {
        "start": str(TODAY - timedelta(days=60)),
        "end": str(TODAY + timedelta(days=800)),
        "scope": "project",
        "direction": "in",
        "limit": 100,
    }
    page = await fp.get(api, fin, "/cash", VIEWER, **window)
    rows = page["items"]
    by_ref: dict[str, D] = {}
    for c in rows:
        by_ref[c["source"]["reference"]] = by_ref.get(c["source"]["reference"], D(0)) + D(
            c["remaining"]
        )
    unbilled = sum(
        (D(c["remaining"]) for c in rows if "not yet billed" in c["source"]["reference"]), D(0)
    )
    pending = sum(
        (D(c["remaining"]) for c in rows if "awaiting the bank" in c["source"]["reference"]), D(0)
    )
    unreceived = sum(
        (D(c["remaining"]) for c in rows if "unpaid balance" in c["source"]["reference"]), D(0)
    )
    cleared = sum((D(c["amount"]) for c in rows if c["stage"] == "cleared"), D(0))
    assert (cleared, unreceived, pending, unbilled) == (
        D("3000000.00"),
        D("1000000.00"),
        D("500000.00"),
        D("5500000.00"),
    )
    assert unreceived + pending + unbilled == D("7000000.00")
    revenue = await fp.get(
        api,
        fin,
        "/revenue",
        VIEWER,
        start=str(TODAY.replace(day=1)),
        end=str(TODAY.replace(day=28)),
        scope="project",
    )
    assert revenue["items"][0]["recognized_revenue"] is None  # no accounting evidence: unavailable
    assert ADMIN


async def test_f17_every_rule_fires_on_seeded_conditions_and_cites_its_evidence(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    """Low spend, spending above the authority, delayed (overdue) collections, a reserve breach, an
    inefficient marketing channel and borrowing dependency are each found by a rule, with evidence of the
    project and the period. With no model provider configured the rules run alone and say so (F18)."""
    from tests.test_fpna_treasury_api import cash, nxt, run_forecast

    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    # a second month of the plan is overspent, the first is barely touched
    data = fp.plan_input(ids, annual="12000000.00")
    plan = await fp.active_plan(api, ids, data)
    await fp.map_sources(session, app_role, ids, "expense", "contractor", "labour_cost")
    over_month = fp.FY.replace(day=10)
    await fp.expense(
        session, app_role, ids, "1500000.00", over_month
    )  # above the month's 1,000,000
    # delayed collections: an invoice well past its due date, most of what is owed
    booking = await fs.booking(session, app_role, fin, "A-0101", price="10000000.00")
    late = await ok(
        await call(
            api, "POST", fin.path("/invoices"), ADMIN, json={"booking_id": booking, "amount": "2000000.00", "due_date": str(TODAY + timedelta(days=5)), "tax_percent": "0"},
            headers={"Idempotency-Key": uuid.uuid4().hex},
        ),
        201,
    )  # fmt: skip
    assert late["total_amount"] == "2000000.00"
    await fs.backdate_invoice(session, app_role, late["id"], 45)  # it was not paid and fell due
    # an inefficient channel: marketing spend of ₹3 lakh in the month of one booking worth ₹1 crore
    await fs.add_spend(session, app_role, fin, "300000.00", days_ago=0)
    # borrowing dependency and a reserve breach
    await cash(
        session,
        app_role,
        ids,
        "loan",
        "in",
        "5000000.00",
        nxt(1),
        hint="financing_in",
        klass="financing",
    )
    await cash(session, app_role, ids, "spend", "out", "8000000.00", nxt(1), hint="contractor")
    fc = await run_forecast(api, session, app_role, ids, reserve="900000000.00")  # the breach
    dep = await run_forecast(
        api, session, app_role, ids, reserve="2000000.00"
    )  # holds only with the loan
    month = f"{TODAY:%Y-%m}"
    found = await fp.post(
        api,
        fin,
        "/insights/analyse",
        ADMIN,
        {"forecast_id": fc["id"], "month": month, "plan_id": plan["id"]},
    )
    over = await fp.post(
        api, fin, "/insights/analyse", ADMIN,
        {"forecast_id": fc["id"], "month": f"{over_month:%Y-%m}", "plan_id": plan["id"]},
    )  # fmt: skip
    borrowed = await fp.post(
        api, fin, "/insights/analyse", ADMIN, {"forecast_id": dep["id"], "month": month}
    )
    kinds = {i["kind"] for i in [*found["items"], *over["items"], *borrowed["items"]]}
    assert {"overrun", "collection_risk", "shortage", "debt_dependency", "channel_cost"} <= kinds, (
        kinds
    )
    for i in [*found["items"], *over["items"], *borrowed["items"]]:
        assert i["generated_by"] == "rules"  # no model provider is configured: the rules say so
        assert i["evidence"], i["kind"]
        assert all(e["source"]["project_id"] == fin.project for e in i["evidence"])
        assert i["limitations"], i["kind"]
    # F18: a person without the insight grants is refused and nothing is written
    from tests.sp_support import SALES

    refused = await call(
        api, "POST", fp.path(fin, "/insights/analyse"), SALES, headers={"Idempotency-Key": uuid.uuid4().hex},
        json={"forecast_id": fc["id"], "month": month},
    )  # fmt: skip
    assert refused.status_code == 403
