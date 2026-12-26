"""Command line helpers. Run with ``uv run python -m app.cli <command>``.

- ``seed-dev`` creates a local organization and an Administrator so there is someone to sign in as
  without waiting for an email. It only runs in the local and test environments.
- ``register-organization`` is support registration from a shell (docs/AUTH_REQUIREMENTS.md
  section 3): it creates the organization and emails its first Administrator an invitation. The
  database role must see every organization, as for ``seed-dev``.
- ``access-requests``, ``approve-request`` and ``reject-request`` work through what the public
  "request access" form collected: approving registers the organization and invites its first
  Administrator, exactly like ``register-organization``.
- ``purge-expired`` removes spent tokens, old rate limit counters, old lead intake payloads and
  notifications older than 90 days; run it daily.
- ``purge-attachments`` deletes files of removed spend attachments and marketing assets; run it
  daily.
- ``complete-milestones`` completes the payment milestones that have reached their date (and raises
  their invoices); run it daily. Bounded and safe to run twice.
- ``sweep-holds`` writes the release that expired unit holds have earned (the unit goes back to
  ``open`` with a history row); run it every few minutes. Reads never depend on it being on time.
- ``notify-due`` writes the in-app reminders that have come due: a lead's follow-up, a site visit in
  the next 24 hours, a unit hold that ends within 2 hours and an unpaid invoice that went past its
  due date. Each is written once per person (a dedupe key), so it is safe to run twice; run it
  every 5 minutes. Bounded, and it needs a database role that sees every organization.
- ``scan-documents`` sends uploaded owner documents to ClamAV (``CLAMAV_HOST``); a file cannot be
  downloaded until it is marked clean. Run it every minute. ``--trust`` (local and test only) marks
  files clean without scanning, for development without ClamAV.
- ``purge-documents`` removes files of owner documents deleted more than 30 days ago; run it daily.
- ``send-messages`` sends the queued campaign messages (email, WhatsApp, SMS) and places queued AI
  calls a few at a time within the calling hours (docs/OUTREACH.md). Run it every minute. Bounded,
  safe to run twice at once (``SKIP LOCKED``), and it needs a database role that sees every
  organization.
- ``run-forecasts`` works out the cash flow forecasts that are waiting (run it every minute).
- ``run-fpna-automation`` runs the financial planning rules (unused budget, overspend, delayed
  collections, cash shortage, financing due, unreconciled bank rows, escalation) once a month per
  project. It only creates recommendations and action-centre items and never moves money. Safe to
  run twice at once.
- ``run-automations`` runs every active automation once ("when this happens to a lead, do that",
  docs/AUTOMATIONS.md): at most 500 leads per automation per run, each lead once per trigger event
  (a unique run row), so it is safe to run twice at once. Messages and calls it queues go out with
  ``send-messages``. Run it every minute; it needs a database role that sees every organization.
- ``run-campaigns`` runs the campaigns' calendar (docs/CAMPAIGNS.md): scheduled campaigns start on
  their start date (members fixed then), running ones complete after their end date, recurring ones
  get their next occurrence, and planned sends that are due are queued for ``send-messages``. Run
  it every minute; bounded, ``SKIP LOCKED``, and it needs a role that sees every organization.
"""

