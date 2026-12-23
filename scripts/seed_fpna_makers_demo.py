# ruff: noqa: ASYNC240 - a local seeding script: fixed SQL, printed output
"""The five accounts for the bank-match ownership and reassignment tests (D-01, D-06), in a LOCAL database.

* Accounts Maker A (`accounts`) and Accounts Maker B (`accounts_maker_2`): the Accounts role.
* Accounts Supervisor (`accounts_supervisor`): a new "Accounts Supervisor" role = the Accounts role plus
  `fpna_bank:assign` (routine reassignment), and **not** `fpna_bank:act`, so a supervisor never decides.
* Accounts Checker (`accounts_checker`): decides routine matches (`fpna_bank:act`) and no longer holds
  `fpna_bank:assign` (it moves to a new "Accounts Checker" role = the Finance role minus `assign`).
* Finance Head (`finance_head`): keeps the Finance role, which holds `fpna_bank:assign` explicitly as the
  exceptional authority.
All five work on the same eligible synthetic projects (roles are organization-wide).

    DATABASE_URL=postgresql+asyncpg://.../bonsai_demo ENVIRONMENT=local \\
      uv run python -m scripts.seed_fpna_makers_demo --credentials-file /private/tmp/claude-501/demo_credentials.json

The account is created through the application's own identity service in the synthetic organization, in
the existing Accounts role (so it holds exactly what the first Accounts Maker holds). The demo's Finance
role (the Finance Head, the supervisor) is also given ``fpna_bank:assign`` so a supervisor other than the
Administrator can reassign a match. Nothing here changes authentication or throttling. The password is
written only to the credentials file (mode 0600), never printed. Refuses outside local/test.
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

CONTEXT = AuditContext(actor_label="seed:fpna-makers")
KEY, EMAIL = "accounts_maker_2", "accounts.maker2@synthetic.test"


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
        if KEY not in creds:
            password = secrets.token_urlsafe(18)
            identity = IdentityService(session, PasswordService.from_settings(settings))
            await identity.create_user(
                org, role_name="Accounts", email=EMAIL, name="Accounts Maker Two",
                password=password, context=CONTEXT,
            )  # fmt: skip
            creds[KEY] = {"email": EMAIL, "password": password}

        async def role_id(name: str) -> uuid.UUID | None:
            found: uuid.UUID | None = await session.scalar(
                text(
                    "select id from module_roles where organization_id = :o and module_id = 'crm' and name = :n"
                ),
                {"o": org, "n": name},
            )
            return found

        async def clone(
            source: str, name: str, add: tuple[str, ...], drop: tuple[str, ...]
        ) -> uuid.UUID:
            have = await role_id(name)
            if have is None:
                have = uuid.uuid4()
                await session.execute(
                    text(
                        "insert into module_roles (id, organization_id, module_id, name, description) values (:i, :o, 'crm', :n, :d)"
                    ),
                    {
                        "i": have,
                        "o": org,
                        "n": name,
                        "d": f"Synthetic demo role derived from {source}",
                    },
                )
            src = await role_id(source)
            await session.execute(
                text(
                    "insert into module_role_permissions (role_id, permission) select :r, permission from module_role_permissions where role_id = :s on conflict do nothing"
                ),
                {"r": have, "s": src},
            )
            for k in add:
                await session.execute(
                    text(
                        "insert into module_role_permissions (role_id, permission) values (:r, :k) on conflict do nothing"
                    ),
                    {"r": have, "k": k},
                )
            for k in drop:
                await session.execute(
                    text(
                        "delete from module_role_permissions where role_id = :r and permission = :k"
                    ),
                    {"r": have, "k": k},
                )
            return have

        supervisor = await clone(
            "Accounts",
            "Accounts Supervisor",
            ("fpna_bank:assign", "fpna_setup:view"),
            ("fpna_bank:act",),
        )
        checker = await clone("Finance", "Accounts Checker", (), ("fpna_bank:assign",))
        finance = await role_id("Finance")
        await session.execute(
            text(
                "insert into module_role_permissions (role_id, permission) values (:r, 'fpna_bank:assign') on conflict do nothing"
            ),
            {"r": finance},
        )  # the Finance Head's exceptional authority, explicit
        if "accounts_supervisor" not in creds:
            password = secrets.token_urlsafe(18)
            identity = IdentityService(session, PasswordService.from_settings(settings))
            await identity.create_user(
                org, role_name="Accounts", email="accounts.supervisor@synthetic.test",
                name="Accounts Supervisor", password=password, context=CONTEXT,
            )  # fmt: skip
            creds["accounts_supervisor"] = {
                "email": "accounts.supervisor@synthetic.test",
                "password": password,
            }
        await session.execute(
            text(
                "update module_memberships m set role_id = :r from accounts a where a.id = m.account_id and a.email = :e and m.module_id = 'crm' and m.organization_id = :o"
            ),
            {"r": supervisor, "e": "accounts.supervisor@synthetic.test", "o": org},
        )  # the supervisor's module role is the new one (the account itself starts as an Accounts user)
        if "accounts_checker" in creds:
            await session.execute(
                text(
                    "update module_memberships m set role_id = :r from accounts a where a.id = m.account_id and a.email = :e and m.module_id = 'crm' and m.organization_id = :o"
                ),
                {"r": checker, "e": creds["accounts_checker"]["email"], "o": org},
            )
        await session.commit()
    await engine.dispose()
    path.write_text(json.dumps(creds, indent=1))
    path.chmod(0o600)
    print("A second Accounts Maker is ready; the sign-in is in the credentials file.")


if __name__ == "__main__":
    asyncio.run(main())
