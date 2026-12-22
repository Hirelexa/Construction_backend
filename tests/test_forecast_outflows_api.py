# ruff: noqa: F811 - fixtures are imported then used by name; long ERP insert statements
"""Outflows from the ERP's own records: contractor bills, labour, payroll, marketing, loans, expenses.

Every record below is inserted as the owning module would have written it; the forecast only reads them.
"""

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.forecast.service import process_pending
from tests import finance_support as fs
from tests import test_inventory_api as inv
from tests.conftest import AppRole
from tests.finance_support import accounts, api, world  # noqa: F401  (fixtures: both DB roles)
from tests.sp_support import ADMIN, SALES, VIEWER, call, first_of_month, key, ok, user_id
from tests.test_forecast_api import TODAY, rig, run

MONTH = first_of_month(TODAY)


def month_end(d: date) -> date:
    return first_of_month(d, 1) - timedelta(days=1)


async def sql(session: AsyncSession, app_role: AppRole, statement: str, **params: Any) -> None:
    async with inv.tamper(session, app_role):
        await session.execute(text(statement), params)


async def erp(session: AsyncSession, app_role: AppRole, r: dict[str, Any]) -> dict[str, Any]:
    """A contractor with four bills, labour, two pay runs, a marketing budget, a loan and expenses."""
    fin = r["fin"]
    org, project = fin.org, fin.project
    ids: dict[str, Any] = {k: str(uuid.uuid4()) for k in (
        "contractor", "wo", "m_open", "m_billed", "inv_a", "inv_b", "inv_c", "inv_d", "inv_x",
        "pay_done", "pay_queued", "e1", "e3", "run_paid", "run_approved", "plan", "head", "exp_dup", "exp_plain",
    )}  # fmt: skip
    ids["ref"] = "UTR-CONTRACTOR-1"
    account = await user_id(session, app_role, ADMIN)
    async with inv.tamper(session, app_role):
        await session.execute(text("insert into forecast_settings (organization_id, project_id, contractor_payment_days) values (:o, :p, 30)"), {"o": org, "p": project})  # fmt: skip
        await session.execute(text("insert into labour_contractors (id, organization_id, name, trade) values (:c, :o, 'Sai Builders', 'civil')"), {"c": ids["contractor"], "o": org})  # fmt: skip
        await session.execute(text("insert into contractor_work_orders (id, organization_id, work_order_no, contractor_id, project_id, start_date, status) values (:w, :o, 'WO-1', :c, :p, :d, 'active')"), {"w": ids["wo"], "o": org, "c": ids["contractor"], "p": project, "d": TODAY - timedelta(days=60)})  # fmt: skip
        for m in ("m_open", "m_billed"):
            await session.execute(text("insert into muster_rolls (id, organization_id, project_id, work_date, total_wage) values (:m, :o, :p, :d, 1)"), {"m": ids[m], "o": org, "p": project, "d": TODAY})  # fmt: skip
        for m, total in (("m_open", "40000.00"), ("m_billed", "30000.00")):
            await session.execute(text("insert into labour_cost_entries (organization_id, project_id, work_order_id, muster_roll_id, period, regular_wages, overtime_wages, total) values (:o, :p, :w, :m, :d, :t, 0, :t)"), {"o": org, "p": project, "w": ids["wo"], "m": ids[m], "d": MONTH, "t": Decimal(total)})  # fmt: skip
        for key_, status, net, end in (
            ("inv_a", "submitted", "100000.00", TODAY),
            ("inv_b", "records_verified", "200000.00", TODAY),
            ("inv_c", "approved", "300000.00", TODAY),
            ("inv_d", "approved", "80000.00", TODAY - timedelta(days=90)),
            ("inv_x", "rejected", "999999.00", TODAY),
        ):
            await session.execute(text("insert into contractor_invoices (id, organization_id, invoice_no, contractor_id, work_order_id, period_start, period_end, amount, net_amount, status, submitted_by_account) values (:i, :o, :n, :c, :w, :s, :e, :a, :a, :st, :u)"), {"i": ids[key_], "o": org, "n": key_.upper(), "c": ids["contractor"], "w": ids["wo"], "s": end - timedelta(days=30), "e": end, "a": Decimal(net), "st": status, "u": account})  # fmt: skip
        await session.execute(text("insert into contractor_invoice_muster_rolls (organization_id, invoice_id, muster_roll_id) values (:o, :i, :m)"), {"o": org, "i": ids["inv_c"], "m": ids["m_billed"]})  # fmt: skip
        for pid, status, amount, paid_on in (
            ("pay_done", "processed", "50000.00", TODAY),
            ("pay_queued", "initiated", "100000.00", TODAY + timedelta(days=10)),
        ):
            await session.execute(text("insert into contractor_payments (id, organization_id, invoice_id, amount, paid_on, mode, reference, status, recorded_by) values (:p, :o, :i, :a, :d, 'bank_transfer', :r, :s, :u)"), {"p": ids[pid], "o": org, "i": ids["inv_c"], "a": Decimal(amount), "d": paid_on, "r": ids["ref"] if pid == "pay_done" else None, "s": status, "u": account})  # fmt: skip
        # Expenses: one is the same cash as the contractor payment, one is not.
        await session.execute(text("insert into expense_heads (id, organization_id, name, kind) values (:h, :o, 'Site', 'operating')"), {"h": ids["head"], "o": org})  # fmt: skip
        for eid, amount, ref in (
            ("exp_dup", "50000.00", ids["ref"]),
            ("exp_plain", "25000.00", "CASH-1"),
        ):
            await session.execute(text("insert into expenses (id, organization_id, project_id, head_id, amount, expense_date, payee, origin, reference) values (:i, :o, :p, :h, :a, :d, 'Vendor', 'manual', :r)"), {"i": ids[eid], "o": org, "p": project, "h": ids["head"], "a": Decimal(amount), "d": TODAY, "r": ref})  # fmt: skip
        # Payroll: e1 is on this project, e3 is on none.
        for e, code in (("e1", "E1"), ("e3", "E3")):
            await session.execute(text("insert into employees (id, organization_id, employee_code, full_name, joined_on) values (:e, :o, :c, :c, :d)"), {"e": ids[e], "o": org, "c": f"{code}-{ids[e][:4]}", "d": TODAY - timedelta(days=400)})  # fmt: skip
        await session.execute(text("insert into employee_projects (organization_id, employee_id, project_id) values (:o, :e, :p)"), {"o": org, "e": ids["e1"], "p": project})  # fmt: skip
        await session.execute(text("insert into hrms_salary_structures (organization_id, employee_code, employee_name, employee_id, basic_pay, allowances, effective_from, status) values (:o, 'E1', 'E1', :e, 50000, 10000, :d, 'active')"), {"o": org, "e": ids["e1"], "d": TODAY - timedelta(days=300)})  # fmt: skip
        last = first_of_month(TODAY, -1)
        for run_id, month, status, paid_at in (
            ("run_paid", last, "paid", datetime.now(UTC) - timedelta(days=5)),
            ("run_approved", MONTH, "approved", None),
        ):
            await session.execute(text("insert into hrms_pay_runs (id, organization_id, pay_month, status, paid_at) values (:r, :o, :m, :s, :p)"), {"r": ids[run_id], "o": org, "m": month, "s": status, "p": paid_at})  # fmt: skip
            for e, pay in (
                ("e1", 45000 if status == "paid" else 46000),
                ("e3", 30000 if status == "paid" else 31000),
            ):
                await session.execute(text("insert into hrms_payslips (organization_id, pay_run_id, employee_code, employee_name, employee_id, basic_pay, allowances, overtime_hours, overtime_pay, gross_pay, unpaid_leave_days, lop_deduction, other_deductions, net_pay) values (:o, :r, :c, :c, :e, 0, 0, 0, 0, :n, 0, 0, 0, :n)"), {"o": org, "r": ids[run_id], "c": ids[e][:6], "e": ids[e], "n": Decimal(pay)})  # fmt: skip
        # An approved marketing budget for next month and a loan with an interest rate.
        await session.execute(text("insert into marketing_plans (id, organization_id, project_id, sales_plan_id, month, currency, target, rates, pipeline, cycle_days, funnel, status) values (:i, :o, :p, :s, :m, 'INR', 3, '{}'::jsonb, '{}'::jsonb, 30, '{\"budget\": \"300000.00\"}'::jsonb, 'approved')"), {"i": ids["plan"], "o": org, "p": project, "s": r["sales"]["id"], "m": first_of_month(TODAY, 1)})  # fmt: skip
        await session.execute(text("insert into investments (organization_id, project_id, kind, source_name, amount, invested_on, interest_rate) values (:o, :p, 'loan', 'City Bank', 12000000, :d, 10)"), {"o": org, "p": project, "d": TODAY - timedelta(days=100)})  # fmt: skip
    return ids