import argparse
import asyncio
import json
import sys
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.files import ClamdScanner, LocalSignatureScanner, Scanner, TrustAllScanner
from app.core.mailer import Email, build_email_sender
from app.core.s3_tools import check_storage, copy_files_to_s3
from app.core.security.passwords import PasswordService
from app.core.security.tokens import TokenService
from app.core.storage import document_storage
from app.db import registry as _registry  # noqa: F401  (all tables known, so foreign keys resolve)
from app.db.session import create_engine, create_session_factory
from app.db.tenancy import bind_tenant
from app.modules.auth.access_requests import AccessRequestService, request_summary
from app.modules.auth.auth_service import AuthService
from app.modules.auth.hrms_roles import HRMS_DEFAULT_ROLES
from app.modules.auth.interface import active_user_ids_with_permission
from app.modules.auth.invitations import InvitationService
from app.modules.auth.mail import send_quietly
from app.modules.auth.maintenance import purge_expired_auth_data
from app.modules.auth.models import ModuleMembership, Organization
from app.modules.auth.permissions import ADMINISTRATOR, MEMBER
from app.modules.auth.service import AuditContext, IdentityService, slugify
from app.modules.auth.support import SupportService
from app.modules.automations.outbox import OutboxProcessor
from app.modules.automations.runner import AutomationRunner
from app.modules.finance import automation_ops as _finance_automation  # noqa: F401  (outbox handlers)
from app.modules.finance import rcv_billing as _finance_billing  # noqa: F401  (outbox handlers)
from app.modules.finance.billing import BillingService
from app.modules.finance.interface import overdue_invoices
from app.modules.forecast.service import process_pending as process_forecast_jobs
from app.modules.hrms.interface import link_contractor_user
from app.modules.hrms.seed_demo import (
    DEMO_LOGINS,
    add_demo_employee,
    demo_contractor_id,
    seed_hrms_demo,
)
from app.modules.inventory.interface import holds_expiring
from app.modules.inventory.service import sweep_expired_holds
from app.modules.leads.intake import purge_intake_payloads
from app.modules.leads.interface import follow_ups_due
from app.modules.leads.seed import ensure_default_sources
from app.modules.marketing.service import purge_deleted_attachments
from app.modules.marketing.storage import marketing_storage
from app.modules.notifications.interface import format_rupees, notify
from app.modules.notifications.maintenance import purge_old_notifications
from app.modules.outreach.dispatcher import Dispatcher
from app.modules.owners.maintenance import purge_deleted, scan_pending
from app.modules.planhub import consumers as _planning_consumers  # noqa: F401  (outbox handlers)
from app.modules.planhub.actions import escalate_overdue as escalate_late_actions
from app.modules.planhub.actions import raise_overdue_collections
from app.modules.planhub.files import scan_pending as scan_planning_files
from app.modules.planhub.rbac import apply_mapping
from app.modules.procurement.common import consumers as _procurement_consumers  # noqa: F401  (outbox handlers)
from app.modules.sales.interface import visits_soon
from app.modules.workflows.interface import escalate_overdue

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


async def seed_hrms_demo_data(settings: Settings, *, organization_name: str) -> str:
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
                return f"There is no organization '{organization_name}'. Run seed-dev first."
            await bind_tenant(session, organization.id)
            return await seed_hrms_demo(session, organization.id)
    finally:
        await engine.dispose()


async def seed_hrms_logins_data(
    settings: Settings, *, organization_name: str, password: str
) -> str:
    """Create one sign-in per HRMS role in a local organization (safe to run again)."""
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
                return f"There is no organization '{organization_name}'. Run seed-dev first."
            identity = IdentityService(session, PasswordService.from_settings(settings))
            await bind_tenant(session, organization.id)
            role_names = {r.key: r.name for r in HRMS_DEFAULT_ROLES}
            lines: list[str] = []
            for email, name, key in DEMO_LOGINS:
                user = await identity.repo.get_user_by_email(organization.id, email)
                if user is None:
                    # The Member organization role holds no CRM permission: HRMS only.
                    user = await identity.create_user(
                        organization.id,
                        role_name=MEMBER,
                        email=email,
                        name=name,
                        password=password,
                        context=CONTEXT,
                    )
                module_role = await identity.repo.get_module_role(
                    organization.id, "hrms", role_names[key]
                )
                if module_role is None or user.account_id is None:
                    lines.append(f"  {email}: HRMS role '{role_names[key]}' is missing, skipped")
                    continue
                membership = await identity.repo.get_module_membership(
                    user.account_id, organization.id, "hrms"
                )
                if membership is None:
                    await identity.repo.add_module_membership(
                        ModuleMembership(
                            account_id=user.account_id,
                            organization_id=organization.id,
                            module_id="hrms",
                            role_id=module_role.id,
                            status="active",
                        )
                    )
                else:
                    membership.role_id = module_role.id
                    membership.status = "active"
                if key == "contractor":
                    contractor = await demo_contractor_id(session, organization.id)
                    if contractor is not None:
                        await link_contractor_user(
                            session, organization.id, user.account_id, contractor
                        )
                if key == "employee":
                    await add_demo_employee(session, organization.id, user.id, email, name)
                lines.append(f"  {email}  ({role_names[key]})")
            await session.commit()
            return "HRMS sign-ins in '" + organization.name + "':\n" + "\n".join(lines)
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


