# ruff: noqa: ASYNC240 - a local seeding script: fixed SQL, printed output
"""The F03, F11 and F17 acceptance projects, in a LOCAL database (synthetic, not a production integration).

    DATABASE_URL=postgresql+asyncpg://.../bonsai_demo ENVIRONMENT=local \\
      uv run python -m scripts.seed_fpna_fixtures_demo --credentials-file /private/tmp/claude-501/demo_credentials.json \\
      --out ../Implementation_References/RC4_runtime/f03-f11-f17-synthetic.json

Idempotent: each fixture has a fixed project code (``f03-acc``, ``f11-acc``, ``f17-acc``, ``f17nb-acc``).
A run finds a fixture an earlier run made and only reads its figures back; a fixture that is half made
(an interrupted run) is reported and left alone. Nothing is deleted and no other project is touched.

F03 ("F03 Budget Acceptance (synthetic)"): a Marketing budget of Rs 1,20,00,000 a year (Rs 10,00,000 a
month) on four independent lines, for the fiscal year containing today. All on line MK1, in April of
that year: a Rs 6,00,000 paid expense (10 April), a separate Rs 1,00,000 approved contractor bill not
yet paid (period 1-28 April, due 28 April), a Rs 1,00,000 labour-cost commitment not yet billed
(April muster roll) -> consumed 7 (6 paid + 1 unpaid bill), committed 1, cleared 6, transferable 2
lakh, the same whether asked for April alone, for the year or up to today.
F11 ("F11 Treasury Acceptance (synthetic)"): Rs 50 lakh opening, a Rs 5 crore facility sanctioned and
activated through the approval flow, a Rs 2 crore draw with evidence (financing, never revenue), a
Rs 1 crore cleared customer receipt -> Rs 3.5 crore before expenses, Rs 2 crore outstanding, Rs 3 crore
undrawn; the forecast version shows the scheduled interest and repayments as financing outflows.
F17 ("F17 Insight Acceptance (synthetic)"): the six insight rules each find their condition; a second
project ("F17 No Bookings (synthetic)") has marketing spend and no booking, and gets no cost per booking.

Expense, contractor bill, labour cost, customer receipt, marketing spend, booking and overdue invoice
rows are **isolated synthetic fixture rows** (their record APIs belong to other modules); no
procurement integration is claimed. Every figure is read back through the API and the script refuses
to write the ids file if any differs. Refuses outside local/test.
"""

import argparse
import asyncio
import io
import json
import uuid
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import create_engine, create_session_factory
from scripts import fixture_build as fb
from scripts.fixture_build import FY, FY_LABEL, PDF, TODAY, FixtureError, month_start
from scripts.fixture_runtime import HttpRuntime, Refused, Runtime
from scripts.seed_planning_demo import ORG, guard

F03_CODE, F03_NAME = "f03-acc", "F03 Budget Acceptance (synthetic)"
F11_CODE, F11_NAME = "f11-acc", "F11 Treasury Acceptance (synthetic)"
F17_CODE, F17_NAME = "f17-acc", "F17 Insight Acceptance (synthetic)"
F17NB_CODE, F17NB_NAME = "f17nb-acc", "F17 No Bookings (synthetic)"
F03_PLAN, F17_PLAN = "Marketing FY budget (F03, synthetic)", "Marketing FY budget (F17, synthetic)"
APRIL_END = FY.replace(day=30)
FY_END = date(FY.year + 1, 3, 31)

# ------------------------------------------------------------------------------------------- F03
F03_DATES = {
    "paid_expense": FY.replace(day=10),
    "bill_period_start": FY,
    "bill_period_end": FY.replace(day=28),
    "bill_due": FY.replace(day=28),  # payment terms of 0 days after the bill's period
    "labour_work_date": FY.replace(day=10),
    "labour_period": FY,
}
F03_LINE1 = {
    "revised": "1000000.00",
    "consumed": "700000.00",
    "open_commitments": "100000.00",
    "unpaid_in_consumed": "100000.00",
    "cleared_cash": "600000.00",
    "available": "200000.00",
    "transferable": "200000.00",
}