def by_source(summary: dict[str, Any], source_type: str) -> dict[str, Any]:
    found = [s for s in summary["sources"] if s["source_type"] == source_type]
    assert found, (source_type, [s["source_type"] for s in summary["sources"]])
    return dict(found[0]["in_range"])


async def summary(api: AsyncClient, fin: fs.Fin, forecast_id: str) -> dict[str, Any]:
    return dict(
        await ok(
            await call(api, "GET", fin.path(f"/cashflow-forecasts/{forecast_id}/outflows"), VIEWER)
        )
    )


async def test_outflows_come_from_the_erp_records_by_stage_and_each_rupee_is_counted_once(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    r = await rig(api, session, app_role)
    fin = r["fin"]
    ids = await erp(session, app_role, r)
    forecast = await run(api, session, app_role, r)
    s = await summary(api, fin, forecast["id"])
    # Contractor bills, one stage each: claimed, certified, approved, scheduled, cleared, overdue.
    assert by_source(s, "contractor_invoice")["committed"] == "100000.00"
    assert by_source(s, "contractor_invoice")["certified"] == "200000.00"
    assert (
        by_source(s, "contractor_invoice")["approved"] == "150000.00"
    )  # 300,000 less 100,000 queued and 50,000 paid
    assert by_source(s, "contractor_invoice")["overdue"] == "80000.00"
    assert by_source(s, "contractor_payment")["scheduled"] == "100000.00"
    assert by_source(s, "contractor_payment")["actual"] == "50000.00"
    assert not any(
        x["source_type"] == "contractor_invoice" and Decimal(x["in_range"]["planned"])
        for x in s["sources"]
    )
    # A rejected bill is not owed. Labour already billed is not counted a second time.
    assert by_source(s, "labour_cost")["committed"] == "40000.00"
    # The expense with the contractor payment's reference is the same cash: only the other one counts.
    assert by_source(s, "expense")["actual"] == "25000.00"
    expenses = await ok(
        await call(
            api,
            "GET",
            fin.path(f"/cashflow-forecasts/{forecast['id']}/outflow-entries"),
            VIEWER,
            params={"source_type": "expense"},
        )
    )
    assert [e["source_id"] for e in expenses["items"]] == [ids["exp_plain"]]
    # Payroll: the paid run (this project's employee only), the approved run, estimates for months with no run.
    assert by_source(s, "payroll_run")["actual"] == "45000.00"
    assert by_source(s, "payroll_run")["approved"] == "46000.00"
    assert (
        by_source(s, "salary_structure")["planned"] == "300000.00"
    )  # five months at 50,000 + 10,000 gross
    # Marketing budget and loan interest are planned, never committed.
    assert by_source(s, "marketing_plan")["planned"] == "300000.00"
    assert (
        by_source(s, "loan_interest")["planned"] == "600000.00"
    )  # six months of 12,000,000 at 10% a year
    # Completeness is stated, with the missing dependencies named; nothing missing is read as zero.
    assert s["completeness"] == "incomplete"
    assert {
        "procurement",
        "supplier_payment_schedules",
        "vendor_invoices",
        "other_liabilities",
        "loan_repayments",
    } <= set(s["missing_dependencies"])
    assert {"payroll", "contractor_work_orders"} <= set(s["partial_sources"])
    feed = {f["source"]: f for f in s["feeds"]}
    assert feed["procurement"]["status"] == "missing"
    assert "procurement module" in feed["procurement"]["reason"]
    assert "no project" in feed["payroll"]["reason"]
    assert "31000.00" in feed["payroll"]["reason"]
    # The identity holds, and actual, committed and projected stay apart.
    m = s["measures"]
    assert m["reconciles"] is True
    assert (m["actual_out"], m["projected_out"]) == (s["totals"]["actual"], s["totals"]["planned"])
    assert Decimal(m["committed_out"]) == sum(
        Decimal(s["totals"][c])
        for c in ("committed", "certified", "approved", "scheduled", "overdue")
    )
    periods = forecast["periods"]
    out = sum(Decimal(p["total_out"]) for p in periods)
    assert Decimal(periods[0]["opening"]) + sum(
        Decimal(p["total_in"]) for p in periods
    ) - out == Decimal(periods[-1]["closing"])


async def test_without_payment_terms_unpaid_bills_stay_undated_and_the_forecast_says_so(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    r = await rig(api, session, app_role)
    fin = r["fin"]
    await erp(session, app_role, r)
    await sql(
        session,
        app_role,
        "update forecast_settings set contractor_payment_days = null, version = version + 1 where project_id = :p",
        p=fin.project,
    )
    forecast = await run(api, session, app_role, r)
    s = await summary(api, fin, forecast["id"])
    undated = next(x for x in s["sources"] if x["source_type"] == "contractor_invoice")
    assert Decimal(undated["unscheduled"]) > 0  # not in any period, and not zero
    assert Decimal(undated["in_range"]["approved"]) == 0
    assert "contractor_bills" in s["partial_sources"]
    assert Decimal(forecast["totals"]["unscheduled_out"]) > 0


async def test_a_changed_source_record_refreshes_the_forecast_once_and_a_second_pass_does_nothing(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    r = await rig(api, session, app_role)
    fin = r["fin"]
    ids = await erp(session, app_role, r)
    first = await run(api, session, app_role, r)
    stale = await ok(await call(api, "GET", fin.path(f"/cashflow-forecasts/{first['id']}"), VIEWER))
    assert all(x["status"] != "stale" for x in stale["source_status"])
    # Contractor module approves bill A: nothing in planning is told, only the records move.
    await sql(
        session,
        app_role,
        "update contractor_invoices set status = 'approved', updated_at = now() + interval '1 second' where id = :i",
        i=ids["inv_a"],
    )
    stale = await ok(await call(api, "GET", fin.path(f"/cashflow-forecasts/{first['id']}"), VIEWER))
    assert any(x["source"] == "inputs" and x["status"] == "stale" for x in stale["source_status"])
    async with inv.tamper(session, app_role):
        counts = await process_pending(session)
    assert counts["refreshed"] >= 1
    assert counts["succeeded"] >= 1
    latest = await ok(
        await call(
            api,
            "GET",
            fin.path("/cashflow-forecasts/latest"),
            VIEWER,
            params={"scenario_id": r["scenario"]["id"]},
        )
    )
    assert latest["id"] != first["id"]
    s = await summary(api, fin, latest["id"])
    assert (
        by_source(s, "contractor_invoice")["approved"] == "250000.00"
    )  # A joined the approved 150,000
    assert "committed" in by_source(s, "contractor_invoice")
    assert by_source(s, "contractor_invoice")["committed"] == "0.00"
    # Nothing else moved: another pass queues nothing and makes no new forecast (duplicate events are one job).
    async with inv.tamper(session, app_role):
        again = await process_pending(session)
    assert again["refreshed"] == 0
    assert again["succeeded"] == 0
    runs = await ok(await call(api, "GET", fin.path("/cashflow-forecast-runs"), VIEWER))
    assert len(runs["items"]) >= 2
    assert runs["items"][0]["forecast_id"] == latest["id"]  # newest first: the audit history
    assert runs["items"][0]["completeness"] == "incomplete"


async def test_a_cash_shortage_is_reported_with_where_it_starts_and_a_consolidated_view_adds_projects_up(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    r = await rig(api, session, app_role)
    fin = r["fin"]
    await erp(session, app_role, r)
    forecast = await run(api, session, app_role, r, reserve="900000000.00")
    s = await summary(api, fin, forecast["id"])
    assert s["shortage"]["first_breach"] is not None
    assert Decimal(s["shortage"]["peak_gap"]) > 0
    exceptions = (await ok(await call(api, "GET", fin.path("/planning-exceptions"), VIEWER)))[
        "items"
    ]
    assert any(e["issue"]["code"] == "reserve_breach" for e in exceptions)
    # A second project with no forecast: listed, not counted as zero.
    other = await ok(
        await call(api, "POST", "/projects", ADMIN, json={"code": "birch", "name": "Birch"}), 201
    )
    consolidated = await ok(await call(api, "GET", "/cashflow-consolidated", VIEWER))
    assert [p["project_id"] for p in consolidated["projects"]] == [fin.project]
    assert other["id"] in consolidated["without_forecast"]
    assert consolidated["completeness"] == "incomplete"
    total_out = sum(Decimal(p["total_out"]) for p in consolidated["periods"])
    assert total_out == sum(Decimal(p["total_out"]) for p in forecast["periods"])
    assert consolidated["projects"][0]["first_breach"] == s["shortage"]["first_breach"]


async def test_outflow_reads_need_the_forecast_permission_and_stay_inside_the_organization(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    r = await rig(api, session, app_role)
    fin = r["fin"]
    forecast = await run(api, session, app_role, r)
    tail = f"/cashflow-forecasts/{forecast['id']}/outflows"
    assert (await call(api, "GET", fin.path(tail), SALES)).status_code == 403
    assert (await call(api, "GET", fin.path(tail), None)).status_code == 401
    assert (
        await call(api, "GET", fin.path(f"{tail[:-8]}outflow-entries"), SALES)
    ).status_code == 403
    assert (await call(api, "GET", "/cashflow-consolidated", SALES)).status_code == 403
    bad = await call(
        api, "GET", fin.path(f"{tail[:-8]}outflow-entries"), VIEWER, params={"category": "nonsense"}
    )
    assert bad.status_code == 422
    beta = await call(api, "GET", fin.path(tail), inv.BETA)
    assert beta.status_code in (403, 404)
    assert key()  # keys are only for writes; these reads take none


async def test_forecast_settings_are_versioned_audited_and_permissioned(
    api: AsyncClient, session: AsyncSession, app_role: AppRole
) -> None:
    r = await rig(api, session, app_role)
    fin = r["fin"]
    start = await ok(await call(api, "GET", fin.path("/forecast-settings"), VIEWER))
    assert (start["saved"], start["contractor_payment_days"], start["restricted_cash_percent"]) == (
        False,
        None,
        "0.00",
    )
    body = {
        "expected_version": 1,
        "contractor_payment_days": 45,
        "restricted_cash_percent": "10.00",
    }
    saved = await ok(
        await call(api, "PATCH", fin.path("/forecast-settings"), ADMIN, json=body, headers=key())
    )
    assert (saved["version"], saved["saved"], saved["contractor_payment_days"]) == (2, True, 45)
    stale = await call(
        api,
        "PATCH",
        fin.path("/forecast-settings"),
        ADMIN,
        json={**body, "expected_version": 1},
        headers=key(),
    )
    assert stale.status_code == 409
    assert (
        await call(
            api,
            "PATCH",
            fin.path("/forecast-settings"),
            VIEWER,
            json={**body, "expected_version": 2},
            headers=key(),
        )
    ).status_code == 403
    too_much = {"expected_version": 2, "restricted_cash_percent": "101.00"}
    assert (
        await call(
            api, "PATCH", fin.path("/forecast-settings"), ADMIN, json=too_much, headers=key()
        )
    ).status_code == 422
    cleared = await ok(
        await call(
            api,
            "PATCH",
            fin.path("/forecast-settings"),
            ADMIN,
            json={"expected_version": 2, "clear_contractor_payment_days": True},
            headers=key(),
        )
    )
    assert (
        cleared["version"],
        cleared["contractor_payment_days"],
        cleared["restricted_cash_percent"],
    ) == (3, None, "10.00")
    async with inv.tamper(session, app_role):
        written = await session.scalar(
            text(
                "select count(*) from planning_audit where source_type = 'forecast_settings' and project_id = :p"
            ),
            {"p": fin.project},
        )
    assert written == 2
