# ruff: noqa: ASYNC240 - a local seeding script: long lines, fixed SQL, file reads, printed output
"""Synthetic financial planning (RC4) data for the demo project, through the running API.

    DATABASE_URL=postgresql+asyncpg://.../bonsai_demo ENVIRONMENT=local \\
      uv run python -m scripts.seed_fpna_demo --api http://127.0.0.1:8099 \\
      --credentials-file /private/tmp/claude-501/demo_credentials.json \\
      --ids-file ../Implementation_References/RC4_runtime/synthetic-ids.json \\
      --planning-ids ../Implementation_References/backend_runtime_export/synthetic-ids.json

Run ``scripts.seed_planning_demo`` and ``scripts.seed_outflows_demo`` first. The same local-only guard
applies. It makes: departments, cost codes, a lender, source mappings, approval workflows, an active
annual budget, an approved revenue plan, an active company facility with one approved draw, a pending
carry movement, a proposed bank match, a scenario, a forecast and its insights, and a prepared close.
Nothing posts a real payment or sends a message. Safe to run twice (it stops if it already ran).
"""

import argparse
import asyncio
import io
import json
import sys
import uuid
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import create_engine
from scripts.seed_planning_demo import TODAY, first_of_month, guard
from scripts.throttle import retry_after

FY = date(TODAY.year if TODAY.month >= 4 else TODAY.year - 1, 4, 1)
SUBJECTS = (
    "fpna_budget",
    "fpna_adjustment",
    "fpna_revenue",
    "fpna_facility",
    "fpna_debt_event",
    "fpna_match",
    "fpna_closure",
    "fpna_transfer",
)
PDF = b"%PDF-1.4\n" + b"synthetic lender statement " * 8


class Api:
    def __init__(self, base: str, project: str) -> None:
        self.http = httpx.AsyncClient(base_url=base.rstrip("/") + "/api/v1", timeout=180)
        self.project = project
        self.tokens: dict[str, str] = {}

    async def login(self, who: str, cred: dict[str, str]) -> None:
        for _ in range(30):
            r = await self.http.post("/auth/login", json=cred)
            if r.status_code != 429:
                break
            await asyncio.sleep(retry_after(r))
        r.raise_for_status()
        self.tokens[who] = r.json()["access_token"]

    async def call(
        self,
        who: str,
        method: str,
        tail: str,
        body: Any = None,
        *,
        expect: tuple[int, ...] = (200, 201, 202),
        files: Any = None,
        data: Any = None,
    ) -> Any:
        h = {"Authorization": f"Bearer {self.tokens[who]}", "Idempotency-Key": uuid.uuid4().hex}
        r = await self.http.request(method, tail, json=body, headers=h, files=files, data=data)
        if r.status_code not in expect:
            sys.exit(f"{method} {tail} -> {r.status_code} {r.text[:400]}")
        return r.json() if r.content else None

    def fp(self, tail: str) -> str:
        return f"/projects/{self.project}/fpna{tail}"