async def complete_milestones(settings: Settings) -> str:
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            service = BillingService(session, default_tax=settings.finance_default_tax_percent)
            total = 0
            for _ in range(50):  # bounded: 50 batches
                done = await service.complete_due(batch=200)
                await session.commit()
                total += done
                if done < 200:
                    break
        return f"Completed {total} milestone(s)."
    finally:
        await engine.dispose()


REMINDER_BATCH = 500
REMINDER_PAGES = 20  # bounded: 10,000 rows of one kind per run


async def _due_rows[T](session: AsyncSession, fetch: Callable[..., Awaitable[list[T]]]) -> list[T]:
    """The rows one module says are due, a page at a time (bounded)."""
    rows: list[T] = []
    for page in range(REMINDER_PAGES):
        batch = await fetch(session, limit=REMINDER_BATCH, offset=page * REMINDER_BATCH)
        rows.extend(batch)
        if len(batch) < REMINDER_BATCH:
            break
    return rows


async def notify_due_reminders(session: AsyncSession) -> dict[str, int]:
    """Write the reminders that have come due; returns how many new ones of each kind.

    Each module answers "what is due" through its own interface; this only composes the answers.
    A reminder is written once per person (its dedupe key), so running it again writes nothing.
    """
    made = dict.fromkeys(
        ("follow_up_due", "site_visit_soon", "hold_expiring", "invoice_overdue"), 0
    )

    for follow_up in await _due_rows(session, follow_ups_due):
        made["follow_up_due"] += await notify(
            session,
            organization_id=follow_up.organization_id,
            user_id=follow_up.owner_id,
            kind="follow_up_due",
            title="Follow-up due",
            body=follow_up.lead_name,
            link="/sales/leads",
            project_id=follow_up.project_id,
            dedupe_key=f"follow-up:{follow_up.lead_id}:{follow_up.due_at.astimezone(UTC).date()}",
        )
    await session.commit()

    for visit in await _due_rows(session, visits_soon):
        when = visit.scheduled_at.astimezone(UTC)
        made["site_visit_soon"] += await notify(
            session,
            organization_id=visit.organization_id,
            user_id=visit.host_id,
            kind="site_visit_soon",
            title="Site visit coming up",
            body=f"{visit.lead_name} on {when:%d %b} at {when:%H:%M} UTC",
            link="/sales/leads",
            project_id=visit.project_id,
            dedupe_key=f"visit:{visit.visit_id}",
        )
    await session.commit()

    for hold in await _due_rows(session, holds_expiring):
        ends = hold.expires_at.astimezone(UTC)
        made["hold_expiring"] += await notify(
            session,
            organization_id=hold.organization_id,
            user_id=hold.held_by,
            kind="hold_expiring",
            title="A unit hold is about to expire",
            body=f"Unit {hold.unit_number} is held until {ends:%H:%M} UTC",
            link="/inventory",
            project_id=hold.project_id,
            dedupe_key=f"hold:{hold.unit_id}:{ends:%Y-%m-%dT%H}",
        )
    await session.commit()

    finance_viewers: dict[uuid.UUID, list[uuid.UUID]] = {}
    for invoice in await _due_rows(session, overdue_invoices):
        org = invoice.organization_id
        if org not in finance_viewers:
            finance_viewers[org] = await active_user_ids_with_permission(
                session, org, "finance:view"
            )
        for user_id in finance_viewers[org]:
            made["invoice_overdue"] += await notify(
                session,
                organization_id=org,
                user_id=user_id,
                kind="invoice_overdue",
                title="Invoice overdue",
                body=f"{invoice.invoice_number} for {invoice.billed_to}: "
                f"{format_rupees(invoice.balance)} was due on {invoice.due_date:%d %b %Y}",
                link="/finance/invoices",
                project_id=invoice.project_id,
                dedupe_key=f"overdue:{invoice.invoice_id}",
            )
    await session.commit()
    return made


