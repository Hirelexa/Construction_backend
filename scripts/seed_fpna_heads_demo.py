# ruff: noqa: ASYNC240 - a local seeding script: fixed SQL, blocking file writes, printed output
"""Two more synthetic accounts for the financial planning demo, in a LOCAL database: a Marketing Head
(plans and revises marketing budgets) and a Finance Head (an independent approver beside the project
manager, and the only one besides the administrator to hold the close, bank and facility grants).

    DATABASE_URL=postgresql+asyncpg://.../bonsai_demo ENVIRONMENT=local \\
      uv run python -m scripts.seed_fpna_heads_demo --credentials-file /private/tmp/claude-501/demo_credentials.json

Refuses to run outside local/test or on a database that is not on this machine and named demo or test.
Existing roles elsewhere are never changed: the grants are written for this synthetic organization only.
Passwords are generated, written only to the credentials file (mode 0600) and never printed.
"""

import argparse
import asyncio
import json
import secrets
import uuid
from pathlib import Path

from sqlalchemy import text

from app.core.config import get_settings
from app.core.security.passwords import PasswordService
from app.db.session import create_engine, create_session_factory
from app.db.tenancy import bind_tenant
from app.modules.auth.service import AuditContext, IdentityService
from scripts.seed_planning_demo import ORG, guard

CONTEXT = AuditContext(actor_label="seed:fpna-heads")
HEADS = {
    "marketing_head": ("Marketing", "marketing.head"),
    "finance_head": ("Finance", "finance.head"),
}
MARKETING = (
    "fpna_access:view", "fpna_dashboard:view", "fpna_budget:view", "fpna_budget:edit", "fpna_budget:submit",
    "fpna_transfer:view", "fpna_transfer:create", "fpna_transfer:submit", "fpna_cash:view", "fpna_forecast:view",
    "fpna_insight:view", "fpna_approval:view", "fpna_audit:view", "fpna_setup:view",
)  # fmt: skip
FINANCE = (
    "fpna_access:view", "fpna_dashboard:view", "fpna_budget:view", "fpna_budget:act",
    "fpna_transfer:view", "fpna_transfer:act", "fpna_revenue:view", "fpna_revenue:act",
    "fpna_cash:view", "fpna_debt:view", "fpna_debt:act", "fpna_bank:view", "fpna_bank:act",
    "fpna_reconcile:view", "fpna_forecast:view", "fpna_insight:view", "fpna_close:view",
    "fpna_close:act", "fpna_close:reopen", "fpna_approval:view", "fpna_audit:view",
    "fpna_report:export", "fpna_setup:view", "fpna_setup:manage",
)  # fmt: skip


async def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--credentials-file", required=True)
    args = parser.parse_args()
    url = guard("http://127.0.0.1:8099")
    settings = get_settings().model_copy(update={"database_url": url})
    cred_path = Path(args.credentials_file)
    creds = json.loads(cred_path.read_text())
    engine = create_engine(settings)
    async with create_session_factory(engine)() as session:
        org = await session.scalar(text("select id from organizations where name = :n"), {"n": ORG})
        await bind_tenant(session, org)
        identity = IdentityService(session, PasswordService.from_settings(settings))
        for who, (role, local) in HEADS.items():
            if who in creds:
                continue
            password, email = secrets.token_urlsafe(18), f"{local}@synthetic.test"
            await identity.create_user(
                org, role_name=role, email=email, name=local.replace(".", " ").title(),
                password=password, context=CONTEXT,
            )  # fmt: skip
            creds[who] = {"email": email, "password": password}
        await session.commit()
        for role, keys in (("Marketing", MARKETING), ("Finance", FINANCE)):
            rid = await session.scalar(
                text(
                    "select id from module_roles where organization_id = :o and module_id = 'crm' and name = :n"
                ),
                {"o": org, "n": role},
            )
            for key in keys:
                await session.execute(
                    text(
                        "insert into module_role_permissions (role_id, permission) values (:r, :p) on conflict do nothing"
                    ),
                    {"r": rid, "p": key},
                )
        # the Finance Head decides beside the project manager: the same approval roles, one more member
        user = await session.scalar(
            text("select id from users where email = :e"), {"e": creds["finance_head"]["email"]}
        )
        emp = await session.scalar(text("select id from employees where user_id = :u"), {"u": user})
        if emp is None:
            emp = uuid.uuid4()
            await session.execute(
                text(
                    "insert into employees (id, organization_id, employee_code, user_id, full_name, joined_on) values (:i, :o, :c, :u, 'Finance Head', current_date)"
                ),
                {"i": emp, "o": org, "c": f"E{str(emp)[:6]}", "u": user},
            )
        roles = (
            await session.execute(
                text(
                    "select id, project_id from team_roles where organization_id = :o and name like 'fpna_% approver'"
                ),
                {"o": org},
            )
        ).all()
        for r in roles:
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
        await session.commit()
    await engine.dispose()
    cred_path.write_text(json.dumps(creds, indent=1))
    cred_path.chmod(0o600)
    print("Marketing Head and Finance Head are ready; their sign-ins are in the credentials file.")


if __name__ == "__main__":
    asyncio.run(main())
