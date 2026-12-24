# ruff: noqa: ASYNC240 - a local seeding script: long lines, fixed SQL, file reads, printed output
"""Synthetic ERP outflow records for the demo project: contractor bills, labour, payroll, a loan, spend.

    DATABASE_URL=postgresql+asyncpg://.../bonsai_demo ENVIRONMENT=local \\
      uv run python -m scripts.seed_outflows_demo --api http://127.0.0.1:8099 \\
      --credentials-file /private/tmp/claude-501/demo_credentials.json \\
      --ids-file ../Implementation_References/backend_runtime_export/synthetic-ids.json

Run ``scripts.seed_planning_demo`` first. The same local-only guard applies. Records are inserted as the
owning modules would have written them (the forecast only ever reads them), the forecast settings go
through the API, and one forecast is recalculated and worked out. Safe to run twice (it stops if the
demo work order already exists).
"""

import argparse
import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import create_engine
from scripts.seed_planning_demo import TODAY, first_of_month, guard
from scripts.throttle import retry_after


async def settings_step(
    args: argparse.Namespace, cred: dict[str, dict[str, str]], project: uuid.UUID
) -> None:
    """Payment terms and the restricted share, through the API (it waits out the login rate limit)."""
    async with httpx.AsyncClient(base_url=args.api.rstrip("/") + "/api/v1", timeout=120) as http:
        for _ in range(30):
            login = await http.post("/auth/login", json=cred["admin"])
            if login.status_code != 429:
                break
            await asyncio.sleep(retry_after(login))
        login.raise_for_status()
        headers = {
            "Authorization": f"Bearer {login.json()['access_token']}",
            "Idempotency-Key": uuid.uuid4().hex,
        }
        current = (await http.get(f"/projects/{project}/forecast-settings", headers=headers)).json()
        if current["saved"]:
            return
        patch = await http.patch(
            f"/projects/{project}/forecast-settings",
            headers=headers,
            json={
                "expected_version": current["version"],
                "contractor_payment_days": 30,
                "restricted_cash_percent": "5.00",
            },
        )
        patch.raise_for_status()


