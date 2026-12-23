# ruff: noqa: ASYNC240 - a local seeding script: fixed SQL, printed output
"""Synthetic transfers between two projects for the financial planning demo, in a LOCAL database.

    DATABASE_URL=postgresql+asyncpg://.../bonsai_demo ENVIRONMENT=local \\
      uv run python -m scripts.seed_fpna_transfers_demo --credentials-file /private/tmp/claude-501/demo_credentials.json \\
      --ids-file ../Implementation_References/RC4_runtime/synthetic-ids.json

Grants the transfer keys to the synthetic organization's roles only, adds the approval workflow, makes a
second synthetic project with a bank account, and creates one transfer through the API (requested by the
accounts maker, approved by the Finance Head, recorded). No money moves; refuses outside local/test.
"""

import argparse
import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import create_engine, create_session_factory
from app.db.tenancy import bind_tenant
from scripts.seed_planning_demo import ORG, guard

TODAY = datetime.now(UTC).date()
GRANTS = {
    "Administrator": ("view", "create", "act", "record", "reverse"),
    "Project manager": ("view", "create", "act", "record", "reverse"),
    "Finance": ("view", "act", "record", "reverse"),
    "Accounts": ("view", "create", "record"),
    "Marketing": ("view",),
    "Viewer": ("view",),
}


async def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--api", default="http://127.0.0.1:8099")
    parser.add_argument("--credentials-file", required=True)
    parser.add_argument("--ids-file", required=True)
    args = parser.parse_args()
    url = guard(args.api)
    creds = json.loads(Path(args.credentials_file).read_text())
    ids = json.loads(Path(args.ids_file).read_text())
    project = ids["project_id"]
    role: uuid.UUID = uuid.uuid4()
    engine = create_engine(get_settings().model_copy(update={"database_url": url}))
    async with create_session_factory(engine)() as session:
        org = await session.scalar(text("select id from organizations where name = :n"), {"n": ORG})
        await bind_tenant(session, org)
        for role_name, actions in GRANTS.items():
            rid = await session.scalar(
                text(
                    "select id from module_roles where organization_id = :o and module_id = 'crm' and name = :n"
                ),
                {"o": org, "n": role_name},
            )
            for action in actions:
                await session.execute(
                    text(
                        "insert into module_role_permissions (role_id, permission) values (:r, :p) on conflict do nothing"
                    ),
                    {"r": rid, "p": f"fpna_fundtransfer:{action}"},
                )
        have = await session.scalar(
            text(
                "select 1 from approval_workflows where project_id = :p and subject_type = 'fpna_transfer'"
            ),
            {"p": project},
        )
        if have is None:
            await session.execute(
                text(
                    "insert into team_roles (id, organization_id, project_id, name) values (:i, :o, :p, 'fpna_transfer approver')"
                ),
                {"i": role, "o": org, "p": project},
            )
            for who in ("pm", "finance_head"):
                emp = await session.scalar(
                    text(
                        "select e.id from employees e join users u on u.id = e.user_id where u.email = :e"
                    ),
                    {"e": creds[who]["email"]},
                )
                if emp is not None:
                    await session.execute(
                        text(
                            "insert into team_members (id, organization_id, project_id, number, role_id, employee_id, allocation_percent, status) values (gen_random_uuid(), :o, :p, (select coalesce(max(number), 0) + 1 from team_members where project_id = :p), :r, :e, 100, 'active')"
                        ),
                        {"o": org, "p": project, "r": role, "e": emp},
                    )
        await session.commit()
    await engine.dispose()
    http = httpx.AsyncClient(base_url=args.api.rstrip("/") + "/api/v1", timeout=120)
    tokens: dict[str, str] = {}

    async def call(
        who: str, method: str, tail: str, body: Any = None, expect: tuple[int, ...] = (200, 201)
    ) -> Any:
        if who not in tokens:
            for _ in range(30):
                r = await http.post("/auth/login", json=creds[who])
                if r.status_code != 429:
                    break
                await asyncio.sleep(10)
            r.raise_for_status()
            tokens[who] = r.json()["access_token"]
        r = await http.request(
            method,
            tail,
            json=body,
            headers={"Authorization": f"Bearer {tokens[who]}", "Idempotency-Key": uuid.uuid4().hex},
        )
        if r.status_code not in expect:
            raise SystemExit(f"{method} {tail} -> {r.status_code} {r.text[:300]}")
        return r.json() if r.content else None

    if have is None:
        flow = await call(
            "admin",
            "POST",
            f"/projects/{project}/approval-workflows",
            {"name": "fpna_transfer flow", "subject_type": "fpna_transfer", "status": "draft"},
        )
        await call(
            "admin",
            "POST",
            f"/projects/{project}/approval-levels",
            {
                "workflow_id": flow["id"],
                "level_order": 1,
                "name": "Checker",
                "approver_role_id": str(role),
            },
        )
        await call(
            "admin",
            "PUT",
            f"/projects/{project}/approval-workflows/{flow['id']}",
            {"name": "fpna_transfer flow", "subject_type": "fpna_transfer", "status": "active"},
        )
    other = await call(
        "admin",
        "POST",
        "/projects",
        {"code": f"birch-{uuid.uuid4().hex[:4]}", "name": "Birch (synthetic)"},
    )
    dest = await call(
        "admin",
        "POST",
        f"/projects/{other['id']}/bank-accounts",
        {
            "name": "Birch escrow (synthetic)",
            "bank_name": "Synthetic Bank",
            "account_last4": "7777",
            "account_type": "current",
            "opening_balance": "1000000.00",
            "opening_date": str(TODAY - timedelta(days=90)),
        },
    )
    source = await call("admin", "GET", f"/projects/{project}/bank-accounts")
    source_id = (source["items"] if isinstance(source, dict) else source)[0]["id"]
    base = f"/projects/{project}/fpna/transfers"
    t = await call(
        "accounts",
        "POST",
        base,
        {
            "destination_project_id": other["id"],
            "source_account_id": source_id,
            "destination_account_id": dest["id"],
            "amount": "500000.00",
            "currency": "INR",
            "transfer_date": str(TODAY),
            "reference": f"SYN-TRF-{uuid.uuid4().hex[:6]}",
            "reason": "Synthetic transfer for UAT",
        },
    )
    t = await call(
        "accounts",
        "POST",
        f"{base}/{t['id']}/actions",
        {"expected_version": t["version"], "action": "submit", "reason": "Please approve"},
    )
    t = await call(
        "finance_head",
        "POST",
        f"{base}/{t['id']}/actions",
        {
            "expected_version": t["version"],
            "action": "approve",
            "reason": "Approved",
            "approval_id": t["approval_id"],
        },
    )
    t = await call(
        "accounts",
        "POST",
        f"{base}/{t['id']}/record",
        {
            "expected_version": t["version"],
            "executed_on": str(TODAY),
            "external_reference": "SYN-UTR-0001",
            "reason": "Synthetic bank advice",
        },
    )
    ids["transfer_id"], ids["transfer_destination_project_id"] = t["id"], other["id"]
    Path(args.ids_file).write_text(json.dumps(ids, indent=1))
    print(f"A synthetic transfer {t['reference']} is recorded ({t['status']}).")


if __name__ == "__main__":
    asyncio.run(main())