async def f03_rows(rt: Runtime, pid: str, plan_id: str, start: date, end: date) -> list[Any]:
    page = await rt.call(
        "maker",
        "GET",
        f"/projects/{pid}/fpna/utilization",
        params={"scope": "project", "start": str(start), "end": str(end), "plan_id": plan_id, "limit": 100},
    )  # fmt: skip
    return [r for r in page["items"] if r["month"] == f"{FY:%Y-%m}"]


async def build_f03(rt: Runtime) -> dict[str, Any]:
    pid, new = await fb.project(rt, F03_CODE, F03_NAME)
    if new:
        dept = await fb.department(rt)
        centre, cats = await fb.cost_codes(
            rt, pid, ("Carry-forward line", "Redistribution line", "Retain line", "Surrender line")
        )
        await fb.workflows(rt, pid, ("fpna_budget", "fpna_adjustment"))
        await fb.budget(rt, pid, F03_PLAN, dept, centre, cats, "12000000.00")
        for module in ("expense", "contractor", "labour_cost"):
            await fb.map_module(rt, pid, module, dept, centre, cats[0])
        d = F03_DATES
        await fb.expense(
            rt, pid, "600000.00", d["paid_expense"], "Synthetic vendor (F03 paid)", "F03-PAID"
        )
        contractor, wo, mr = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        await rt.execute(
            "insert into labour_contractors (id, organization_id, name, trade) values (:c, :o, :n, 'civil')",
            c=contractor, n=f"Synthetic contractor F03 {contractor.hex[:5]} (synthetic)",
        )  # fmt: skip
        await rt.execute(
            "insert into contractor_work_orders (id, organization_id, work_order_no, contractor_id, project_id, start_date, status) values (:w, :o, :n, :c, :p, :d, 'active')",
            w=wo, c=contractor, p=pid, d=d["bill_period_start"], n=f"WO-F03-{wo.hex[:5]}",
        )  # fmt: skip
        maker = await rt.scalar("select id from users where email = :e", e=rt.email("maker"))
        await rt.execute(
            "insert into contractor_invoices (id, organization_id, invoice_no, contractor_id, work_order_id, period_start, period_end, amount, net_amount, status, submitted_by_account) values (:i, :o, :n, :c, :w, :s, :e, 100000, 100000, 'approved', :u)",
            i=uuid.uuid4(), n=f"B-F03-{wo.hex[:5]}", c=contractor, w=wo, s=d["bill_period_start"], e=d["bill_period_end"], u=maker,
        )  # fmt: skip
        await rt.execute(
            "insert into muster_rolls (id, organization_id, project_id, work_date, total_wage) values (:m, :o, :p, :d, 1)",
            m=mr, p=pid, d=d["labour_work_date"],
        )  # fmt: skip
        await rt.execute(
            "insert into labour_cost_entries (organization_id, project_id, work_order_id, muster_roll_id, period, regular_wages, overtime_wages, total) values (:o, :p, :w, :m, :d, 100000, 0, 100000)",
            p=pid, w=wo, m=mr, d=d["labour_period"],
        )  # fmt: skip
        await rt.execute(
            "insert into forecast_settings (organization_id, project_id, contractor_payment_days) values (:o, :p, 0)",
            p=pid,
        )
    plan = await fb.plan_by_name(rt, pid, F03_PLAN)
    keys = plan["lines"]
    windows = {
        "april": (FY, APRIL_END),
        "fiscal_year": (FY, FY_END),
        "to_today": (FY, TODAY),
    }
    for label, (start, end) in windows.items():
        rows = {r["line_key"]: r for r in await f03_rows(rt, pid, plan["id"], start, end)}
        got = {k: rows[keys["MK1"]][k] for k in F03_LINE1}
        if got != F03_LINE1:
            raise FixtureError(f"unexpected F03 figures ({label} window {start}..{end}): {got}")
        for code in ("MK2", "MK3", "MK4"):
            if rows[keys[code]]["transferable"] != "1000000.00":
                raise FixtureError(f"F03 line {code} is not untouched: {rows[keys[code]]}")
    return {
        "project_code": F03_CODE, "project_id": pid, "plan_id": plan["id"], "plan_version": plan["version"],
        "fiscal_year": FY_LABEL, "fiscal_start": str(FY), "month": f"{FY:%Y-%m}", "next_month": f"{month_start(FY, 1):%Y-%m}",
        "dates": {k: str(v) for k, v in F03_DATES.items()},
        "annual_per_line": "12000000.00", "monthly_per_line": "1000000.00",
        "lines": {"carry_forward": keys["MK1"], "redistribute": keys["MK2"], "retain": keys["MK3"], "surrender": keys["MK4"]},
        "line_1_april": F03_LINE1, "other_lines_april_transferable": "1000000.00",
        "verified_windows": {k: [str(a), str(b)] for k, (a, b) in windows.items()},
        "fixture_note": "expense, contractor bill and labour cost rows are isolated synthetic fixtures; no procurement source is used",
    }  # fmt: skip


