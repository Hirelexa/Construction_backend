"""Command line helpers. Run with ``uv run python -m app.cli <command>``.

- ``seed-dev`` creates a local organization and an Administrator so there is someone to sign in as
  without waiting for an email. It only runs in the local and test environments.
- ``register-organization`` is support registration from a shell (docs/AUTH_REQUIREMENTS.md
  section 3): it creates the organization and emails its first Administrator an invitation. The
  database role must see every organization, as for ``seed-dev``.
- ``access-requests``, ``approve-request`` and ``reject-request`` work through what the public
  "request access" form collected: approving registers the organization and invites its first
  Administrator, exactly like ``register-organization``.
- ``purge-expired`` removes spent tokens and old rate limit counters; run it daily.
- ``purge-attachments`` deletes the files of spend attachments that were removed a while ago; run it
  daily.
- ``sweep-holds`` writes the release that expired unit holds have earned (the unit goes back to
  ``open`` with a history row); run it every few minutes. Reads never depend on it being on time.
- ``scan-documents`` sends uploaded owner documents to ClamAV (``CLAMAV_HOST``); a file cannot be
  downloaded until it is marked clean. Run it every minute. ``--trust`` (local and test only) marks
  files clean without scanning, for development without ClamAV.
- ``purge-documents`` removes files of owner documents deleted more than 30 days ago; run it daily.
"""

import argparse
import asyncio
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.files import ClamdScanner, LocalStorage, Scanner, TrustAllScanner
from app.core.mailer import Email, build_email_sender
from app.core.security.passwords import PasswordService
from app.core.security.tokens import TokenService
from app.db.session import create_engine, create_session_factory
from app.db.tenancy import bind_tenant
from app.modules.auth.access_requests import AccessRequestService, request_summary
from app.modules.auth.auth_service import AuthService
from app.modules.auth.invitations import InvitationService
from app.modules.auth.mail import send_quietly
from app.modules.auth.maintenance import purge_expired_auth_data
from app.modules.auth.models import Organization
from app.modules.auth.permissions import ADMINISTRATOR
from app.modules.auth.service import AuditContext, IdentityService, slugify
from app.modules.auth.support import SupportService
from app.modules.inventory.service import sweep_expired_holds
from app.modules.leads.demo import seed_demo_leads
from app.modules.leads.intake import purge_intake_payloads
from app.modules.leads.seed import ensure_default_sources
from app.modules.marketing.service import purge_deleted_attachments
from app.modules.marketing.storage import LocalFileStorage
from app.modules.owners.maintenance import purge_deleted, scan_pending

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
    await ensure_default_sources(session, organization.id)  # the channels Marketing reports on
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


def _support_service(session: AsyncSession, settings: Settings) -> SupportService:
    auth = AuthService(
        session,
        PasswordService.from_settings(settings),
        TokenService.from_settings(settings),
        access_ttl_seconds=settings.access_token_ttl_minutes * 60,
    )
    return SupportService(InvitationService(auth, settings.app_base_url))


def _requests_service(session: AsyncSession, settings: Settings) -> AccessRequestService:
    support = _support_service(session, settings)
    return AccessRequestService(support, support.identity, settings.support_notify_email)


async def list_requests_with_session(
    session: AsyncSession, settings: Settings, status: str | None
) -> str:
    rows = await _requests_service(session, settings).list(status, 100)
    if not rows:
        return f"No {status or ''} access requests.".replace("  ", " ")
    lines = []
    for row in rows:
        s = request_summary(row)
        lines.append(
            f"{s['id']}  {s['status']:<8}  {s['company']}  |  {s['contact']}  |  {s['received']}"
        )
    return "\n".join(lines)


async def approve_with_session(
    session: AsyncSession, settings: Settings, request_id: uuid.UUID, operator: str
) -> tuple[str, Email | None]:
    request, email = await _requests_service(session, settings).approve(
        request_id, key_id=f"cli:{operator}", ip=None, request_ref=None
    )
    sent = "Invitation sent" if email else "Invitation was already sent earlier"
    return f"Approved '{request.company_name}'. {sent} to {request.email}.", email


async def reject_with_session(
    session: AsyncSession,
    settings: Settings,
    request_id: uuid.UUID,
    reason: str | None,
    operator: str,
) -> str:
    request = await _requests_service(session, settings).reject(
        request_id, reason, key_id=f"cli:{operator}", ip=None, request_ref=None
    )
    return f"Rejected the request from '{request.company_name}'."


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
    support = _support_service(session, settings)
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


async def review_requests(
    settings: Settings,
    action: str,
    *,
    status: str | None = "pending",
    request_id: uuid.UUID | None = None,
    reason: str | None = None,
    operator: str = "support",
) -> str:
    """Run one of the access request commands with its own engine and session."""
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            if action == "list":
                return await list_requests_with_session(session, settings, status)
            if request_id is None:
                raise ValueError("a request id is required")
            if action == "reject":
                return await reject_with_session(session, settings, request_id, reason, operator)
            message, email = await approve_with_session(session, settings, request_id, operator)
        await send_quietly(build_email_sender(settings), email)
        return message
    finally:
        await engine.dispose()