async def notify_due(settings: Settings) -> str:
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            made = await notify_due_reminders(session)
            late = await escalate_overdue(session)
        created = "Created " + ", ".join(f"{n} {kind}" for kind, n in made.items()) + "."
        return f"{created} Escalated {late} overdue approval(s)."
    finally:
        await engine.dispose()


async def purge_attachments(settings: Settings) -> str:
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            removed = await purge_deleted_attachments(session, marketing_storage(settings))
        return f"Deleted {removed} marketing file(s)."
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
            removed["notifications"] = await purge_old_notifications(session)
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
    return await _scan_with(settings, scanner)


async def scan_documents_local(settings: Settings) -> str:
    """Local only: really read each file and refuse one holding the EICAR test string."""
    ensure_local(settings)
    return await _scan_with(settings, LocalSignatureScanner())


async def check_scanner(settings: Settings) -> str:
    """Prove the malware scanner works before it is relied on: the daemon is reachable, a clean
    file passes and the standard EICAR test file is refused. Exits naming the missing piece."""
    if not settings.clamav_host:
        raise SystemExit(
            "No malware scanner is configured: set CLAMAV_HOST (and CLAMAV_PORT, default 3310) to a"
            " running clamd. The local content scanner is not malware protection."
        )
    scanner = ClamdScanner(settings.clamav_host, settings.clamav_port, timeout=15)

    async def one(data: bytes) -> AsyncIterator[bytes]:
        yield data

    try:
        clean = await scanner.is_clean(one(b"%PDF-1.4\n% a harmless test file\n"))
        eicar = await scanner.is_clean(one(LocalSignatureScanner.SIGNATURES[0]))
    except (OSError, TimeoutError, RuntimeError) as exc:
        raise SystemExit(
            f"clamd at {settings.clamav_host}:{settings.clamav_port} did not answer: {exc}"
        ) from exc
    if not clean or eicar:
        raise SystemExit(
            "clamd answered, but it did not pass a clean file and refuse the EICAR test file."
        )
    where = f"{settings.clamav_host}:{settings.clamav_port}"
    return f"clamd at {where}: a clean file passed and the EICAR test file was refused."


async def _scan_with(settings: Settings, scanner: Scanner) -> str:
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            storage = document_storage(settings)
            counts = await scan_pending(session, storage, scanner)
            planning = await scan_planning_files(session, storage, scanner)
            counts = {k: counts[k] + planning[k] for k in counts}
        return "Scanned: " + ", ".join(f"{n} {status}" for status, n in counts.items()) + "."
    finally:
        await engine.dispose()


async def purge_documents(settings: Settings) -> str:
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            removed = await purge_deleted(session, document_storage(settings))
        return f"Removed {removed} deleted document(s)."
    finally:
        await engine.dispose()


async def send_messages(settings: Settings) -> str:
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            report = await Dispatcher(session, settings, build_email_sender(settings)).run()
        return report.text()
    finally:
        await engine.dispose()


async def run_automations(settings: Settings) -> str:
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            seen, report = await AutomationRunner(session, settings).run_all()
        return (
            f"Ran {seen} automation(s): {report.handled} lead(s) handled, {report.done} done, "
            f"{report.partial} partly done, {report.failed} failed, {report.skipped} skipped."
        )
    finally:
        await engine.dispose()


async def run_forecasts(settings: Settings) -> str:
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            counts = await process_forecast_jobs(session)
        return (
            f"Forecast jobs: {counts['succeeded']} done, {counts['failed']} failed or retrying, "
            f"{counts['recovered']} recovered from a lost worker, "
            f"{counts['refreshed']} refreshed because their records changed."
        )
    finally:
        await engine.dispose()


