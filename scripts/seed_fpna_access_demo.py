# ruff: noqa: ASYNC240 - a local seeding script: fixed SQL, printed output
"""Synthetic accounts and project access for the RC4.3.2 frontend acceptance, in a LOCAL database.

    DATABASE_URL=postgresql+asyncpg://.../bonsai_demo ENVIRONMENT=local \\
      uv run python -m scripts.seed_fpna_access_demo --credentials-file /private/tmp/claude-501/demo_credentials.json

* Three policy accounts through the identity service, each with a **module role of its own** (no default
  role is changed, nobody gets the Administrator role):
  `policy_admin` (policy view and manage: creates, edits, validates and simulates drafts; the server never
  lets the person who last changed a policy activate it), `policy_viewer` (view only) and `policy_approver`
  (view and manage: the independent person who activates or rejects a draft).
* Project membership on **one common project** (Cedar) for every reconciliation participant and every
  policy account. Membership only decides which projects the person sees; what they may do still comes
  from their module role, their department scope and the workflow's approver teams.
The restricted user is the existing `viewer` account (no policy grant, no all-departments grant). Passwords
go only to the credentials file (mode 0600), never to output. Refuses outside local/test.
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

CONTEXT = AuditContext(actor_label="seed:fpna-access")
COMMON_PROJECT = "aa3f7a34-0e23-4989-ad4e-b1b13823fc86"  # Cedar (synthetic)
BASE = ("fpna_access:view", "fpna_access:all_departments", "fpna_dashboard:view")
ROLES = {
    "Financial Policy Administrator": (
        *BASE,
        "fpna_policy:view",
        "fpna_policy:manage",
        "fpna_setup:view",
    ),
    "Financial Policy Viewer": (*BASE, "fpna_policy:view"),
    "Independent Financial Policy Approver": (*BASE, "fpna_policy:view", "fpna_policy:manage"),
}
USERS = {
    "policy_admin": ("Financial Policy Administrator", "policy.admin"),
    "policy_viewer": ("Financial Policy Viewer", "policy.viewer"),
    "policy_approver": ("Independent Financial Policy Approver", "policy.approver"),
}
# who gets membership on the common project, and with which of the project's own role names
MEMBERS = {
    "accounts": "Accounts", "accounts_maker_2": "Accounts", "accounts_supervisor": "Accounts",
    "accounts_checker": "Accounts", "finance_head": "Accounts", "marketing_head": "Viewer",
    "policy_admin": "Viewer", "policy_viewer": "Viewer", "policy_approver": "Viewer", "viewer": "Viewer",
}  # fmt: skip


async def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--credentials-file", required=True)
    args = parser.parse_args()
    url = guard("http://127.0.0.1:8099")
    settings = get_settings().model_copy(update={"database_url": url})
    path = Path(args.credentials_file)
    creds = json.loads(path.read_text())
    engine = create_engine(settings)
    async with create_session_factory(engine)() as session:
        org = await session.scalar(text("select id from organizations where name = :n"), {"n": ORG})
        await bind_tenant(session, org)
        role_ids: dict[str, uuid.UUID] = {}
        for name, keys in ROLES.items():
            rid = await session.scalar(
                text(
                    "select id from module_roles where organization_id = :o and module_id = 'crm' and name = :n"
                ),
                {"o": org, "n": name},
            )
            if rid is None:
                rid = uuid.uuid4()
                await session.execute(
                    text(
                        "insert into module_roles (id, organization_id, module_id, name, description) values (:i, :o, 'crm', :n, 'Synthetic demo role (RC4.3.2 policy acceptance)')"
                    ),
                    {"i": rid, "o": org, "n": name},
                )
            for k in keys:
                await session.execute(
                    text(
                        "insert into module_role_permissions (role_id, permission) values (:r, :k) on conflict do nothing"
                    ),
                    {"r": rid, "k": k},
                )
            role_ids[name] = rid
        identity = IdentityService(session, PasswordService.from_settings(settings))
        for key, (role, local) in USERS.items():
            email = f"{local}@synthetic.test"
            if key not in creds:
                password = secrets.token_urlsafe(18)
                await identity.create_user(
                    org,
                    role_name="Viewer",
                    email=email,
                    name=local.replace(".", " ").title(),
                    password=password,
                    context=CONTEXT,
                )
                creds[key] = {"email": email, "password": password}
            await session.execute(
                text(
                    "update module_memberships m set role_id = :r from accounts a where a.id = m.account_id and a.email = :e and m.module_id = 'crm' and m.organization_id = :o"
                ),
                {"r": role_ids[role], "e": email, "o": org},
            )
        added = 0
        for key, project_role in MEMBERS.items():
            if key not in creds:
                continue
            have = await session.scalar(
                text(
                    "select 1 from project_memberships m join accounts a on a.id = m.account_id where a.email = :e and m.project_id = :p and m.status = 'active'"
                ),
                {"e": creds[key]["email"], "p": COMMON_PROJECT},
            )
            if have:
                continue
            added += (
                await session.scalar(
                    text(
                        "with ins as (insert into project_memberships (id, account_id, organization_id, project_id, role_id, status) "
                        "select gen_random_uuid(), a.id, :o, :p, pr.id, 'active' from accounts a, project_roles pr "
                        "where a.email = :e and pr.project_id = :p and pr.name = :r returning 1) select count(*) from ins"
                    ),
                    {"o": org, "p": COMMON_PROJECT, "e": creds[key]["email"], "r": project_role},
                )
                or 0
            )
        await session.commit()
    await engine.dispose()
    path.write_text(json.dumps(creds, indent=1))
    path.chmod(0o600)
    print(f"Policy accounts are ready; {added} project membership(s) added on the common project.")


if __name__ == "__main__":
    asyncio.run(main())