# ------------------------------------------------------------------------------------------- F11
async def build_f11(rt: Runtime) -> dict[str, Any]:
    pid, new = await fb.project(rt, F11_CODE, F11_NAME)
    account_name = "F11 escrow (synthetic)"
    if new:
        await fb.bank_account(
            rt, pid, account_name, "1111", "5000000.00", TODAY - timedelta(days=100)
        )
        lender = await rt.scalar(
            "select id from fpna_lenders where organization_id = :o and name = 'State Bank (synthetic)'"
        )
        if lender is None:
            lender = uuid.uuid4()
            await rt.execute(
                "insert into fpna_lenders (id, organization_id, name) values (:i, :o, 'State Bank (synthetic)')",
                i=lender,
            )
        await fb.workflows(rt, pid, ("fpna_facility", "fpna_debt_event"))
        terms = {"lender_id": str(lender), "reference": "F11-FACILITY", "purpose": "Construction finance (synthetic)", "sanctioned": "50000000.00", "currency": "INR", "annual_rate": "0.100000", "term_months": 60, "first_due": str(TODAY + timedelta(days=30)), "method": "emi", "moratorium_months": 0, "interest_treatment": "pay", "fees": "0.00"}  # fmt: skip
        fac = await rt.call("maker", "POST", f"/projects/{pid}/fpna/facilities", terms)
        fac = await fb.decide(rt, pid, "facilities", fac, ("submit", "approve", "activate"))
        up = await rt.call(
            "maker", "POST", f"/projects/{pid}/fpna/facilities/{fac['id']}/evidence",
            files={"file": ("draw.pdf", io.BytesIO(PDF + uuid.uuid4().bytes), "application/pdf")},
        )  # fmt: skip
        body = {"expected_version": fac["version"], "kind": "draw", "on": str(TODAY), "principal": "20000000.00", "interest": "0.00", "fees": "0.00", "reference": "UTR-F11-DRAW", "evidence_id": up["document_id"], "reason": "Synthetic first draw"}  # fmt: skip
        event: dict[str, Any] = {}
        for _ in range(12):  # the evidence is scanned by the worker within a pass or two
            try:
                event = await rt.call("maker", "POST", f"/projects/{pid}/fpna/facilities/{fac['id']}/events", body, expect=(201,))  # fmt: skip
                break
            except Refused as refused:
                if refused.status not in (409, 422, 423):
                    raise
                await rt.settle()
        if not event:
            raise FixtureError("the draw was not accepted (the evidence was never scanned)")
        await fb.decide(rt, pid, "debt-events", event, ("submit", "approve"))
        await fb.cash_assumption(rt, pid, "f11-receipt", "in", "10000000.00", TODAY, cleared=True)
    account = await fb.account_by_name(rt, pid, account_name)
    fac_id = await rt.scalar(
        "select id from fpna_facilities where project_id = :p and status = 'active' order by created_at limit 1",
        p=pid,
    )
    if fac_id is None:
        raise FixtureError(f"project {pid} has no active facility (an interrupted run?)")
    fc = await fb.forecast(rt, pid, account)
    per = fc["periods"]

    def total(key: str) -> D:
        return sum((D(p[key]) for p in per), D(0))

    before = D(per[0]["opening"]) + total("collected") + total("other_in") + total("financing_in")
    fac_now = await rt.call("maker", "GET", f"/projects/{pid}/fpna/facilities/{fac_id}")
    schedule = await rt.call(
        "maker",
        "GET",
        f"/projects/{pid}/fpna/facilities/{fac_id}/schedule",
        params={"as_of": str(TODAY)},
    )
    revenue = await rt.call(
        "maker", "GET", f"/projects/{pid}/fpna/overview",
        params={"start": str(month_start(TODAY)), "end": str(TODAY), "scope": "project", "as_of": str(TODAY)},
    )  # fmt: skip
    entries = (
        await rt.call(
            "maker", "GET", f"/projects/{pid}/fpna/forecasts/{fc['id']}/entries",
            params={"start": str(month_start(TODAY)), "end": str(per[-1]["end"]), "limit": 100},
        )
    )["items"]  # fmt: skip
    lines = sorted(
        (
            {"reference": e["source"]["reference"], "direction": e["direction"], "class": e["class"],
             "stage": e["stage"], "amount": e["amount"], "due_on": e["due_on"]}
            for e in entries
        ),
        key=lambda x: (str(x["due_on"]), x["direction"], x["reference"]),
    )  # fmt: skip
    version = await fb.version_of(rt, pid, fc["id"])
    # scheduled interest and repayments are not cash-register lines: they are the version's
    # financing-out columns, one per period, taken from the facility's schedule
    debt_service = [
        {"period": p["start"], "direction": "out", "class": "financing", "principal": p["principal"], "interest": p["interest"], "fees": p["fees"]}
        for p in per if D(p["principal"]) or D(p["interest"]) or D(p["fees"])
    ]  # fmt: skip
    figures = {
        "cash_before_expenses": f"{before:.2f}",
        "financing_in": f"{total('financing_in'):.2f}",
        "collected": f"{total('collected') + total('other_in'):.2f}",
        "outstanding": fac_now["principal_outstanding"],
        "undrawn": fac_now["undrawn"],
        "drawn": fac_now["drawn"],
        "recognized_revenue": revenue["recognized_revenue"],
    }
    want = {
        "cash_before_expenses": "35000000.00",
        "financing_in": "20000000.00",
        "collected": "10000000.00",
        "outstanding": "20000000.00",
        "undrawn": "30000000.00",
        "drawn": "20000000.00",
        "recognized_revenue": None,
    }
    if figures != want:
        raise FixtureError(f"unexpected F11 figures: {figures}")
    if not (total("principal") > 0 and total("interest") > 0):
        raise FixtureError("the F11 forecast shows no scheduled repayment and interest")
    if any(x["class"] != "financing" for x in lines if "receipt" not in x["reference"]):
        raise FixtureError(f"a loan line is not classified as financing: {lines}")
    if not version["version_known"]:
        raise FixtureError("the F11 forecast snapshot has no recorded version")
    return {
        "project_code": F11_CODE, "project_id": pid, "bank_account_id": account, "facility_id": str(fac_id),
        "facility_reference": "F11-FACILITY", "forecast_id": fc["id"], "forecast_engine": version["engine_version"],
        "opening": "5000000.00", "sanctioned": "50000000.00", "cleared_draw": "20000000.00",
        "cleared_customer_receipt": "10000000.00", **figures,
        "forecast_principal": f"{total('principal'):.2f}", "forecast_interest": f"{total('interest'):.2f}",
        "periods": [{k: p[k] for k in ("start", "end", "opening", "collected", "financing_in", "principal", "interest", "closing")} for p in per],
        "schedule_first_rows": schedule["rows"][:3], "schedule_basis": schedule["basis"],
        "lines": lines, "debt_service": debt_service,
        "classification": "the draw is financing_in (never revenue); interest and repayments are financing outflows; the receipt is a customer collection",
        "fixture_note": "the customer receipt row is an isolated synthetic fixture; the facility, draw and approvals went through the API",
    }  # fmt: skip


