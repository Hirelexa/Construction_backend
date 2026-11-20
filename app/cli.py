"""Command line helpers. Run with ``uv run python -m app.cli <command>``.

``seed-dev`` creates a local organization and an Administrator so there is someone to sign in as
before invitations and support registration exist (docs/AUTH_REQUIREMENTS.md section 12, steps 4 and
5). It only runs in the local and test environments.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.security.passwords import PasswordService
from app.db.session import create_engine, create_session_factory
from app.db.tenancy import bind_tenant
from app.modules.auth.models import Organization
from app.modules.auth.permissions import ADMINISTRATOR
from app.modules.auth.service import AuditContext, IdentityService, slugify

DEV_ORGANIZATION = "Demo Constructions"
DEV_EMAIL = "admin@demo.test"
DEV_NAME = "Demo Admin"
DEV_PASSWORD = "Construction-Dev-2026"  # noqa: S105  (local development only, printed on purpose)

CONTEXT = AuditContext(actor_label="cli:seed-dev")


class NotAllowedError(Exception):
    """The command was run somewhere it must not be."""


def ensure_local(settings: Settings) -> None:
    if settings.environment not in ("local", "test"):
        raise NotAllowedError(
            f"seed-dev only runs in the local and test environments, not '{settings.environment}'."
        )


async def seed_dev_account(
    session: AsyncSession,
    passwords: PasswordService,
    *,
    organization_name: str,
    email: str,
    name: str,
    password: str,
) -> tuple[str, bool]:
    """Create the organization and its Administrator if they do not exist yet.

    Returns a message and whether anything was created. Safe to run repeatedly. It needs a database
    role that can see every organization (the owner or a superuser), as it runs outside any tenant.
    """
    identity = IdentityService(session, passwords)
    organization = (
        await session.execute(
            select(Organization).where(Organization.slug == slugify(organization_name))
        )
    ).scalar_one_or_none()
    created_org = organization is None
    if organization is None:
        organization = await identity.create_organization(organization_name, CONTEXT)

    await bind_tenant(session, organization.id)
    existing = await identity.repo.get_user_by_email(organization.id, email.strip().lower())
    if existing is not None:
        return f"'{email}' already exists in '{organization.name}'. Nothing to do.", False

    await identity.create_user(
        organization.id,
        role_name=ADMINISTRATOR,
        email=email,
        name=name,
        password=password,
        context=CONTEXT,
    )
    prefix = "Created organization and " if created_org else "Added "
    return f"{prefix}Administrator '{email}' in '{organization.name}'.", True


async def seed_dev(
    settings: Settings, *, organization_name: str, email: str, name: str, password: str
) -> str:
    ensure_local(settings)
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            message, _ = await seed_dev_account(
                session,
                PasswordService.from_settings(settings),
                organization_name=organization_name,
                email=email,
                name=name,
                password=password,
            )
            return message
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    seed = commands.add_parser("seed-dev", help="create a local organization and Administrator")
    seed.add_argument("--organization", default=DEV_ORGANIZATION)
    seed.add_argument("--email", default=DEV_EMAIL)
    seed.add_argument("--name", default=DEV_NAME)
    seed.add_argument("--password", default=DEV_PASSWORD)
    args = parser.parse_args(argv)

    try:
        message = asyncio.run(
            seed_dev(
                get_settings(),
                organization_name=args.organization,
                email=args.email,
                name=args.name,
                password=args.password,
            )
        )
    except NotAllowedError as error:
        sys.stderr.write(f"{error}\n")
        return 2
    sys.stdout.write(f"{message}\n")
    sys.stdout.write(f"Sign in with: {args.email} / {args.password}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
