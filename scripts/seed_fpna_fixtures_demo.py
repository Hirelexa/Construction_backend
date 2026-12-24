# ruff: noqa: ASYNC240 - a local seeding script: fixed SQL, printed output
"""The F03 and F11 acceptance projects, in a LOCAL database (synthetic, not a production integration).

    DATABASE_URL=postgresql+asyncpg://.../bonsai_demo ENVIRONMENT=local \\
      uv run python -m scripts.seed_fpna_fixtures_demo --credentials-file /private/tmp/claude-501/demo_credentials.json \\
      --out ../Implementation_References/RC4_runtime/f03-f11-synthetic.json

F03 ("F03 Budget Acceptance"): an active Marketing budget of Rs 1,20,00,000 a year (Rs 10,00,000 a month) on four
independent lines, for the fiscal year containing today. On the first line, in the fiscal year's first month:
Rs 6,00,000 paid expense, a separate Rs 1,00,000 unpaid contractor invoice, a Rs 1,00,000 unbilled labour-cost
commitment -> consumed 7, cleared 6, committed 1, transferable Rs 2,00,000. The other three lines have
nothing spent (independent lines for retain, surrender and redistribution tests).
F11 ("F11 Treasury Acceptance"): Rs 50 lakh opening, Rs 5 crore facility (through the API: draft, submit,
approve, activate), a Rs 2 crore draw with evidence (approved: financing, never revenue), a Rs 1 crore cleared
customer receipt -> Rs 3.5 crore before expenses, Rs 2 crore outstanding, Rs 3 crore undrawn.

Expense, contractor invoice, labour cost and the customer receipt are **isolated synthetic fixture rows** (the
record APIs for them belong to other modules or to RC5 procurement); no procurement integration is claimed.
The script reads every figure back through the API and refuses to write the ids file if any differs. One login
per account; the throttle is untouched. Refuses outside local/test.
"""

import argparse
import asyncio
import io
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import create_engine, create_session_factory
from app.db.tenancy import bind_tenant
from scripts.seed_planning_demo import ORG, guard
from scripts.throttle import retry_after

TODAY = datetime.now(UTC).date()
FY = date(TODAY.year if TODAY.month >= 4 else TODAY.year - 1, 4, 1)
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


