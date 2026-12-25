# ruff: noqa: ASYNC240 - a local seeding script: fixed SQL, printed output
"""Dedicated synthetic accounts for the RC4 acceptance fixtures F03, F11, F17 and F18, in a LOCAL database.

    DATABASE_URL=postgresql+asyncpg://.../bonsai_demo ENVIRONMENT=local \\
      uv run python -m scripts.fixture_accounts --credentials-file /private/tmp/claude-501/fixture_credentials.json
    ... --verify     (read-only: checks accounts, role grants and memberships; exits 1 on any mismatch)

Five accounts at `fixture.<item>@synthetic.test`, each with a module role of its own named
"Acceptance Fixture <item>" that holds only the grants that item needs (F18 also has a `denied` account with
no insight grant, for the refusal check). No default role is changed and nobody gets Administrator.
Project membership (role "Viewer") goes only on the fixture projects the seed script created (codes
`f03-acc`, `f11-acc`, `f17-acc`, `f17nb-acc`); a project that does not exist yet is reported, never created here. Safe to re-run:
existing accounts, roles, grants and memberships are left as they are (extra grants on a fixture role are
removed so the role stays least-privilege; no other record is touched). Passwords go only to the
credentials file (mode 0600), never to output. Refuses outside local/test.
"""

import argparse
import asyncio
import json
import secrets
import sys
import uuid
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security.passwords import PasswordService
from app.db.session import create_engine, create_session_factory
from app.db.tenancy import bind_tenant
from app.modules.auth.service import AuditContext, IdentityService
from scripts.seed_planning_demo import ORG, guard

CONTEXT = AuditContext(actor_label="seed:fixture-accounts")
BASE = ("fpna_access:view", "fpna_access:all_departments", "fpna_dashboard:view")
GRANTS: dict[str, tuple[str, ...]] = {
    "f03": (
        *BASE,
        "fpna_budget:view",
        "fpna_budget:edit",
        "fpna_budget:submit",
        "fpna_budget:act",
        "fpna_transfer:view",
        "fpna_transfer:create",
        "fpna_transfer:submit",
        "fpna_transfer:act",
        "fpna_setup:view",
        "fpna_close:view",
    ),
    "f11": (
        *BASE,
        "fpna_debt:view",
        "fpna_debt:create",
        "fpna_debt:record",
        "fpna_debt:act",
        "fpna_forecast:view",
        "fpna_forecast:create",
        "fpna_forecast:run",
        "fpna_cash:view",
        "fpna_bank:view",
        "fpna_revenue:view",
    ),
    "f17": (
        *BASE,
        "fpna_insight:view",
        "fpna_insight:run",
        "fpna_insight:review",
        "fpna_forecast:view",
        "fpna_cash:view",
        "fpna_budget:view",
    ),
    "f18": (*BASE, "fpna_insight:view", "fpna_insight:run", "fpna_insight:review"),
    "f18_denied": BASE,  # no insight grant: the server must refuse it and write nothing
}
PROJECTS = {
    "f03-acc": ("f03",),
    "f11-acc": ("f11",),
    "f17-acc": ("f17", "f18", "f18_denied"),
    "f17nb-acc": ("f17",),
}
ROLE_PREFIX = "Acceptance Fixture "


def email_of(item: str) -> str:
    return f"fixture.{item.replace('_', '.')}@synthetic.test"


async def verify(session: AsyncSession, org: uuid.UUID) -> list[tuple[str, bool]]:
    rows: list[tuple[str, bool]] = []
    for item, keys in GRANTS.items():
        email = email_of(item)
        acct = await session.scalar(
            text("select id from accounts where email = :e"),
            {"e": email, "o": org},
        )
        rows.append((f"{item}: account exists", acct is not None))
        have = set(
            (
                await session.scalars(
                    text(
                        "select p.permission from accounts a join module_memberships m on m.account_id = a.id and m.module_id = 'crm' "
                        "join module_role_permissions p on p.role_id = m.role_id where a.email = :e and m.organization_id = :o"
                    ),
                    {"e": email, "o": org},
                )
            ).all()
        )
        rows.append((f"{item}: grants are exactly the item's {len(keys)}", have == set(keys)))
        role = await session.scalar(
            text(
                "select r.name from accounts a join module_memberships m on m.account_id = a.id and m.module_id = 'crm' "
                "join module_roles r on r.id = m.role_id where a.email = :e and m.organization_id = :o"
            ),
            {"e": email, "o": org},
        )
        rows.append((f"{item}: own role, not Administrator", role == f"{ROLE_PREFIX}{item}"))
    for code, items in PROJECTS.items():
        pid = await session.scalar(
            text("select id from projects where organization_id = :o and code = :c"),
            {"o": org, "c": code},
        )
        rows.append((f"project {code} exists (run the seed script first)", pid is not None))
        for item in items:
            n = await session.scalar(
                text(
                    "select count(*) from project_memberships m join accounts a on a.id = m.account_id "
                    "where a.email = :e and m.project_id = :p and m.status = 'active'"
                ),
                {"e": email_of(item), "p": pid},
            )
            rows.append((f"{item}: active member of {code}", n == 1))
    # isolation: a fixture account must be a member of no other project
    stray = await session.scalar(
        text(
            "select count(*) from project_memberships m join accounts a on a.id = m.account_id "
            "join projects pr on pr.id = m.project_id where a.email like 'fixture.%@synthetic.test' "
            "and m.organization_id = :o and pr.code <> all(:codes)"
        ),
        {"o": org, "codes": list(PROJECTS)},
    )
    rows.append(("no fixture account belongs to any other project", stray == 0))
    return rows


