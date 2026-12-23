# ruff: noqa: ASYNC240 - a local seeding script: fixed SQL, printed output
"""A second, independent Accounts Maker for the ownership and reassignment tests, in a LOCAL database.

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
        finance = await session.scalar(
            text(
                "select id from module_roles where organization_id = :o and module_id = 'crm' and name = 'Finance'"
            ),
            {"o": org},
        )
        await session.execute(
            text(
                "insert into module_role_permissions (role_id, permission) values (:r, 'fpna_bank:assign') on conflict do nothing"
            ),
            {"r": finance},
        )
        await session.commit()
    await engine.dispose()
    path.write_text(json.dumps(creds, indent=1))
    path.chmod(0o600)
    print("A second Accounts Maker is ready; the sign-in is in the credentials file.")


if __name__ == "__main__":
    asyncio.run(main())