async def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--api", default="http://127.0.0.1:8099")
    parser.add_argument("--credentials-file", required=True)
    parser.add_argument("--ids-file", required=True)
    args = parser.parse_args()
    url = guard(args.api)
    ids = json.loads(Path(args.ids_file).read_text())
    cred = json.loads(Path(args.credentials_file).read_text())
    org, project = uuid.UUID(ids["organization_id"]), uuid.UUID(ids["project_id"])
    engine = create_engine(get_settings().model_copy(update={"database_url": url}))
    admin = uuid.UUID(ids["users"]["admin"]["id"])
    pm = uuid.UUID(ids["users"]["pm"]["id"])
    new = {
        k: uuid.uuid4()
        for k in (
            "contractor",
            "wo",
            "m_open",
            "m_billed",
            "head",
            "e1",
            "e2",
            "e3",
            "run_paid",
            "run_open",
            "plan",
        )
    }
    async with engine.begin() as conn:
        await conn.execute(text("select set_config('app.org_id', :o, true)"), {"o": str(org)})
        if await conn.scalar(
            text(
                "select 1 from contractor_work_orders where project_id = :p and work_order_no = 'WO-SYN-1'"
            ),
            {"p": project},
        ):
            print("The outflow records already exist; only the forecast settings are checked.")
            await engine.dispose()
            await settings_step(args, cred, project)
            return
        await conn.execute(
            text(
                "insert into labour_contractors (id, organization_id, name, trade) values (:c, :o, 'Sai Builders (synthetic)', 'civil')"
            ),
            {"c": new["contractor"], "o": org},
        )
        await conn.execute(
            text(
                "insert into contractor_work_orders (id, organization_id, work_order_no, contractor_id, project_id, start_date, status) values (:w, :o, 'WO-SYN-1', :c, :p, :d, 'active')"
            ),
            {
                "w": new["wo"],
                "o": org,
                "c": new["contractor"],
                "p": project,
                "d": TODAY - timedelta(days=60),
            },
        )
        for m in ("m_open", "m_billed"):
            await conn.execute(
                text(
                    "insert into muster_rolls (id, organization_id, project_id, work_date, total_wage) values (:m, :o, :p, :d, 1)"
                ),
                {"m": new[m], "o": org, "p": project, "d": TODAY},
            )
        for m, total in (("m_open", "40000.00"), ("m_billed", "30000.00")):
            await conn.execute(
                text(
                    "insert into labour_cost_entries (organization_id, project_id, work_order_id, muster_roll_id, period, regular_wages, overtime_wages, total) values (:o, :p, :w, :m, :d, :t, 0, :t)"
                ),
                {
                    "o": org,
                    "p": project,
                    "w": new["wo"],
                    "m": new[m],
                    "d": first_of_month(),
                    "t": Decimal(total),
                },
            )
        bills = {}
        for no, status, net, end in (
            ("SYN-RA-1", "submitted", "400000.00", TODAY),
            ("SYN-RA-2", "records_verified", "650000.00", TODAY),
            ("SYN-RA-3", "approved", "900000.00", TODAY),
            ("SYN-RA-0", "approved", "250000.00", TODAY - timedelta(days=90)),
        ):
            bills[no] = uuid.uuid4()
            await conn.execute(
                text(
                    "insert into contractor_invoices (id, organization_id, invoice_no, contractor_id, work_order_id, period_start, period_end, amount, net_amount, status, submitted_by_account) values (:i, :o, :n, :c, :w, :s, :e, :a, :a, :st, :u)"
                ),
                {
                    "i": bills[no],
                    "o": org,
                    "n": no,
                    "c": new["contractor"],
                    "w": new["wo"],
                    "s": end - timedelta(days=30),
                    "e": end,
                    "a": Decimal(net),
                    "st": status,
                    "u": admin,
                },
            )
        await conn.execute(
            text(
                "insert into contractor_invoice_muster_rolls (organization_id, invoice_id, muster_roll_id) values (:o, :i, :m)"
            ),
            {"o": org, "i": bills["SYN-RA-3"], "m": new["m_billed"]},
        )
        for amount, status, paid_on, ref in (
            ("200000.00", "processed", TODAY, "SYN-UTR-C1"),
            ("300000.00", "initiated", TODAY + timedelta(days=10), None),
        ):
            await conn.execute(
                text(
                    "insert into contractor_payments (id, organization_id, invoice_id, amount, paid_on, mode, reference, status, recorded_by) values (gen_random_uuid(), :o, :i, :a, :d, 'bank_transfer', :r, :s, :u)"
                ),
                {
                    "o": org,
                    "i": bills["SYN-RA-3"],
                    "a": Decimal(amount),
                    "d": paid_on,
                    "r": ref,
                    "s": status,
                    "u": admin,
                },
            )
        await conn.execute(
            text(
                "insert into expense_heads (id, organization_id, name, kind) values (:h, :o, 'Site (synthetic)', 'operating')"
            ),
            {"h": new["head"], "o": org},
        )
        for amount, ref in (
            ("200000.00", "SYN-UTR-C1"),
            ("85000.00", "SYN-CASH-1"),
        ):  # the first is the contractor payment entered a second time
            await conn.execute(
                text(
                    "insert into expenses (organization_id, project_id, head_id, amount, expense_date, payee, origin, reference) values (:o, :p, :h, :a, :d, 'Vendor', 'manual', :r)"
                ),
                {
                    "o": org,
                    "p": project,
                    "h": new["head"],
                    "a": Decimal(amount),
                    "d": TODAY,
                    "r": ref,
                },
            )
        for e, code in (("e1", "SYN-E1"), ("e2", "SYN-E2"), ("e3", "SYN-E3")):
            await conn.execute(
                text(
                    "insert into employees (id, organization_id, employee_code, full_name, joined_on) values (:e, :o, :c, :n, :d)"
                ),
                {
                    "e": new[e],
                    "o": org,
                    "c": code,
                    "n": f"Synthetic {code}",
                    "d": TODAY - timedelta(days=400),
                },
            )
        for e in ("e1", "e2"):  # e3 belongs to no project
            await conn.execute(
                text(
                    "insert into employee_projects (organization_id, employee_id, project_id) values (:o, :e, :p)"
                ),
                {"o": org, "e": new[e], "p": project},
            )
            await conn.execute(
                text(
                    "insert into hrms_salary_structures (organization_id, employee_code, employee_name, employee_id, basic_pay, allowances, effective_from, status) values (:o, :c, :c, :e, 60000, 15000, :d, 'active')"
                ),
                {"o": org, "c": f"SYN-{e}", "e": new[e], "d": TODAY - timedelta(days=300)},
            )
        for run, month, status, paid_at in (
            ("run_paid", first_of_month(-1), "paid", datetime.now(UTC) - timedelta(days=5)),
            ("run_open", first_of_month(), "approved", None),
        ):
            await conn.execute(
                text(
                    "insert into hrms_pay_runs (id, organization_id, pay_month, status, paid_at) values (:r, :o, :m, :s, :p)"
                ),
                {"r": new[run], "o": org, "m": month, "s": status, "p": paid_at},
            )
            for e in ("e1", "e2", "e3"):
                await conn.execute(
                    text(
                        "insert into hrms_payslips (organization_id, pay_run_id, employee_code, employee_name, employee_id, basic_pay, allowances, overtime_hours, overtime_pay, gross_pay, unpaid_leave_days, lop_deduction, other_deductions, net_pay) values (:o, :r, :c, :c, :e, 0, 0, 0, 0, 68000, 0, 0, 0, 68000)"
                    ),
                    {"o": org, "r": new[run], "c": f"SYN-{e}", "e": new[e]},
                )
        await conn.execute(
            text(
                'insert into marketing_plans (id, organization_id, project_id, sales_plan_id, month, currency, target, rates, pipeline, cycle_days, funnel, status) values (:i, :o, :p, :s, :m, \'INR\', 3, \'{"qualification": {"numerator": 3, "denominator": 10}, "visit": {"numerator": 1, "denominator": 4}, "attendance": {"numerator": 1, "denominator": 1}, "negotiation": {"numerator": 1, "denominator": 5}, "closing": {"numerator": 1, "denominator": 3}, "cancellation": "0"}\'::jsonb, \'{"qualified": 0, "completed_visits": 0, "negotiations": 0}\'::jsonb, 30, \'{"budget": "450000.00"}\'::jsonb, \'approved\')'
            ),
            {
                "i": new["plan"],
                "o": org,
                "p": project,
                "s": ids["sales_plan_id"],
                "m": first_of_month(1),
            },
        )
        await conn.execute(
            text(
                "insert into investments (organization_id, project_id, kind, source_name, amount, invested_on, interest_rate) values (:o, :p, 'loan', 'Synthetic Bank', 25000000, :d, 10.5)"
            ),
            {"o": org, "p": project, "d": TODAY - timedelta(days=120)},
        )
    await engine.dispose()
    async with httpx.AsyncClient(base_url=args.api.rstrip("/") + "/api/v1", timeout=120) as http:
        login = await http.post("/auth/login", json=cred["admin"])
        login.raise_for_status()
        headers = {
            "Authorization": f"Bearer {login.json()['access_token']}",
            "Idempotency-Key": uuid.uuid4().hex,
        }
        current = (await http.get(f"/projects/{project}/forecast-settings", headers=headers)).json()
        patch = await http.patch(
            f"/projects/{project}/forecast-settings",
            headers=headers,
            json={
                "expected_version": current["version"],
                "contractor_payment_days": 30,
                "restricted_cash_percent": "5.00",
            },
        )
        patch.raise_for_status()
    _ = pm
    print(
        f"Seeded contractor bills, labour, payroll, a loan and expenses for project {project}. Run: uv run python -m app.cli run-forecasts"
    )


if __name__ == "__main__":
    asyncio.run(main())