async def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--api", default="http://127.0.0.1:8099")
    parser.add_argument("--credentials-file", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    url = guard(args.api)
    creds = json.loads(Path(args.credentials_file).read_text())
    http = httpx.AsyncClient(base_url=args.api.rstrip("/") + "/api/v1", timeout=180)
    tokens: dict[str, str] = {}

    async def call(
        who: str, method: str, tail: str, body: Any = None, params: Any = None, **kw: Any
    ) -> Any:
        if who not in tokens:
            for _ in range(30):  # the login throttle is respected: wait it out
                r = await http.post("/auth/login", json=creds[who])
                if r.status_code != 429:
                    break
                await asyncio.sleep(retry_after(r))
            r.raise_for_status()
            tokens[who] = r.json()["access_token"]
        r = await http.request(
            method,
            tail,
            json=body,
            params=params,
            headers={"Authorization": f"Bearer {tokens[who]}", "Idempotency-Key": uuid.uuid4().hex},
            **kw,
        )
        if r.status_code >= 300:
            raise SystemExit(f"{method} {tail} -> {r.status_code} {r.text[:300]}")
        return r.json() if r.content else None

    engine = create_engine(get_settings().model_copy(update={"database_url": url}))
    out: dict[str, Any] = {}

    async def sql(statement: str, **p: Any) -> Any:
        async with create_session_factory(engine)() as s:
            org = await s.scalar(text("select id from organizations where name = :n"), {"n": ORG})
            await bind_tenant(s, org)
            r = await s.execute(text(statement), {"o": org, **p})
            await s.commit()
            return r

    async def scalar(statement: str, **p: Any) -> Any:
        async with create_session_factory(engine)() as s:
            org = await s.scalar(text("select id from organizations where name = :n"), {"n": ORG})
            await bind_tenant(s, org)
            return await s.scalar(text(statement), {"o": org, **p})

    async def workflow(project: str, subject: str, role_id: uuid.UUID) -> None:
        flow = await call(
            "admin",
            "POST",
            f"/projects/{project}/approval-workflows",
            {"name": f"{subject} flow", "subject_type": subject, "status": "draft"},
        )
        await call(
            "admin",
            "POST",
            f"/projects/{project}/approval-levels",
            {
                "workflow_id": flow["id"],
                "level_order": 1,
                "name": "Checker",
                "approver_role_id": str(role_id),
            },
        )
        await call(
            "admin",
            "PUT",
            f"/projects/{project}/approval-workflows/{flow['id']}",
            {"name": f"{subject} flow", "subject_type": subject, "status": "active"},
        )

    async def workflows(project: str, subjects: tuple[str, ...]) -> None:
        for subject in subjects:
            role = uuid.uuid4()
            await sql(
                "insert into team_roles (id, organization_id, project_id, name) values (:i, :o, :p, :n)",
                i=role,
                p=project,
                n=f"{subject} approver",
            )
            for who in ("pm", "finance_head"):
                emp = await scalar(
                    "select e.id from employees e join users u on u.id = e.user_id where u.email = :e",
                    e=creds[who]["email"],
                )
                if emp is not None:
                    await sql(
                        "insert into team_members (id, organization_id, project_id, number, role_id, employee_id, allocation_percent, status) values (gen_random_uuid(), :o, :p, (select coalesce(max(number), 0) + 1 from team_members where project_id = :p), :r, :e, 100, 'active')",
                        p=project,
                        r=role,
                        e=emp,
                    )
            await workflow(project, subject, role)

    async def decide(
        project: str, base: str, rec: dict[str, Any], steps: tuple[str, ...]
    ) -> dict[str, Any]:
        for action in steps:
            who = "admin" if action in ("submit", "cancel") else "pm"
            body: dict[str, Any] = {
                "expected_version": rec["version"],
                "action": action,
                "reason": f"{action}: synthetic fixture",
            }
            if action in ("approve", "return", "reject"):
                body["approval_id"] = rec["approval_id"]
            rec = await call(
                who, "POST", f"/projects/{project}/fpna/{base}/{rec['id']}/actions", body
            )
        return dict(rec)

    admin_id = await scalar("select id from users where email = :e", e=creds["admin"]["email"])
    # ------------------------------------------------------------------------------------ F03
    p3 = (
        await call(
            "admin",
            "POST",
            "/projects",
            {"code": f"f03-{uuid.uuid4().hex[:4]}", "name": "F03 Budget Acceptance (synthetic)"},
        )
    )["id"]
    dept = await scalar(
        "select id from departments where organization_id = :o and name = 'Marketing' limit 1"
    )
    if dept is None:
        dept = uuid.uuid4()
        await sql(
            "insert into departments (id, organization_id, name) values (:i, :o, 'Marketing')",
            i=dept,
        )
    centre, cats = uuid.uuid4(), [uuid.uuid4() for _ in range(4)]
    await sql(
        "insert into cost_codes (id, organization_id, project_id, code, name, cost_type) values (:i, :o, :p, 'CC1', 'Marketing centre', 'direct')",
        i=centre,
        p=p3,
    )
    for n, c in enumerate(cats):
        await sql(
            "insert into cost_codes (id, organization_id, project_id, code, name, cost_type, parent_id) values (:i, :o, :p, :c, :n, 'direct', :par)",
            i=c,
            p=p3,
            c=f"MK{n + 1}",
            n=("Carry-forward line", "Redistribution line", "Retain line", "Surrender line")[n],
            par=centre,
        )
    await workflows(p3, ("fpna_budget", "fpna_adjustment"))
    lines = [
        {"key": str(uuid.uuid4()), "dimensions": {"department_id": str(dept), "cost_center_id": str(centre), "category_id": str(c)}, "annual": "12000000.00", "method": "equal", "months": []}
        for c in cats
    ]  # fmt: skip
    data = {
        "name": "Marketing FY budget (F03)",
        "fiscal_start": str(FY),
        "owner_id": str(admin_id),
        "currency": "INR",
        "policy": "approval",
        "lines": lines,
    }
    pv = await call("admin", "POST", f"/projects/{p3}/fpna/budgets/preview", data)
    plan = await call(
        "admin",
        "POST",
        f"/projects/{p3}/fpna/budgets",
        {"data": pv["normalized"], "digest": pv["digest"]},
    )
    plan = await decide(p3, "budgets", plan, ("submit", "approve", "activate"))
    await sql(
        "insert into fpna_source_mappings (id, organization_id, project_id, module, key_id, department_id, cost_center_id, category_id) values (gen_random_uuid(), :o, :p, :m, null, :d, :c, :t)",
        p=p3,
        m="expense",
        d=dept,
        c=centre,
        t=cats[0],
    )
    await sql(
        "insert into fpna_source_mappings (id, organization_id, project_id, module, key_id, department_id, cost_center_id, category_id) values (gen_random_uuid(), :o, :p, :m, null, :d, :c, :t)",
        p=p3,
        m="contractor",
        d=dept,
        c=centre,
        t=cats[0],
    )
    await sql(
        "insert into fpna_source_mappings (id, organization_id, project_id, module, key_id, department_id, cost_center_id, category_id) values (gen_random_uuid(), :o, :p, :m, null, :d, :c, :t)",
        p=p3,
        m="labour_cost",
        d=dept,
        c=centre,
        t=cats[0],
    )
    april = FY.replace(day=10)
    head = await scalar("select id from expense_heads where organization_id = :o limit 1")
    if head is None:
        head = uuid.uuid4()
        await sql(
            "insert into expense_heads (id, organization_id, name, kind) values (:h, :o, 'Site', 'operating')",
            h=head,
        )
    await sql(
        "insert into expenses (organization_id, project_id, head_id, amount, expense_date, payee, origin, reference) values (:o, :p, :h, 600000, :d, 'Synthetic vendor (F03 paid)', 'manual', :r)",
        p=p3,
        h=head,
        d=april,
        r=f"F03-PAID-{uuid.uuid4().hex[:6]}",
    )
    contractor, wo, mr = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await sql(
        "insert into labour_contractors (id, organization_id, name, trade) values (:c, :o, :n, 'civil')",
        c=contractor,
        n=f"Synthetic contractor F03 {uuid.uuid4().hex[:5]}",
    )
    await sql(
        "insert into contractor_work_orders (id, organization_id, work_order_no, contractor_id, project_id, start_date, status) values (:w, :o, :n, :c, :p, :d, 'active')",
        w=wo,
        c=contractor,
        p=p3,
        d=april,
        n=f"WO-F03-{uuid.uuid4().hex[:5]}",
    )
    await sql(
        "insert into contractor_invoices (id, organization_id, invoice_no, contractor_id, work_order_id, period_start, period_end, amount, net_amount, status, submitted_by_account) values (:i, :o, :n, :c, :w, :s, :e, 100000, 100000, 'approved', :u)",
        i=uuid.uuid4(),
        n=f"B-F03-{uuid.uuid4().hex[:5]}",
        c=contractor,
        w=wo,
        s=FY,
        e=FY.replace(day=28),
        u=admin_id,
    )
    await sql(
        "insert into muster_rolls (id, organization_id, project_id, work_date, total_wage) values (:m, :o, :p, :d, 1)",
        m=mr,
        p=p3,
        d=april,
    )
    await sql(
        "insert into labour_cost_entries (organization_id, project_id, work_order_id, muster_roll_id, period, regular_wages, overtime_wages, total) values (:o, :p, :w, :m, :d, 100000, 0, 100000)",
        p=p3,
        w=wo,
        m=mr,
        d=FY,
    )
    await sql(
        "insert into forecast_settings (organization_id, project_id, contractor_payment_days) values (:o, :p, 0)",
        p=p3,
    )
    use = await call(
        "admin",
        "GET",
        f"/projects/{p3}/fpna/utilization",
        params={
            "scope": "project",
            "start": str(FY),
            "end": str(FY.replace(day=28)),
            "plan_id": plan["id"],
        },
    )
    rows = {r["line_key"]: r for r in use["items"]}
    first = rows[lines[0]["key"]]
    want = ("1000000.00", "700000.00", "100000.00", "600000.00", "200000.00")
    got = (
        first["revised"],
        first["consumed"],
        first["open_commitments"],
        first["cleared_cash"],
        first["transferable"],
    )
    if got != want:
        raise SystemExit(f"unexpected F03 figures: {got}")
    out["f03"] = {"project_id": p3, "plan_id": plan["id"], "plan_version": plan["version"], "fiscal_start": str(FY), "month": f"{FY:%Y-%m}", "next_month": f"{FY.replace(month=5):%Y-%m}", "annual_per_line": "12000000.00", "monthly_per_line": "1000000.00", "lines": {"carry_forward": lines[0]["key"], "redistribute": lines[1]["key"], "retain": lines[2]["key"], "surrender": lines[3]["key"]}, "line_1_consumed": "700000.00", "line_1_committed": "100000.00", "line_1_cleared": "600000.00", "line_1_transferable": "200000.00", "other_lines_transferable": "1000000.00", "fixture_note": "expense, contractor invoice and labour cost rows are isolated synthetic fixtures; no procurement source is used"}  # fmt: skip
    # ------------------------------------------------------------------------------------ F11
    p11 = (
        await call(
            "admin",
            "POST",
            "/projects",
            {"code": f"f11-{uuid.uuid4().hex[:4]}", "name": "F11 Treasury Acceptance (synthetic)"},
        )
    )["id"]
    account = await call(
        "admin",
        "POST",
        f"/projects/{p11}/bank-accounts",
        {
            "name": "F11 escrow (synthetic)",
            "bank_name": "Synthetic Bank",
            "account_last4": "1111",
            "account_type": "current",
            "opening_balance": "5000000.00",
            "opening_date": str(TODAY - timedelta(days=100)),
        },
    )
    lender = await scalar(
        "select id from fpna_lenders where organization_id = :o and name = 'State Bank (synthetic)'"
    )
    if lender is None:
        lender = uuid.uuid4()
        await sql(
            "insert into fpna_lenders (id, organization_id, name) values (:i, :o, 'State Bank (synthetic)')",
            i=lender,
        )
    await workflows(p11, ("fpna_facility", "fpna_debt_event"))
    terms = {"lender_id": str(lender), "reference": f"F11-{uuid.uuid4().hex[:6]}", "purpose": "Construction finance (synthetic)", "sanctioned": "50000000.00", "currency": "INR", "annual_rate": "0.100000", "term_months": 60, "first_due": str(TODAY + timedelta(days=30)), "method": "emi", "moratorium_months": 0, "interest_treatment": "pay", "fees": "0.00"}  # fmt: skip
    fac = await call("admin", "POST", f"/projects/{p11}/fpna/facilities", terms)
    fac = await decide(p11, "facilities", fac, ("submit", "approve", "activate"))
    up = await call(
        "admin",
        "POST",
        f"/projects/{p11}/fpna/facilities/{fac['id']}/evidence",
        files={"file": ("draw.pdf", io.BytesIO(PDF + uuid.uuid4().bytes), "application/pdf")},
    )
    evidence = up["document_id"]
    event_body = {"expected_version": fac["version"], "kind": "draw", "on": str(TODAY), "principal": "20000000.00", "interest": "0.00", "fees": "0.00", "reference": f"UTR-F11-{uuid.uuid4().hex[:6]}", "evidence_id": evidence, "reason": "Synthetic first draw"}  # fmt: skip
    event: dict[str, Any] = {}
    for _ in range(12):  # the worker scans the file within a pass or two
        r = await http.post(
            f"/projects/{p11}/fpna/facilities/{fac['id']}/events",
            json=event_body,
            headers={
                "Authorization": f"Bearer {tokens['admin']}",
                "Idempotency-Key": uuid.uuid4().hex,
            },
        )
        if r.status_code == 201:
            event = r.json()
            break
        await asyncio.sleep(retry_after(r))
    if not event:
        raise SystemExit(f"the draw was not accepted: {r.status_code} {r.text[:200]}")
    event = await decide(p11, "debt-events", event, ("submit", "approve"))
    receipt = uuid.uuid4()
    src = {
        "module": "sales",
        "entity_type": "manual",
        "entity_id": str(uuid.uuid4()),
        "project_id": p11,
        "version": 1,
        "reference": "F11 customer receipt (synthetic, cleared)",
        "hint": "booking",
    }
    await sql(
        "insert into fpna_cash (id, organization_id, project_id, obligation_key, source, direction, class, stage, amount, remaining, due_on, cleared_on, forecast_on, digest) values (:i, :o, :p, 'assumption:f11-receipt', cast(:s as jsonb), 'in', 'operating', 'cleared', 10000000, 0, :d, :d, :d, 'f11')",
        i=receipt,
        p=p11,
        s=json.dumps(src),
        d=TODAY,
    )
    job = await call(
        "admin",
        "POST",
        f"/projects/{p11}/fpna/forecasts/run",
        {
            "scope": "project",
            "as_of": str(TODAY),
            "start": str(TODAY.replace(day=1)),
            "months": 3,
            "grain": "month",
            "opening_source_id": account["id"],
            "reserve": "0.00",
            "include_financing": True,
        },
    )
    state: dict[str, Any] = {}
    for _ in range(40):
        state = await call("admin", "GET", f"/projects/{p11}/fpna/jobs/{job['id']}")
        if state["state"] in ("succeeded", "failed"):
            break
        await asyncio.sleep(5)
    forecast = await call("admin", "GET", f"/projects/{p11}/fpna/forecasts/{state['result_id']}")
    per = forecast["periods"]
    before = (
        D(per[0]["opening"])
        + sum((D(p["collected"]) for p in per), D(0))
        + sum((D(p["financing_in"]) for p in per), D(0))
    )
    fac_now = await call("admin", "GET", f"/projects/{p11}/fpna/facilities/{fac['id']}")
    revenue = await call(
        "admin",
        "GET",
        f"/projects/{p11}/fpna/overview",
        params={
            "start": str(TODAY.replace(day=1)),
            "end": str(TODAY.replace(day=28)),
            "scope": "project",
            "as_of": str(TODAY),
        },
    )
    figures = (
        str(before),
        fac_now["principal_outstanding"],
        fac_now["undrawn"],
        fac_now["drawn"],
        revenue["recognized_revenue"],
    )
    if figures != ("35000000.00", "20000000.00", "30000000.00", "20000000.00", None):
        raise SystemExit(f"unexpected F11 figures: {figures}")
    out["f11"] = {"project_id": p11, "bank_account_id": account["id"], "facility_id": fac["id"], "facility_reference": terms["reference"], "draw_event_id": event["id"], "forecast_id": state["result_id"], "opening": "5000000.00", "sanctioned": "50000000.00", "cleared_draw": "20000000.00", "cleared_customer_receipt": "10000000.00", "cash_before_expenses": "35000000.00", "outstanding": "20000000.00", "undrawn": "30000000.00", "recognized_revenue": None, "classification": "the draw is financing_in (never revenue); the receipt is a customer collection", "fixture_note": "the customer receipt row is an isolated synthetic fixture; the facility, draw and approvals went through the API"}  # fmt: skip
    await engine.dispose()
    Path(args.out).write_text(json.dumps(out, indent=1))
    print(
        f"F03 project {p3}: consumed 7 / committed 1 / cleared 6 / transferable 2 lakh. F11 project {p11}: 3.5 crore before expenses, 2 crore outstanding, 3 crore undrawn."
    )


if __name__ == "__main__":
    asyncio.run(main())
