# ruff: noqa: F811 - the shared fixtures are imported, then used by name
"""Treasury, cash, forecasts, insights, approvals, close and exports through the API (F10 to F23)."""

import uuid
from datetime import date, timedelta
from decimal import Decimal as D
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.forecast.service import process_pending
from tests import finance_support as fs
from tests import fpna_support as fp
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, PM, VIEWER, call, key
from tests.test_collections_api import proof

TODAY = fp.TODAY
MONTH0 = date(TODAY.year, TODAY.month, 1)


def nxt(n: int) -> date:
    k = MONTH0.year * 12 + MONTH0.month - 1 + n
    return date(k // 12, k % 12 + 1, 10)


async def cash(
    session: AsyncSession,
    app_role: AppRole,
    ids: dict[str, Any],
    key_: str,
    direction: str,
    amount: str,
    day: date,
    *,
    hint: str = "booking",
    klass: str = "operating",
    stage: str = "invoiced",
) -> uuid.UUID:
    fin = ids["fin"]
    cid = uuid.uuid4()
    src = {
        "module": "sales",
        "entity_type": "manual",
        "entity_id": str(uuid.uuid4()),
        "project_id": fin.project,
        "version": 1,
        "reference": key_,
        "hint": hint,
    }
    import json

    await fp.sql(
        session,
        app_role,
        "insert into fpna_cash (id, organization_id, project_id, obligation_key, source, direction, class, stage, amount, remaining, due_on, forecast_on, digest) values (:i, :o, :p, :k, cast(:s as jsonb), :d, :c, :st, :a, :a, :due, :due, 'x')",
        i=cid,
        o=fin.org,
        p=fin.project,
        k=f"assumption:{key_}",
        s=json.dumps(src),
        d=direction,
        c=klass,
        st=stage,
        a=D(amount),
        due=day,
    )
    return cid


async def run_forecast(
    api: AsyncClient, session: AsyncSession, app_role: AppRole, ids: dict[str, Any], **over: Any
) -> dict[str, Any]:
    fin = ids["fin"]
    body = {
        "scope": "project",
        "as_of": str(TODAY),
        "start": str(MONTH0),
        "months": 3,
        "grain": "month",
        "opening_source_id": ids["account"],
        "reserve": "0.00",
        "include_financing": True,
        **over,
    }
    job = await fp.post(api, fin, "/forecasts/run", ADMIN, body, 202)
    async with inv.tamper(session, app_role):
        await process_pending(session)
    done = await fp.get(api, fin, f"/jobs/{job['id']}", ADMIN)
    assert done["state"] == "succeeded", done
    return dict(await fp.get(api, fin, f"/forecasts/{done['result_id']}", ADMIN))


async def test_f14_closing_balance_with_and_without_new_borrowing_and_f15_missing_feeds(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    await cash(session, app_role, ids, "collect", "in", "10000000.00", nxt(1))
    await cash(session, app_role, ids, "other", "in", "500000.00", nxt(1), hint="other_receipts")
    await cash(
        session,
        app_role,
        ids,
        "loan-in",
        "in",
        "5000000.00",
        nxt(1),
        hint="financing_in",
        klass="financing",
    )
    await cash(session, app_role, ids, "spend", "out", "12000000.00", nxt(1), hint="contractor")
    fc = await run_forecast(api, session, app_role, ids)
    assert fc["complete"] is True
    assert [p["start"] for p in fc["periods"]][:2] == [str(MONTH0), str(nxt(1).replace(day=1))]
    last = fc["periods"][-1]
    assert D(last["closing"]) == D("5000000.00") + D("10000000.00") + D("500000.00") + D(
        "5000000.00"
    ) - D("12000000.00")  # 85 lakh
    assert (
        fc["periods"][1]["opening"] == fc["periods"][0]["closing"]
    )  # each period opens where the last closed
    without = await run_forecast(api, session, app_role, ids, include_financing=False)
    assert D(without["periods"][-1]["closing"]) == D("3500000.00")  # 35 lakh: new funding removed
    # The same run asked again is the same snapshot; nothing was duplicated.
    again = await run_forecast(api, session, app_role, ids)
    assert again["id"] == fc["id"]
    # F15: employees on the project but no payroll data makes the run incomplete, with no false balance.
    emp = uuid.uuid4()
    await fp.sql(
        session,
        app_role,
        "insert into employees (id, organization_id, employee_code, full_name, joined_on) values (:e, :o, 'E1', 'E1', :d)",
        e=emp,
        o=fin.org,
        d=TODAY - timedelta(days=300),
    )
    await fp.sql(
        session,
        app_role,
        "insert into employee_projects (organization_id, employee_id, project_id) values (:o, :e, :p)",
        o=fin.org,
        e=emp,
        p=fin.project,
    )
    bad = await run_forecast(api, session, app_role, ids)
    assert bad["complete"] is False
    assert any(c["source"] == "payroll" and c["status"] == "missing" for c in bad["coverage"])
    assert all(p["closing"] is None and p["available"] is None for p in bad["periods"])
    assert D(bad["periods"][1]["collected"]) == D("10000000.00")  # known subtotals stay visible
    assert any(
        c["source"] == "procurement" and c["status"] == "unavailable" for c in bad["coverage"]
    )


async def test_f16_a_delayed_collection_scenario_shifts_only_the_expected_receipt(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    await cash(session, app_role, ids, "late", "in", "1000000.00", nxt(1))
    base = await run_forecast(api, session, app_role, ids)
    scenario = await fp.post(
        api,
        fin,
        "/scenarios",
        ADMIN,
        {
            "name": "Late collections",
            "base_forecast_id": base["id"],
            "collection_delay_days": 45,
            "payable_delay_days": 0,
            "sales_factor": "1.00",
            "cost_factor": "1.00",
            "include_financing": True,
            "financing_draws": [],
        },
        201,
    )
    alt = await run_forecast(api, session, app_role, ids, months=4, scenario_id=scenario["id"])
    moved = [i for i, p in enumerate(alt["periods"]) if D(p["collected"]) > 0]
    assert moved == [2]  # the receipt moved from next month to the month after
    again = await fp.get(api, fin, f"/forecasts/{base['id']}")
    assert [D(p["collected"]) for p in again["periods"]][1] == D(
        "1000000.00"
    )  # the base is untouched
    assert (await fp.get(api, fin, "/scenarios"))["items"][0]["id"] == scenario["id"]
    listed = await fp.get(
        api, fin, "/forecasts", VIEWER, scope="project", scenario_id=scenario["id"]
    )
    assert [f["id"] for f in listed["items"]] == [alt["id"]]
    entries = await fp.get(
        api,
        fin,
        f"/forecasts/{alt['id']}/entries",
        VIEWER,
        start=str(MONTH0),
        end=str(nxt(5)),
        direction="in",
    )
    assert entries["items"]


async def test_f11_f12_a_sanction_is_not_cash_and_schedules_conserve_principal(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    sim = await fp.post(
        api,
        fin,
        "/facilities/simulate",
        VIEWER,
        {"terms": terms(ids, sanctioned="120000.00", rate="0.000000", term=12), "draws": []},
    )
    assert sim["basis"] == "indicative"
    assert [r["principal"] for r in sim["rows"]] == ["10000.00"] * 12
    assert sim["rows"][-1]["closing"] == "0.00"
    cap = await fp.post(
        api,
        fin,
        "/facilities/simulate",
        VIEWER,
        {
            "terms": terms(
                ids,
                sanctioned="100000.00",
                rate="0.120000",
                term=6,
                moratorium=2,
                treatment="capitalize",
            ),
            "draws": [{"amount": "60000.00", "on": str(TODAY)}],
        },
    )
    assert cap["rows"][0]["capitalized"] != "0.00"
    assert cap["rows"][0]["interest"] == "0.00"
    assert D(cap["total_principal"]) == D(cap["rows"][2]["opening"])
    fac = await fp.post(
        api,
        fin,
        "/facilities",
        ADMIN,
        terms(ids, sanctioned="50000000.00", rate="0.100000", term=60),
        201,
    )
    assert (fac["status"], fac["undrawn"], fac["drawn"]) == ("draft", "50000000.00", "0.00")
    dup = await call(
        api,
        "POST",
        fp.path(fin, "/facilities"),
        ADMIN,
        json={
            **terms(ids, sanctioned="1.00", rate="0.100000", term=12),
            "reference": fac["terms"]["reference"],
        },
        headers=key(),
    )
    assert dup.status_code == 409
    fac = await fp.decide(api, ids, "/facilities", fac, ("submit", "approve", "activate"))
    assert fac["status"] == "active"
    sched = await fp.get(api, fin, f"/facilities/{fac['id']}/schedule", VIEWER, as_of=str(TODAY))
    assert sched["basis"] == "contractual"
    assert D(sched["total_principal"]) == D("50000000.00")
    evidence = await proof(api, session, app_role, fin, "settlement_evidence")

    def event(**o: Any) -> dict[str, Any]:
        return {
            "expected_version": fac["version"],
            "kind": "draw",
            "on": str(TODAY),
            "principal": "20000000.00",
            "interest": "0.00",
            "fees": "0.00",
            "reference": "UTR-DRAW-1",
            "evidence_id": evidence,
            "reason": "First draw",
            **o,
        }

    too_much = await call(
        api,
        "POST",
        fp.path(fin, f"/facilities/{fac['id']}/events"),
        ADMIN,
        json=event(principal="60000000.00"),
        headers=key(),
    )
    assert too_much.status_code == 409
    assert too_much.json()["error"]["code"] == "over_allocated"
    ev = await fp.post(api, fin, f"/facilities/{fac['id']}/events", ADMIN, event(), 201)
    assert fp  # recorded, not yet money
    assert (await fp.get(api, fin, f"/facilities/{fac['id']}"))["drawn"] == "0.00"
    ev = await fp.decide(api, ids, "/debt-events", ev)
    assert ev["status"] == "approved"
    assert ev["cash_id"]
    got = await fp.get(api, fin, f"/facilities/{fac['id']}", VIEWER)
    assert (got["drawn"], got["undrawn"], got["principal_outstanding"]) == (
        "20000000.00",
        "30000000.00",
        "20000000.00",
    )
    ov = await fp.get(
        api,
        fin,
        "/overview",
        VIEWER,
        start=str(MONTH0),
        end=str(MONTH0.replace(day=28)),
        scope="project",
        as_of=str(TODAY),
    )
    assert ov["financing_received"] == "20000000.00"
    assert ov["recognized_revenue"] is None  # a draw is not revenue
    # F11: ₹50 lakh opening + ₹1 crore collection + the ₹2 crore draw = ₹3.5 crore before expenses;
    # the sanction left ₹3 crore undrawn and ₹2 crore outstanding, and none of it is revenue
    await cash(session, app_role, ids, "collection", "in", "10000000.00", nxt(1), hint="booking")
    fc = await run_forecast(api, session, app_role, ids, months=3)
    collected = sum((D(p["collected"]) for p in fc["periods"]), D(0))
    drawn = sum((D(p["financing_in"]) for p in fc["periods"]), D(0))
    assert (D(fc["periods"][0]["opening"]), collected, drawn) == (
        D("5000000.00"), D("10000000.00"), D("20000000.00"),
    )  # fmt: skip
    assert D(fc["periods"][0]["opening"]) + collected + drawn == D("35000000.00")  # before expenses
    # what lowers the closing balance below that is the facility's own scheduled repayments, nothing else
    paid = sum(
        (
            D(p["principal"])
            + D(p["interest"])
            + D(p["fees"])
            + D(p["operating_out"])
            + D(p["investing_out"])
            for p in fc["periods"]
        ),
        D(0),
    )
    assert D(fc["periods"][-1]["closing"]) == D("35000000.00") - paid


def terms(
    ids: dict[str, Any],
    *,
    sanctioned: str,
    rate: str,
    term: int,
    moratorium: int = 0,
    treatment: str = "pay",
) -> dict[str, Any]:
    return {
        "lender_id": ids["lender"],
        "reference": f"FAC-{uuid.uuid4().hex[:6]}" if sanctioned != "1.00" else "FAC-DUP",
        "purpose": "Construction finance",
        "sanctioned": sanctioned,
        "currency": "INR",
        "annual_rate": rate,
        "term_months": term,
        "first_due": str(TODAY + timedelta(days=30)),
        "method": "emi",
        "moratorium_months": moratorium,
        "interest_treatment": treatment,
        "fees": "0.00",
    }


async def test_f13_a_bank_row_is_matched_once_split_and_reversed(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    a = await cash(session, app_role, ids, "pay-a", "out", "30000.00", TODAY, hint="contractor")
    b = await cash(session, app_role, ids, "pay-b", "out", "20000.00", TODAY, hint="contractor")
    stmt, line = uuid.uuid4(), uuid.uuid4()
    await fp.sql(
        session,
        app_role,
        "insert into bank_statements (id, organization_id, bank_account_id, period_start, period_end, file_name, sha256, line_count) values (:s, :o, :a, :d, :d, 'x.csv', 'h', 1)",
        s=stmt,
        o=fin.org,
        a=ids["account"],
        d=TODAY,
    )
    await fp.sql(
        session,
        app_role,
        "insert into bank_statement_lines (id, organization_id, bank_account_id, statement_id, txn_date, description, line_hash, debit, credit, reference) values (:l, :o, :a, :s, :d, 'Vendor payment', 'lh', 50000, 0, 'UTR1234567')",
        l=line,
        o=fin.org,
        a=ids["account"],
        s=stmt,
        d=TODAY,
    )
    rows = await fp.get(
        api, fin, "/bank-rows", VIEWER, start=str(TODAY), end=str(TODAY), account_id=ids["account"]
    )
    row = rows["items"][0]
    assert (row["amount"], row["direction"], row["unmatched"]) == ("50000.00", "out", "50000.00")
    assert row["masked_reference"].endswith("4567")
    assert "UTR1234" not in str(row)
    entries = await fp.get(
        api,
        fin,
        "/cash",
        VIEWER,
        start=str(TODAY),
        end=str(TODAY),
        scope="project",
        direction="out",
    )
    versions = {e["id"]: 1 for e in entries["items"]}
    assert {str(a), str(b)} <= set(versions)
    match = {
        "bank_row_id": row["id"],
        "bank_version": row["version"],
        "reason": "Vendor payment split",
        "allocations": [
            {"cash_id": str(a), "version": 1, "amount": "30000.00"},
            {"cash_id": str(b), "version": 1, "amount": "20000.00"},
        ],
    }
    over = {
        **match,
        "allocations": [
            {"cash_id": str(a), "version": 1, "amount": "30000.00"},
            {"cash_id": str(b), "version": 1, "amount": "30000.00"},
        ],
    }
    assert (
        await call(api, "POST", fp.path(fin, "/matches"), ADMIN, json=over, headers=key())
    ).status_code == 409
    m = await fp.post(api, fin, "/matches", ADMIN, match, 201)
    m = await fp.decide(api, ids, "/matches", m)
    assert m["status"] == "approved"
    after = (
        await fp.get(
            api,
            fin,
            "/bank-rows",
            VIEWER,
            start=str(TODAY),
            end=str(TODAY),
            account_id=ids["account"],
        )
    )["items"][0]
    assert after["unmatched"] == "0.00"
    cleared = await fp.get(api, fin, f"/cash/{a}", VIEWER)
    assert (cleared["stage"], cleared["remaining"]) == ("cleared", "0.00")
    replay = await call(
        api,
        "POST",
        fp.path(fin, f"/matches/{m['id']}/actions"),
        PM,
        json={
            "expected_version": m["version"],
            "action": "approve",
            "reason": "again",
            "approval_id": m["approval_id"],
        },
        headers=key(),
    )
    assert replay.status_code == 409
    async with inv.tamper(session, app_role):
        events = await session.scalar(
            text(
                "select count(*) from crm_domain_events_outbox where event_type = 'fpna.cash.cleared' and entity_id = :m"
            ),
            {"m": m["id"]},
        )
    assert events == 1  # one settlement event for the newly cleared amount
    rev = await fp.post(
        api,
        fin,
        "/matches",
        ADMIN,
        {
            **match,
            "bank_version": after["version"],
            "reason": "Wrong payee",
            "reversal_of": m["id"],
            "allocations": [
                {"cash_id": str(a), "version": cleared["id"] and 2, "amount": "30000.00"},
                {"cash_id": str(b), "version": 2, "amount": "20000.00"},
            ],
        },
        201,
    )
    rev = await fp.decide(api, ids, "/matches", rev)
    restored = (
        await fp.get(
            api,
            fin,
            "/bank-rows",
            VIEWER,
            start=str(TODAY),
            end=str(TODAY),
            account_id=ids["account"],
        )
    )["items"][0]
    assert restored["unmatched"] == "50000.00"
    audit = await fp.get(
        api, fin, "/audit", ADMIN, start=str(TODAY), end=str(TODAY), subject_id=m["id"]
    )
    assert {x["action"] for x in audit["items"]} >= {"proposed", "submit", "approved"}


async def test_a_confirmed_match_is_also_the_reconciliation_screens_match_and_never_clears_twice(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    booking = await fs.booking(session, app_role, fin, "A-0101", price="5000000.00")
    await fs.raise_invoice(api, fin, booking, "200000.00", days=10)
    paid = await fs.pay(
        api, fin, booking, "120000.00", auto_allocate=True, bank_account_id=ids["account"]
    )
    stmt, line = uuid.uuid4(), uuid.uuid4()
    await fp.sql(
        session,
        app_role,
        "insert into bank_statements (id, organization_id, bank_account_id, period_start, period_end, file_name, sha256, line_count) values (:s, :o, :a, :d, :d, 'x.csv', 'h', 1)",
        s=stmt,
        o=fin.org,
        a=ids["account"],
        d=TODAY,
    )
    await fp.sql(
        session,
        app_role,
        "insert into bank_statement_lines (id, organization_id, bank_account_id, statement_id, txn_date, description, line_hash, debit, credit, reference) values (:l, :o, :a, :s, :d, 'Receipt', 'lh', 0, 120000, 'UTR9990001')",
        l=line,
        o=fin.org,
        a=ids["account"],
        s=stmt,
        d=TODAY,
    )
    entries = await fp.get(
        api,
        fin,
        "/cash",
        VIEWER,
        start=str(TODAY - timedelta(days=30)),
        end=str(TODAY + timedelta(days=90)),
        scope="project",
        direction="in",
    )
    mine = [
        e
        for e in entries["items"]
        if e["source"]["entity_type"] == "payment" and e["source"]["entity_id"] == paid["id"]
    ]
    assert mine
    async with inv.tamper(session, app_role):
        rows = (
            await session.execute(
                text("select id, version from fpna_cash where id = any(:i)"),
                {"i": [uuid.UUID(e["id"]) for e in mine]},
            )
        ).all()
    parts = [
        {
            "cash_id": str(r.id),
            "version": r.version,
            "amount": next(e["remaining"] for e in mine if e["id"] == str(r.id)),
        }
        for r in rows
    ]
    assert sum(D(p["amount"]) for p in parts) == D("120000.00")
    row = (
        await fp.get(
            api,
            fin,
            "/bank-rows",
            VIEWER,
            start=str(TODAY),
            end=str(TODAY),
            account_id=ids["account"],
        )
    )["items"][0]
    match = await fp.post(
        api,
        fin,
        "/matches",
        ADMIN,
        {
            "bank_row_id": row["id"],
            "bank_version": row["version"],
            "reason": "Customer receipt",
            "allocations": parts,
        },
        201,
    )
    match = await fp.decide(api, ids, "/matches", match)
    assert match["status"] == "approved"
    async with inv.tamper(session, app_role):
        legacy = (
            await session.execute(
                text("select kind, status from reconciliation_matches where bank_line_id = :l"),
                {"l": line},
            )
        ).all()
    assert [tuple(r) for r in legacy] == [
        ("payment", "confirmed")
    ]  # the reconciliation screen sees it too
    after = (
        await fp.get(
            api,
            fin,
            "/bank-rows",
            VIEWER,
            start=str(TODAY),
            end=str(TODAY),
            account_id=ids["account"],
        )
    )["items"][0]
    assert after["unmatched"] == "0.00"
    again = await call(
        api,
        "POST",
        fp.path(fin, "/matches"),
        ADMIN,
        json={
            "bank_row_id": row["id"],
            "bank_version": after["version"],
            "reason": "Twice",
            "allocations": parts,
        },
        headers=key(),
    )
    assert again.status_code in (409, 404)  # never cleared twice
    rev_parts = [{**p, "version": p["version"] + 1} for p in parts]
    async with inv.tamper(session, app_role):
        versions = {
            r.id: r.version
            for r in (
                await session.execute(
                    text("select id, version from fpna_cash where id = any(:i)"),
                    {"i": [uuid.UUID(p["cash_id"]) for p in parts]},
                )
            ).all()
        }
    rev_parts = [{**p, "version": versions[uuid.UUID(p["cash_id"])]} for p in parts]
    rev = await fp.post(
        api,
        fin,
        "/matches",
        ADMIN,
        {
            "bank_row_id": row["id"],
            "bank_version": after["version"],
            "reason": "Wrong receipt",
            "reversal_of": match["id"],
            "allocations": rev_parts,
        },
        201,
    )
    await fp.decide(api, ids, "/matches", rev)
    async with inv.tamper(session, app_role):
        legacy = (
            await session.execute(
                text("select status from reconciliation_matches where bank_line_id = :l"),
                {"l": line},
            )
        ).all()
    assert [r.status for r in legacy] == ["rejected"]
    restored = (
        await fp.get(
            api,
            fin,
            "/bank-rows",
            VIEWER,
            start=str(TODAY),
            end=str(TODAY),
            account_id=ids["account"],
        )
    )["items"][0]
    assert restored["unmatched"] == "120000.00"


async def test_a_line_the_reconciliation_screen_matched_cannot_be_matched_again_here(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    ids = await fp.world(api, session, app_role)
    fin = ids["fin"]
    cid = await cash(session, app_role, ids, "pay-x", "out", "40000.00", TODAY, hint="contractor")
    head = uuid.uuid4()
    await fp.sql(
        session,
        app_role,
        "insert into expense_heads (id, organization_id, name, kind) values (:h, :o, 'Site', 'operating')",
        h=head,
        o=fin.org,
    )
    exp, stmt, line = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await fp.sql(
        session,
        app_role,
        "insert into expenses (id, organization_id, project_id, head_id, amount, expense_date, payee, origin, reference, bank_account_id) values (:e, :o, :p, :h, 40000, :d, 'Vendor', 'manual', 'R1', :a)",
        e=exp,
        o=fin.org,
        p=fin.project,
        h=head,
        d=TODAY,
        a=ids["account"],
    )
    await fp.sql(
        session,
        app_role,
        "insert into bank_statements (id, organization_id, bank_account_id, period_start, period_end, file_name, sha256, line_count) values (:s, :o, :a, :d, :d, 'x.csv', 'h', 1)",
        s=stmt,
        o=fin.org,
        a=ids["account"],
        d=TODAY,
    )
    await fp.sql(
        session,
        app_role,
        "insert into bank_statement_lines (id, organization_id, bank_account_id, statement_id, txn_date, description, line_hash, debit, credit, reference) values (:l, :o, :a, :s, :d, 'Vendor', 'lh', 40000, 0, 'UTR5550001')",
        l=line,
        o=fin.org,
        a=ids["account"],
        s=stmt,
        d=TODAY,
    )
    await fp.sql(
        session,
        app_role,
        "insert into reconciliation_matches (organization_id, bank_line_id, kind, expense_id, status, decided_at) values (:o, :l, 'expense', :e, 'confirmed', now())",
        o=fin.org,
        l=line,
        e=exp,
    )
    row = (
        await fp.get(
            api,
            fin,
            "/bank-rows",
            VIEWER,
            start=str(TODAY),
            end=str(TODAY),
            account_id=ids["account"],
        )
    )["items"][0]
    assert row["unmatched"] == "0.00"  # the reconciliation screen already cleared it
    refused = await call(
        api,
        "POST",
        fp.path(fin, "/matches"),
        ADMIN,
        json={
            "bank_row_id": row["id"],
            "bank_version": row["version"],
            "reason": "Again",
            "allocations": [{"cash_id": str(cid), "version": 1, "amount": "40000.00"}],
        },
        headers=key(),
    )
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "over_allocated"