async def apply(
    session: AsyncSession,
    identity: IdentityService,
    org: uuid.UUID,
    creds: dict[str, dict[str, str]],
) -> int:
    """Create what is missing (no commit); returns the number of project memberships added."""
    for item, keys in GRANTS.items():
        name = f"{ROLE_PREFIX}{item}"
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
                    "insert into module_roles (id, organization_id, module_id, name, description) values (:i, :o, 'crm', :n, 'Synthetic acceptance fixture role')"
                ),
                {"i": rid, "o": org, "n": name},
            )
        await session.execute(
            text(
                "delete from module_role_permissions where role_id = :r and permission <> all(:k)"
            ),
            {"r": rid, "k": list(keys)},
        )
        for k in keys:
            await session.execute(
                text(
                    "insert into module_role_permissions (role_id, permission) values (:r, :k) on conflict do nothing"
                ),
                {"r": rid, "k": k},
            )
        email = email_of(item)
        exists = await session.scalar(
            text("select 1 from accounts where email = :e"),
            {"e": email, "o": org},
        )
        if not exists:
            if f"fixture_{item}" in creds:  # a lost row with a kept password: do not reuse it
                raise SystemExit(f"{email} is on file but not in the database; aborting.")
            password = secrets.token_urlsafe(18)
            await identity.create_user(
                org,
                role_name="Viewer",
                email=email,
                name=f"Fixture {item.replace('_', ' ').title()}",
                password=password,
                context=CONTEXT,
                commit=False,
            )
            creds[f"fixture_{item}"] = {"email": email, "password": password}
        await session.execute(
            text(
                "update module_memberships m set role_id = :r from accounts a where a.id = m.account_id and a.email = :e and m.module_id = 'crm' and m.organization_id = :o"
            ),
            {"r": rid, "e": email, "o": org},
        )
    added = 0
    for code, items in PROJECTS.items():
        for item in items:
            added += (
                await session.scalar(
                    text(
                        "with ins as (insert into project_memberships (id, account_id, organization_id, project_id, role_id, status) "
                        "select gen_random_uuid(), a.id, :o, pr.id, r.id, 'active' from accounts a, projects pr, project_roles r "
                        "where a.email = :e and pr.organization_id = :o and pr.code = :c and r.project_id = pr.id and r.name = 'Viewer' "
                        "and not exists (select 1 from project_memberships x where x.account_id = a.id and x.project_id = pr.id) "
                        "returning 1) select count(*) from ins"
                    ),
                    {"o": org, "c": code, "e": email_of(item)},
                )
                or 0
            )
    return added


async def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--credentials-file", required=True)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    url = guard("http://127.0.0.1:8099")
    settings = get_settings().model_copy(update={"database_url": url})
    path = Path(args.credentials_file)
    creds = json.loads(path.read_text()) if path.exists() else {}
    engine = create_engine(settings)
    failed = False
    async with create_session_factory(engine)() as session:
        org = await session.scalar(text("select id from organizations where name = :n"), {"n": ORG})
        await bind_tenant(session, org)
        if not args.verify:
            identity = IdentityService(session, PasswordService.from_settings(settings))
            added = await apply(session, identity, org, creds)
            await session.commit()
            path.write_text(json.dumps(creds, indent=1))
            path.chmod(0o600)
            print(f"Fixture accounts are ready; {added} project membership(s) added.")
        for name, good in await verify(session, org):
            print(f"{'PASS' if good else 'FAIL'}  {name}")
            failed = failed or not good
    await engine.dispose()
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