async def run_fpna_automation(settings: Settings) -> str:
    from app.modules.fpna.automation import run_scheduled

    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            counts = await run_scheduled(session)
        return (
            f"Financial automation: {counts['rules_run']} rule(s) run for "
            f"{counts['projects']} project(s), {counts['failed']} failed (tried again next pass)."
        )
    finally:
        await engine.dispose()


async def grant_planning_roles(
    settings: Settings,
    organization: str,
    mapping: dict[str, Any],
    *,
    apply: bool,
    allow_sensitive: bool,
) -> str:
    import uuid

    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            report = await apply_mapping(
                session,
                uuid.UUID(organization),
                mapping,
                apply=apply,
                allow_sensitive=allow_sensitive,
            )
        lines = [
            f"{'ADDED' if g.added else 'already held'}: {g.role} / {g.key} ({g.table})"
            for g in report.grants
        ]
        lines += [f"skipped: {s}" for s in report.skipped]
        lines.append(
            f"{'Applied' if report.applied else 'Dry run (no change)'}: {report.added} grant(s)."
        )
        return "\n".join(lines)
    finally:
        await engine.dispose()


async def escalate_actions(settings: Settings) -> str:
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            raised = await raise_overdue_collections(session)
            escalated = await escalate_late_actions(session)
            await session.commit()
        return f"Actions: {raised} overdue collection(s) raised, {escalated} escalated."
    finally:
        await engine.dispose()


async def process_outbox(settings: Settings) -> str:
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            report = await OutboxProcessor(session).process_batch()
        return report.text()
    finally:
        await engine.dispose()


