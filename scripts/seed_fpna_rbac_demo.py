# ruff: noqa: ASYNC240 - a local seeding script: fixed SQL, printed output
"""Role set-up for the financial planning demo (RC4.3), in a LOCAL database.

    DATABASE_URL=postgresql+asyncpg://.../bonsai_demo ENVIRONMENT=local \\
      uv run python -m scripts.seed_fpna_rbac_demo --credentials-file /private/tmp/claude-501/demo_credentials.json \\
      --ids-file ../Implementation_References/RC4_runtime/synthetic-ids.json

* Accounts (the maker) may also send bank matches (`fpna_bank:submit`), never decide them.
* Finance (the Finance Head and, here, the Accounts Checker) may see every department
  (`fpna_access:all_departments`) and decide.
* Marketing (the Marketing Head) may send budgets and budget movements; their department scope is set
  through the application's own API (the Marketing department, on the demo project: a department on every
  project needs a second person's approval, see RC4.3.2).
  through the application's own API (the Marketing department only).
* The Accounts Checker moves to the Finance role and joins the approval teams beside the project manager
  and the Finance Head, so the maker and the checker are different people with different grants.
Synthetic organization only; existing roles elsewhere are never changed. Refuses outside local/test.
"""

import argparse
import asyncio
import json
import uuid
from pathlib import Path

import httpx
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import create_engine, create_session_factory
from app.db.tenancy import bind_tenant
from scripts.seed_planning_demo import ORG, guard

GRANTS = {
    "Accounts": ("fpna_bank:submit", "fpna_budget:submit", "fpna_transfer:submit"),
    "Finance": (
        "fpna_access:all_departments", "fpna_bank:view", "fpna_bank:match", "fpna_bank:submit",
        "fpna_bank:act", "fpna_budget:submit", "fpna_transfer:submit", "fpna_fundtransfer:view",
    ),
    "Marketing": ("fpna_budget:submit", "fpna_transfer:submit"),
}  # fmt: skip


async def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--api", default="http://127.0.0.1:8099")
    parser.add_argument("--credentials-file", required=True)
    parser.add_argument("--ids-file", required=True)
    args = parser.parse_args()
    url = guard(args.api)
    creds = json.loads(Path(args.credentials_file).read_text())
    ids = json.loads(Path(args.ids_file).read_text())
    engine = create_engine(get_settings().model_copy(update={"database_url": url}))
    async with create_session_factory(engine)() as session:
        org = await session.scalar(text("select id from organizations where name = :n"), {"n": ORG})
        await bind_tenant(session, org)
        roles: dict[str, uuid.UUID] = {}
        for name, keys in GRANTS.items():
            rid = await session.scalar(
                text(
                    "select id from module_roles where organization_id = :o and module_id = 'crm' and name = :n"
                ),
                {"o": org, "n": name},
            )
            roles[name] = rid
            for key in keys:
                await session.execute(
                    text(
                        "insert into module_role_permissions (role_id, permission) values (:r, :p) on conflict do nothing"
                    ),
                    {"r": rid, "p": key},
                )
        # the Accounts Checker holds the Finance role (the decision grants), not the maker's
        await session.execute(
            text(
                "update module_memberships set role_id = :r where organization_id = :o and module_id = 'crm' and account_id = (select id from accounts where email = :e)"
            ),
            {"r": roles["Finance"], "o": org, "e": creds["accounts_checker"]["email"]},
        )
        user = await session.scalar(
            text("select id from users where email = :e"), {"e": creds["accounts_checker"]["email"]}
        )
        emp = await session.scalar(text("select id from employees where user_id = :u"), {"u": user})
        if emp is None:
            emp = uuid.uuid4()
            await session.execute(
                text(
                    "insert into employees (id, organization_id, employee_code, user_id, full_name, joined_on) values (:i, :o, :c, :u, 'Accounts Checker', current_date)"
                ),
                {"i": emp, "o": org, "c": f"E{str(emp)[:6]}", "u": user},
            )
        teams = (
            await session.execute(
                text(
                    "select id, project_id from team_roles where organization_id = :o and name like 'fpna_% approver'"
                ),
                {"o": org},
            )
        ).all()
        for r in teams:
            have = await session.scalar(
                text("select 1 from team_members where role_id = :r and employee_id = :e"),
                {"r": r.id, "e": emp},
            )
            if have is None:
                await session.execute(
                    text(
                        "insert into team_members (id, organization_id, project_id, number, role_id, employee_id, allocation_percent, status) values (gen_random_uuid(), :o, :p, (select coalesce(max(number), 0) + 1 from team_members where project_id = :p), :r, :e, 100, 'active')"
                    ),
                    {"o": org, "p": r.project_id, "r": r.id, "e": emp},
                )
        head_user = await session.scalar(
            text("select id from users where email = :e"), {"e": creds["marketing_head"]["email"]}
        )
        await session.commit()
    await engine.dispose()
    http = httpx.AsyncClient(base_url=args.api.rstrip("/") + "/api/v1", timeout=60)
    login = await http.post("/auth/login", json=creds["admin"])
    login.raise_for_status()
    got = await http.post(
        f"/projects/{ids['project_id']}/fpna/department-scopes",
        json={
            "user_id": str(head_user),
            "department_id": ids["marketing"],
            "project_id": ids["project_id"],
        },
        json={"user_id": str(head_user), "department_id": ids["marketing"]},
        headers={
            "Authorization": f"Bearer {login.json()['access_token']}",
            "Idempotency-Key": uuid.uuid4().hex,
        },
    )
    if got.status_code not in (201, 409):
        raise SystemExit(f"scope -> {got.status_code} {got.text[:300]}")
    print(
        "Roles set; the Marketing Head is limited to the Marketing department; the Accounts Checker decides."
    )


if __name__ == "__main__":
    asyncio.run(main())