async def sweep_holds(settings: Settings) -> str:
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            released = await sweep_expired_holds(session)
        return f"Released {released} expired hold(s)."
    finally:
        await engine.dispose()


async def purge_attachments(settings: Settings) -> str:
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            removed = await purge_deleted_attachments(
                session, LocalFileStorage(Path(settings.marketing_storage_dir))
            )
        return f"Deleted {removed} attachment file(s)."
    finally:
        await engine.dispose()


async def purge_expired(settings: Settings) -> str:
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            removed = await purge_expired_auth_data(session)
            removed["intake_payloads"] = await purge_intake_payloads(
                session, days=settings.intake_payload_retention_days
            )
        return "Removed " + ", ".join(f"{n} {table}" for table, n in removed.items()) + "."
    finally:
        await engine.dispose()


async def scan_documents(settings: Settings, *, trust: bool) -> str:
    if trust:
        ensure_local(settings)
        scanner: Scanner = TrustAllScanner()
    elif settings.clamav_host:
        scanner = ClamdScanner(settings.clamav_host, settings.clamav_port)
    else:
        raise SystemExit("CLAMAV_HOST is not set (use --trust only for local development).")
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            counts = await scan_pending(session, LocalStorage(settings.storage_dir), scanner)
        return "Scanned: " + ", ".join(f"{n} {status}" for status, n in counts.items()) + "."
    finally:
        await engine.dispose()


async def purge_documents(settings: Settings) -> str:
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            removed = await purge_deleted(session, LocalStorage(settings.storage_dir))
        return f"Removed {removed} deleted document(s)."
    finally:
        await engine.dispose()


async def seed_leads(
    settings: Settings, *, organization_name: str, project: str, count: int
) -> str:
    """Demo leads for a local organization (see app/modules/leads/demo.py)."""
    ensure_local(settings)
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            organization = (
                await session.execute(
                    select(Organization).where(Organization.slug == slugify(organization_name))
                )
            ).scalar_one_or_none()
            if organization is None:
                return f"No organization '{organization_name}'. Run seed-dev first."
            await bind_tenant(session, organization.id)
            await ensure_default_sources(session, organization.id)
            return await seed_demo_leads(
                session, organization.id, project_name=project, count=count
            )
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
    demo = commands.add_parser("seed-leads", help="add demo leads to a local organization")
    demo.add_argument("--organization", default=DEV_ORGANIZATION)
    demo.add_argument("--project", default="Cedar")
    demo.add_argument("--count", type=int, default=40)
    register = commands.add_parser(
        "register-organization", help="create an organization and invite its first Administrator"
    )
    register.add_argument("--name", required=True, help="organization name")
    register.add_argument("--admin-name", required=True)
    register.add_argument("--admin-email", required=True)
    register.add_argument("--operator", default="support", help="who is running this (audit log)")
    listing = commands.add_parser("access-requests", help="list the requests from the form")
    listing.add_argument("--status", choices=["pending", "approved", "rejected"], default="pending")
    approve = commands.add_parser(
        "approve-request", help="approve a request: create the organization"
    )
    approve.add_argument("request_id", type=uuid.UUID)
    approve.add_argument("--operator", default="support")
    reject = commands.add_parser("reject-request", help="reject a request")
    reject.add_argument("request_id", type=uuid.UUID)
    reject.add_argument("--reason")
    reject.add_argument("--operator", default="support")
    commands.add_parser("purge-expired", help="delete spent tokens and old rate limit counters")
    commands.add_parser("sweep-holds", help="release unit holds that have expired")
    commands.add_parser("purge-attachments", help="delete the files of removed spend attachments")
    scan = commands.add_parser("scan-documents", help="virus scan uploaded owner documents")
    scan.add_argument("--trust", action="store_true", help="local only: mark clean, no scan")
    commands.add_parser("purge-documents", help="remove files of deleted owner documents")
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
    if args.command in ("access-requests", "approve-request", "reject-request"):
        action = {"access-requests": "list", "approve-request": "approve"}.get(
            args.command, "reject"
        )
        sys.stdout.write(
            asyncio.run(
                review_requests(
                    get_settings(),
                    action,
                    status=getattr(args, "status", None),
                    request_id=getattr(args, "request_id", None),
                    reason=getattr(args, "reason", None),
                    operator=getattr(args, "operator", "support"),
                )
            )
            + "\n"
        )
        return 0
    if args.command == "sweep-holds":
        sys.stdout.write(asyncio.run(sweep_holds(get_settings())) + "\n")
        return 0
    if args.command == "seed-leads":
        try:
            message = asyncio.run(
                seed_leads(
                    get_settings(),
                    organization_name=args.organization,
                    project=args.project,
                    count=args.count,
                )
            )
        except NotAllowedError as error:
            sys.stderr.write(f"{error}\n")
            return 2
        sys.stdout.write(f"{message}\n")
        return 0
    if args.command == "purge-attachments":
        sys.stdout.write(asyncio.run(purge_attachments(get_settings())) + "\n")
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