# ------------------------------------------------------------------------------------------- F17
F17_KINDS = (
    "shortage",
    "underspend",
    "overrun",
    "collection_risk",
    "channel_cost",
    "debt_dependency",
)


async def f17_booking(rt: Runtime, pid: str) -> None:
    """One flat sold for Rs 1 crore in April, and an unpaid Rs 20 lakh demand overdue since 15 May."""
    tower = await rt.call("maker", "POST", f"/projects/{pid}/towers", {"name": "A", "floors": 5})
    kind = await rt.call(
        "maker", "POST", f"/projects/{pid}/unit-types", {"name": "2 BHK", "bedrooms": 2}
    )
    unit = await rt.call(
        "maker", "POST", f"/projects/{pid}/units",
        {"tower_id": tower["id"], "unit_type_id": kind["id"], "number": "A-0101", "floor": 1, "position": 1,
         "facing": "East", "carpet_area": "800.00", "saleable_area": "1000.00", "base_rate": "10000.00",
         "floor_rise_amount": "0.00", "view_charge_amount": "0.00"},
    )  # fmt: skip
    booking, lead = uuid.uuid4(), uuid.uuid4()
    number = int(
        await rt.scalar(
            "select greatest((select coalesce(max(lead_number), 0) from leads where organization_id = :o), (select coalesce(max(booking_number), 0) from bookings where organization_id = :o)) + 1"
        )
        or 1
    )
    await rt.execute(
        "insert into leads (id, organization_id, project_id, lead_number, first_name, phone_e164) values (:i, :o, :p, :n, 'F17 (synthetic)', :ph)",
        i=lead, p=pid, n=number, ph=f"+9181{uuid.uuid4().int % 10**8:08d}",
    )  # fmt: skip
    await rt.execute(
        "insert into bookings (id, organization_id, project_id, booking_number, unit_id, lead_id, status, booked_on, buyer_name, base_price) values (:i, :o, :p, :n, :u, :l, 'booked', :d, 'F17 Buyer (synthetic)', 10000000)",
        i=booking, p=pid, n=number, u=unit["id"], l=lead, d=FY.replace(day=12),
    )  # fmt: skip
    await rt.execute(
        "insert into invoices (organization_id, project_id, booking_id, series, seq, invoice_number, billed_to_name, agreement_value, taxable_amount, tax_percent, received_amount, issued_on, due_date) values (:o, :p, :b, 'F17', 1, 'F17/0001', 'F17 Buyer (synthetic)', 10000000, 2000000, 0, 0, :i, :d)",
        p=pid, b=booking, i=FY.replace(day=15), d=FY.replace(month=5, day=15),
    )  # fmt: skip