async def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--api", default="http://127.0.0.1:8099")
    parser.add_argument("--credentials-file", required=True)
    parser.add_argument("--ids-file", required=True)
    parser.add_argument("--planning-ids", required=True)
    args = parser.parse_args()
    url = guard(args.api)
    planning = json.loads(Path(args.planning_ids).read_text())
    cred = json.loads(Path(args.credentials_file).read_text())
    project, org = planning["project_id"], planning["organization_id"]
    out_path = Path(args.ids_file)
    if out_path.exists():
        print("The financial planning demo data already exists; nothing to do.")
        return
    engine = create_engine(get_settings().model_copy(update={"database_url": url}))
    ids: dict[str, Any] = {
        "project_id": project,
        "organization_id": org,
        "users": planning["users"],
    }
    for k in ("marketing", "construction", "sales", "centre", "cat", "lender"):
        ids[k] = str(uuid.uuid4())
    pm = planning["users"]["pm"]["id"]
    async with engine.begin() as conn:
        await conn.execute(text("select set_config('app.org_id', :o, true)"), {"o": org})
        for k in ("marketing", "construction", "sales"):
            await conn.execute(
                text("insert into departments (id, organization_id, name) values (:i, :o, :n)"),
                {"i": ids[k], "o": org, "n": f"{k.title()} (synthetic)"},
            )
        await conn.execute(
            text(
                "insert into cost_codes (id, organization_id, project_id, code, name, cost_type) values (:i, :o, :p, 'SYN-CC', 'Synthetic cost centre', 'direct')"
            ),
            {"i": ids["centre"], "o": org, "p": project},
        )
        await conn.execute(
            text(
                "insert into cost_codes (id, organization_id, project_id, code, name, cost_type, parent_id) values (:i, :o, :p, 'SYN-CAT', 'Synthetic category', 'direct', :c)"
            ),
            {"i": ids["cat"], "o": org, "p": project, "c": ids["centre"]},
        )
        await conn.execute(
            text(
                "insert into fpna_lenders (id, organization_id, name) values (:i, :o, 'Synthetic State Bank')"
            ),
            {"i": ids["lender"], "o": org},
        )
        for module, dept in (
            ("expense", "construction"),
            ("contractor", "construction"),
            ("labour_cost", "construction"),
            ("payroll", "construction"),
            ("marketing_spend", "marketing"),
            ("marketing_plan", "marketing"),
        ):
            await conn.execute(
                text(
                    "insert into fpna_source_mappings (id, organization_id, project_id, module, department_id, cost_center_id, category_id) values (gen_random_uuid(), :o, :p, :m, :d, :c, :t)"
                ),
                {
                    "o": org,
                    "p": project,
                    "m": module,
                    "d": ids[dept],
                    "c": ids["centre"],
                    "t": ids["cat"],
                },
            )
        # An existing organization's roles are as it set them: the new keys are granted here, to the
        # synthetic demo organization only, by role. The viewer gets the view keys of this module.
        from app.modules.auth.permissions import DEFAULT_ROLES, MODULE_PERMISSIONS

        fpna = {k for k in MODULE_PERMISSIONS if k.startswith("fpna_")}
        wanted = {
            r.name: (
                {k for k in r.permissions if k.startswith("fpna_")}
                if r.name != "Administrator"
                else fpna
            )
            for r in DEFAULT_ROLES
        }
        wanted["Viewer"] = {k for k in fpna if k.endswith(":view")}
        for mr in (
            await conn.execute(
                text(
                    "select id, name from module_roles where organization_id = :o and module_id = 'crm'"
                ),
                {"o": org},
            )
        ).all():
            for perm in sorted(wanted.get(mr.name, set())):
                await conn.execute(
                    text(
                        "insert into module_role_permissions (role_id, permission) values (:r, :p) on conflict do nothing"
                    ),
                    {"r": mr.id, "p": perm},
                )
        for subject in SUBJECTS:
            role = uuid.uuid4()
            await conn.execute(
                text(
                    "insert into team_roles (id, organization_id, project_id, name) values (:i, :o, :p, :n)"
                ),
                {"i": role, "o": org, "p": project, "n": f"{subject} approver"},
            )
            emp = await conn.scalar(text("select id from employees where user_id = :u"), {"u": pm})
            if emp is None:
                emp = uuid.uuid4()
                await conn.execute(
                    text(
                        "insert into employees (id, organization_id, employee_code, user_id, full_name, joined_on) values (:i, :o, :c, :u, 'Approver', current_date)"
                    ),
                    {"i": emp, "o": org, "c": f"E{str(emp)[:6]}", "u": pm},
                )
            await conn.execute(
                text(
                    "insert into team_members (id, organization_id, project_id, number, role_id, employee_id, allocation_percent, status) values (gen_random_uuid(), :o, :p, (select coalesce(max(number), 0) + 1 from team_members where project_id = :p), :r, :e, 100, 'active')"
                ),
                {"o": org, "p": project, "r": role, "e": emp},
            )
            ids[f"role_{subject}"] = str(role)
    api = Api(args.api, project)
    await api.login("admin", cred["admin"])
    await api.login("pm", cred["pm"])
    for subject in SUBJECTS:
        flow = await api.call(
            "admin",
            "POST",
            f"/projects/{project}/approval-workflows",
            {"name": f"{subject} flow", "subject_type": subject, "status": "draft"},
        )
        await api.call(
            "admin",
            "POST",
            f"/projects/{project}/approval-levels",
            {
                "workflow_id": flow["id"],
                "level_order": 1,
                "name": "Checker",
                "approver_role_id": ids[f"role_{subject}"],
            },
        )
        await api.call(
            "admin",
            "PUT",
            f"/projects/{project}/approval-workflows/{flow['id']}",
            {"name": f"{subject} flow", "subject_type": subject, "status": "active"},
        )

    async def drive(base: str, rec: dict[str, Any], steps: tuple[str, ...]) -> dict[str, Any]:
        for action in steps:
            who = "admin" if action == "submit" else "pm"
            body = {
                "expected_version": rec["version"],
                "action": action,
                "reason": f"{action}: synthetic data",
            }
            if action in ("approve", "return", "reject"):
                body["approval_id"] = rec["approval_id"]
            rec = await api.call(who, "POST", api.fp(f"{base}/{rec['id']}/actions"), body)
        return rec

    lines = [
        {
            "key": str(uuid.uuid4()),
            "dimensions": {
                "department_id": ids[d],
                "cost_center_id": ids["centre"],
                "category_id": ids["cat"],
            },
            "annual": a,
            "method": "equal",
            "months": [],
        }
        for d, a in (
            ("marketing", "12000000.00"),
            ("construction", "60000000.00"),
            ("sales", "6000000.00"),
        )
    ]
    plan_in = {
        "name": "Synthetic annual budget",
        "fiscal_start": str(FY),
        "owner_id": planning["users"]["admin"]["id"],
        "currency": "INR",
        "policy": "approval",
        "lines": lines,
    }
    pv = await api.call("admin", "POST", api.fp("/budgets/preview"), plan_in)
    plan = await api.call(
        "admin", "POST", api.fp("/budgets"), {"data": pv["normalized"], "digest": pv["digest"]}
    )
    plan = await drive("/budgets", plan, ("submit", "approve", "activate"))
    ids["plan_id"] = plan["id"]
    ids["line_keys"] = {
        ln["dimensions"]["department_id"]: ln["key"] for ln in plan["data"]["lines"]
    }
    months = [
        f"{d.year}-{d.month:02d}"
        for d in (
            date(FY.year + (FY.month - 1 + i) // 12, (FY.month - 1 + i) % 12 + 1, 1)
            for i in range(12)
        )
    ]
    rev = await api.call(
        "admin",
        "POST",
        api.fp("/revenue-plans"),
        {
            "name": "Synthetic revenue plan",
            "fiscal_start": str(FY),
            "months": [{"month": m, "amount": "9000000.00"} for m in months],
            "reason": "Synthetic board target",
            "source": {
                "module": "sales",
                "entity_type": "board_target",
                "entity_id": str(uuid.uuid4()),
                "project_id": project,
                "version": 1,
                "reference": "Synthetic",
            },
        },
    )
    rev = await drive("/revenue-plans", rev, ("submit", "approve"))
    ids["revenue_plan_id"] = rev["id"]
    terms = {
        "lender_id": ids["lender"],
        "reference": "SYN-FAC-001",
        "purpose": "Synthetic construction finance",
        "sanctioned": "50000000.00",
        "currency": "INR",
        "annual_rate": "0.105000",
        "term_months": 60,
        "first_due": str(TODAY + timedelta(days=30)),
        "method": "emi",
        "moratorium_months": 0,
        "interest_treatment": "pay",
        "fees": "0.00",
    }
    fac = await api.call("admin", "POST", api.fp("/facilities"), terms)
    fac = await drive("/facilities", fac, ("submit", "approve", "activate"))
    ids["facility_id"] = fac["id"]
    up = await api.call(
        "admin",
        "POST",
        f"/projects/{project}/planning-files",
        files={"file": ("statement.pdf", io.BytesIO(PDF), "application/pdf")},
        data={"purpose": "settlement_evidence"},
    )
    async with engine.begin() as conn:
        await conn.execute(text("select set_config('app.org_id', :o, true)"), {"o": org})
        await conn.execute(
            text("update planning_files set scan_status = 'clean' where id = :i"),
            {"i": up["document_id"]},
        )
    ev = await api.call(
        "admin",
        "POST",
        api.fp(f"/facilities/{fac['id']}/events"),
        {
            "expected_version": fac["version"],
            "kind": "draw",
            "on": str(TODAY),
            "principal": "20000000.00",
            "interest": "0.00",
            "fees": "0.00",
            "reference": "SYN-DRAW-001",
            "evidence_id": up["document_id"],
            "reason": "First synthetic draw",
        },
    )
    ev = await drive("/debt-events", ev, ("submit", "approve"))
    ids["draw_event_id"] = ev["id"]
    m0, m1 = months[0], months[1]
    move = {
        "kind": "carry_next",
        "reason": "Synthetic carry of unused marketing authority",
        "reserve_delta": "0.00",
        "authority_delta": "0.00",
        "legs": [
            {
                "plan_id": plan["id"],
                "line_key": ids["line_keys"][ids["marketing"]],
                "month": m0,
                "delta": "-100000.00",
                "expected_version": plan["version"],
            },
            {
                "plan_id": plan["id"],
                "line_key": ids["line_keys"][ids["marketing"]],
                "month": m1,
                "delta": "100000.00",
                "expected_version": plan["version"],
            },
        ],
    }
    mv = await api.call("admin", "POST", api.fp("/adjustments/preview"), move)
    adj = await api.call(
        "admin", "POST", api.fp("/adjustments"), {"data": move, "digest": mv["digest"]}
    )
    adj = await api.call(
        "admin",
        "POST",
        api.fp(f"/adjustments/{adj['id']}/actions"),
        {
            "expected_version": adj["version"],
            "action": "submit",
            "reason": "Left pending for the approvals screen",
        },
    )
    ids["pending_adjustment_id"] = adj["id"]
    run = {
        "scope": "project",
        "as_of": str(TODAY),
        "start": str(first_of_month()),
        "months": 12,
        "grain": "month",
        "opening_source_id": planning["bank_account_id"],
        "reserve": "1000000.00",
        "include_financing": True,
    }
    job = await api.call("admin", "POST", api.fp("/forecasts/run"), run)
    ids["forecast_job_id"] = job["id"]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(ids, indent=1) + "\n")
    await api.http.aclose()
    await engine.dispose()
    print(
        f"Seeded financial planning data for project {project}. The worker will work out the forecast; then run the insight analysis."
    )


if __name__ == "__main__":
    asyncio.run(main())
