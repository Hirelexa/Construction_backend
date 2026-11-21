"""Command line helpers. Run with ``uv run python -m app.cli <command>``.

- ``seed-dev`` creates a local organization and an Administrator so there is someone to sign in as
  without waiting for an email. It only runs in the local and test environments.
- ``register-organization`` is support registration from a shell (docs/AUTH_REQUIREMENTS.md
  section 3): it creates the organization and emails its first Administrator an invitation. The
  database role must see every organization, as for ``seed-dev``.
- ``purge-expired`` removes spent tokens and old rate limit counters; run it daily.
"""

import argparse
import asyncio
import sys
import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.mailer import Email, build_email_sender
from app.core.security.passwords import PasswordService
from app.core.security.tokens import TokenService
from app.db.session import create_engine, create_session_factory
from app.db.tenancy import bind_tenant
from app.modules.auth.auth_service import AuthService
from app.modules.auth.invitations import InvitationService
from app.modules.auth.mail import send_quietly
from app.modules.auth.maintenance import purge_expired_auth_data
from app.modules.auth.models import Organization
from app.modules.auth.permissions import ADMINISTRATOR
from app.modules.auth.service import AuditContext, IdentityService, slugify
from app.modules.auth.support import SupportService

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


async def register_with_session(
    session: AsyncSession,
    settings: Settings,
    *,
    name: str,
    admin_name: str,
    admin_email: str,
    operator: str,
) -> tuple[str, Email | None]:
    """Create the organization and its pending Administrator invitation (one transaction).

    Returns a message and the invitation email, to be sent after the commit.
    """
    auth = AuthService(
        session,
        PasswordService.from_settings(settings),
        TokenService.from_settings(settings),
        access_ttl_seconds=settings.access_token_ttl_minutes * 60,
    )
    support = SupportService(InvitationService(auth, settings.app_base_url))
    _, body, email = await support.register_organization(
        name=name,
        admin_name=admin_name,
        admin_email=admin_email,
        idempotency_key=f"cli-{uuid.uuid4().hex}",
        key_id=f"cli:{operator}",
        ip=None,
        request_id=None,
    )
    return (
        f"Created organization {body['organization_id']}. Invitation sent to {admin_email}.",
        email,
    )


async def register_organization(
    settings: Settings, *, name: str, admin_name: str, admin_email: str, operator: str
) -> str:
    """Support registration without the HTTP endpoint. The invitation goes out by email."""
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            message, email = await register_with_session(
                session,
                settings,
                name=name,
                admin_name=admin_name,
                admin_email=admin_email,
                operator=operator,
            )
        await send_quietly(build_email_sender(settings), email)
        return message
    finally:
        await engine.dispose()


async def purge_expired(settings: Settings) -> str:
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            removed = await purge_expired_auth_data(session)
        return "Removed " + ", ".join(f"{n} {table}" for table, n in removed.items()) + "."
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
    register = commands.add_parser(
        "register-organization", help="create an organization and invite its first Administrator"
    )
    register.add_argument("--name", required=True, help="organization name")
    register.add_argument("--admin-name", required=True)
    register.add_argument("--admin-email", required=True)
    register.add_argument("--operator", default="support", help="who is running this (audit log)")
    commands.add_parser("purge-expired", help="delete spent tokens and old rate limit counters")
    args = parser.parse_args(argv)

    if args.command == "register-organization":
        sys.stdout.write(
            asyncio.run(
                register_organization(
                    get_settings(),
                    name=args.name,
                    admin_name=args.admin_name,
                    admin_email=args.admin_email,
                    operator=args.operator,
                )
            )
            + "\n"
        )
        return 0
    if args.command == "purge-expired":
        sys.stdout.write(asyncio.run(purge_expired(get_settings())) + "\n")
        return 0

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