async def run_campaigns(settings: Settings) -> str:
    from app.modules.outreach.scheduling import run_campaign_schedule

    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            report = await run_campaign_schedule(session, settings)
        return report.text()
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
    demo = commands.add_parser(
        "seed-hrms-demo", help="add demo contract-workforce data to a local organization"
    )
    demo.add_argument("--organization", default=DEV_ORGANIZATION)
    logins = commands.add_parser(
        "seed-hrms-logins", help="add one sign-in per HRMS role to a local organization"
    )
    logins.add_argument("--organization", default=DEV_ORGANIZATION)
    logins.add_argument("--password", default=DEV_PASSWORD)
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
    commands.add_parser("notify-due", help="write the in-app reminders that have come due")
    commands.add_parser(
        "complete-milestones", help="complete the payment milestones that reached their date"
    )
    commands.add_parser("purge-attachments", help="delete files of removed marketing uploads")
    scan = commands.add_parser("scan-documents", help="virus scan uploaded owner documents")
    scan.add_argument("--trust", action="store_true", help="local only: mark clean, no scan")
    scan.add_argument(
        "--local",
        action="store_true",
        help="local only: scan content for the EICAR test string (no ClamAV needed)",
    )
    commands.add_parser("purge-documents", help="remove files of deleted owner documents")
    commands.add_parser(
        "check-scanner", help="prove the clamd scanner passes a clean file and refuses EICAR"
    )
    commands.add_parser(
        "send-messages", help="send queued campaign messages and place queued AI calls"
    )
    commands.add_parser("run-automations", help="run every active automation once")
    commands.add_parser("run-forecasts", help="work out the cash flow forecasts that are waiting")
    commands.add_parser(
        "run-fpna-automation",
        help="run the financial planning rules once a month per project (no money moves)",
    )
    commands.add_parser(
        "escalate-actions", help="raise overdue collection actions and escalate late ones"
    )
    grant = commands.add_parser(
        "grant-planning-roles", help="grant planning permission keys to roles (dry run by default)"
    )
    grant.add_argument("--organization", required=True, help="organization id")
    grant.add_argument("--mapping", required=True, help='JSON file: {"roles": {"Role": [keys]}}')
    grant.add_argument("--apply", action="store_true", help="write the grants (default: show only)")
    grant.add_argument(
        "--allow-sensitive", action="store_true", help="also grant sensitive keys named in the file"
    )
    commands.add_parser("process-outbox", help="process pending CRM domain outbox events")
    commands.add_parser(
        "run-campaigns", help="start, complete and repeat campaigns; queue planned sends"
    )
    commands.add_parser(
        "check-storage", help="test the S3 bucket and credentials (write, read, delete)"
    )
    copy = commands.add_parser(
        "copy-files-to-s3", help="copy the uploaded files from the server's disk to the S3 bucket"
    )
    copy.add_argument("--dry-run", action="store_true", help="count what would be copied")
    args = parser.parse_args(argv)

    if args.command == "seed-hrms-demo":
        sys.stdout.write(
            asyncio.run(seed_hrms_demo_data(get_settings(), organization_name=args.organization))
            + "\n"
        )
        return 0
    if args.command == "seed-hrms-logins":
        sys.stdout.write(
            asyncio.run(
                seed_hrms_logins_data(
                    get_settings(), organization_name=args.organization, password=args.password
                )
            )
            + "\n"
        )
        sys.stdout.write(f"Password for all of them: {args.password}\n")
        return 0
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
    if args.command == "check-storage":
        sys.stdout.write(asyncio.run(check_storage(get_settings())) + "\n")
        return 0
    if args.command == "copy-files-to-s3":
        sys.stdout.write(asyncio.run(copy_files_to_s3(get_settings(), dry_run=args.dry_run)) + "\n")
        return 0
    if args.command == "scan-documents":
        sys.stdout.write(
            asyncio.run(
                scan_documents_local(get_settings())
                if args.local
                else scan_documents(get_settings(), trust=args.trust)
            )
            + "\n"
        )
        return 0
    if args.command == "check-scanner":
        sys.stdout.write(asyncio.run(check_scanner(get_settings())) + "\n")
        return 0
    if args.command == "purge-documents":
        sys.stdout.write(asyncio.run(purge_documents(get_settings())) + "\n")
        return 0
    if args.command == "sweep-holds":
        sys.stdout.write(asyncio.run(sweep_holds(get_settings())) + "\n")
        return 0
    if args.command == "notify-due":
        sys.stdout.write(asyncio.run(notify_due(get_settings())) + "\n")
        return 0
    if args.command == "complete-milestones":
        sys.stdout.write(asyncio.run(complete_milestones(get_settings())) + "\n")
        return 0
    if args.command == "purge-attachments":
        sys.stdout.write(asyncio.run(purge_attachments(get_settings())) + "\n")
        return 0
    if args.command == "purge-expired":
        sys.stdout.write(asyncio.run(purge_expired(get_settings())) + "\n")
        return 0
    if args.command == "send-messages":
        sys.stdout.write(asyncio.run(send_messages(get_settings())) + "\n")
        return 0
    if args.command == "run-automations":
        sys.stdout.write(asyncio.run(run_automations(get_settings())) + "\n")
        return 0
    if args.command == "escalate-actions":
        sys.stdout.write(asyncio.run(escalate_actions(get_settings())) + "\n")
        return 0
    if args.command == "grant-planning-roles":
        sys.stdout.write(
            asyncio.run(
                grant_planning_roles(
                    get_settings(),
                    args.organization,
                    json.loads(Path(args.mapping).read_text()),
                    apply=args.apply,
                    allow_sensitive=args.allow_sensitive,
                )
            )
            + "\n"
        )
        return 0
    if args.command == "run-forecasts":
        sys.stdout.write(asyncio.run(run_forecasts(get_settings())) + "\n")
        return 0
    if args.command == "run-fpna-automation":
        sys.stdout.write(asyncio.run(run_fpna_automation(get_settings())) + "\n")
        return 0
    if args.command == "process-outbox":
        sys.stdout.write(asyncio.run(process_outbox(get_settings())) + "\n")
        return 0
    if args.command == "run-campaigns":
        sys.stdout.write(asyncio.run(run_campaigns(get_settings())) + "\n")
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