async def f17_spend(rt: Runtime, pid: str, amount: str, day: date) -> None:
    source = await rt.scalar(
        "insert into lead_sources (organization_id, name, kind) values (:o, 'Hoarding (synthetic F17)', 'offline') on conflict (organization_id, name) do nothing returning id"
    ) or await rt.scalar(
        "select id from lead_sources where organization_id = :o and name = 'Hoarding (synthetic F17)'"
    )
    await rt.execute(
        "insert into spend_entries (organization_id, project_id, source_id, spend_date, amount, origin, created_by_label) values (:o, :p, :s, :d, :a, 'manual', 'fixture (synthetic)')",
        p=pid, s=source, d=day, a=D(amount),
    )  # fmt: skip


async def analyse(
    rt: Runtime,
    pid: str,
    forecast_id: str,
    month: str,
    plan_id: str | None = None,
    who: str = "maker",
) -> list[dict[str, Any]]:
    body: dict[str, Any] = {"forecast_id": forecast_id, "month": month}
    if plan_id:
        body["plan_id"] = plan_id
    got = await rt.call(who, "POST", f"/projects/{pid}/fpna/insights/analyse", body)
    return list(got["items"])


async def build_f17(rt: Runtime) -> dict[str, Any]:
    pid, new = await fb.project(rt, F17_CODE, F17_NAME)
    account_name = "F17 escrow (synthetic)"
    april = FY.replace(day=10)
    if new:
        dept = await fb.department(rt)
        centre, cats = await fb.cost_codes(rt, pid, ("Overspent line", "Unspent line"))
        await fb.workflows(rt, pid, ("fpna_budget",))
        await fb.budget(rt, pid, F17_PLAN, dept, centre, cats, "12000000.00")
        await fb.map_module(rt, pid, "expense", dept, centre, cats[0])
        await fb.expense(rt, pid, "1500000.00", april, "Synthetic vendor (F17 overrun)", "F17-OVER")
        await fb.bank_account(
            rt, pid, account_name, "1717", "5000000.00", TODAY - timedelta(days=200)
        )
        await f17_booking(rt, pid)
        await f17_spend(rt, pid, "300000.00", april)
        nxt = month_start(TODAY, 1).replace(day=10)
        await fb.cash_assumption(rt, pid, "f17-loan", "in", "5000000.00", nxt, klass="financing", hint="financing_in")  # fmt: skip
        await fb.cash_assumption(rt, pid, "f17-spend", "out", "8000000.00", nxt, hint="contractor")
    plan = await fb.plan_by_name(rt, pid, F17_PLAN)
    account = await fb.account_by_name(rt, pid, account_name)
    breach = await fb.forecast(rt, pid, account, reserve="900000000.00")
    dependent = await fb.forecast(rt, pid, account, reserve="2000000.00")
    month = f"{FY:%Y-%m}"
    found = [
        *await analyse(rt, pid, breach["id"], month, plan["id"]),
        *await analyse(rt, pid, dependent["id"], month),
    ]
    by_kind: dict[str, dict[str, Any]] = {}
    for i in found:
        by_kind.setdefault(i["kind"], i)
    missing = [k for k in F17_KINDS if k not in by_kind]
    if missing:
        raise FixtureError(f"F17: no insight of kind {missing}; found {sorted(by_kind)}")
    if any(i["generated_by"] != "rules" or not i["evidence"] for i in found):
        raise FixtureError("F17: an insight is not rules-generated with evidence")

    def ev(kind: str) -> dict[str, str]:
        return {e["metric"]: e["value"] for e in by_kind[kind]["evidence"]}

    # the control: spend and no booking -> no cost per booking is invented
    nb, nb_new = await fb.project(rt, F17NB_CODE, F17NB_NAME)
    nb_account_name = "F17 no-bookings escrow (synthetic)"
    if nb_new:
        await fb.bank_account(
            rt, nb, nb_account_name, "1718", "1000000.00", TODAY - timedelta(days=200)
        )
        await f17_spend(rt, nb, "300000.00", april)
    nb_fc = await fb.forecast(rt, nb, await fb.account_by_name(rt, nb, nb_account_name))
    nb_kinds = sorted({i["kind"] for i in await analyse(rt, nb, nb_fc["id"], month)})
    if "channel_cost" in nb_kinds:
        raise FixtureError("F17: a cost per booking was invented for a project with no booking")
    return {
        "project_code": F17_CODE, "project_id": pid, "plan_id": plan["id"], "bank_account_id": account,
        "month": month, "fiscal_year": FY_LABEL,
        "forecast_reserve_breach_id": breach["id"], "forecast_reserve_breach_reserve": "900000000.00",
        "forecast_borrowing_dependent_id": dependent["id"], "forecast_borrowing_dependent_reserve": "2000000.00",
        "insights": {k: {"id": by_kind[k]["id"], "title": by_kind[k]["title"], "evidence": ev(k), "generated_by": by_kind[k]["generated_by"], "model_version": by_kind[k]["model_version"]} for k in F17_KINDS},
        "no_bookings_project_code": F17NB_CODE, "no_bookings_project_id": nb, "no_bookings_forecast_id": nb_fc["id"], "no_bookings_kinds": nb_kinds,
        "fixture_note": "expense, marketing spend, booking and overdue invoice rows are isolated synthetic fixtures",
    }  # fmt: skip


async def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--api", default="http://127.0.0.1:8099")
    parser.add_argument("--credentials-file", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--maker", default="admin", help="credentials key of the maker")
    parser.add_argument("--checker", default="pm", help="credentials key of the checker")
    parser.add_argument("--only", choices=("f03", "f11", "f17"), action="append")
    args = parser.parse_args()
    url = guard(args.api)
    creds = json.loads(Path(args.credentials_file).read_text())
    engine = create_engine(get_settings().model_copy(update={"database_url": url}))
    async with create_session_factory(engine)() as s:
        org = await s.scalar(text("select id from organizations where name = :n"), {"n": ORG})
    rt = HttpRuntime(args.api, creds, engine, org, {"maker": args.maker, "checker": args.checker})
    out: dict[str, Any] = {}
    try:
        for name, build in (("f03", build_f03), ("f11", build_f11), ("f17", build_f17)):
            if not args.only or name in args.only:
                out[name] = await build(rt)
                print(f"{name.upper()} project {out[name]['project_id']}: figures verified.")
    finally:
        await rt.aclose()
        await engine.dispose()
    Path(args.out).write_text(json.dumps(out, indent=1, default=str))


if __name__ == "__main__":
    asyncio.run(main())
