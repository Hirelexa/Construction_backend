"""Sends queued messages: ``python -m app.cli send-messages`` every minute, and a first batch inside
the request that queued them (``SendService``).

Each run takes the queued rows whose time has come with ``FOR UPDATE SKIP LOCKED``, in small
batches committed one at a time, so two runs never take the same row. Before sending it looks at
the lead again (a lead who opted out after the message was queued is skipped), renders the template
and hands the message to its provider:

- email: ``app.core.mailer`` (the console locally, SMTP when ``SMTP_HOST`` is set), with an
  unsubscribe link at the bottom;
- WhatsApp and SMS: ``OUTREACH_WHATSAPP_PROVIDER`` / ``OUTREACH_SMS_PROVIDER``. Only ``log`` exists:
  it writes the message to the server log and marks it delivered. Nothing leaves the server.
- calls: the voice module (Sarvam), at most ``OUTREACH_MAX_CALLS_PER_RUN`` per run and only within
  the project's calling hours; outside them the call stays queued.

A failed email, WhatsApp or SMS is tried again later, up to 3 attempts. A call is never retried
automatically (as for calls started by hand).
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.mailer import Email, EmailSender
from app.modules.outreach.models import MessageTemplate, OutreachMessage
from app.modules.outreach.rendering import (
    LinkTarget,
    UnsubscribeTarget,
    Values,
    email_footer,
    link_token,
    render,
    render_subject,
    skip_reason,
    unsubscribe_token,
    uses_visit,
    visit_text,
    with_links,
)
from app.modules.outreach.repository import LeadFacts, OutreachRepository
from app.modules.voice.interface import start_lead_call

logger = logging.getLogger(__name__)
log_provider_logger = logging.getLogger("app.outreach.log")

MAX_ATTEMPTS = 3
BATCH = 20
RUN_LIMIT = 1000  # messages per dispatcher run (bounded); the next run carries on
CALL_WAIT = timedelta(minutes=15)  # outside the calling hours, or the lead is on another call
CALL_ACTOR = "Campaign calls"
AUTOMATION_CALL_ACTOR = "Automation calls"
LABELS = {"whatsapp": "WhatsApp", "sms": "SMS", "email": "Email", "call": "AI calling"}


@dataclass
class DispatchReport:
    sent: int = 0  # sent or delivered
    failed: int = 0
    skipped: int = 0
    retrying: int = 0
    calls_started: int = 0
    calls_waiting: int = 0

    def text(self) -> str:
        return (
            f"Sent {self.sent}, failed {self.failed}, skipped {self.skipped}, "
            f"retrying {self.retrying}; calls started {self.calls_started}, "
            f"waiting {self.calls_waiting}."
        )


class PermanentError(Exception):
    """A message that can never go out as it is (no provider, a bad address): no retry."""


def unsubscribe_link(settings: Settings, secret: str, row: OutreachMessage) -> str:
    if row.lead_id is None:
        raise PermanentError("Only a message to a lead carries an unsubscribe link.")
    token = unsubscribe_token(
        secret, UnsubscribeTarget(row.organization_id, row.project_id, row.lead_id)
    )
    return f"{settings.app_base_url.rstrip('/')}/unsubscribe/{token}"


def _now() -> datetime:
    return datetime.now(UTC)


class Dispatcher:
    def __init__(self, session: AsyncSession, settings: Settings, sender: EmailSender) -> None:
        self.session = session
        self.settings = settings
        self.sender = sender
        self.repo = OutreachRepository(session)

    async def run(
        self,
        *,
        limit: int = RUN_LIMIT,
        calls: bool = True,
        campaign_id: uuid.UUID | None = None,
        organization_id: uuid.UUID | None = None,
    ) -> DispatchReport:
        report = DispatchReport()
        handled = 0
        while handled < limit:
            rows = await self.repo.due(
                calls=False,
                limit=min(BATCH, limit - handled),
                campaign_id=campaign_id,
                organization_id=organization_id,
            )
            if not rows:
                break
            await self._send_batch(rows, report)
            await self.session.commit()
            handled += len(rows)
        if calls:
            await self._calls(report, organization_id=organization_id)
        await self.session.commit()
        return report

    # --- email, WhatsApp, SMS ----------------------------------------------------------------

    async def _send_batch(self, rows: list[OutreachMessage], report: DispatchReport) -> None:
        # A message not addressed to a lead has no lead to send to: it is skipped below.
        lead_ids = [r.lead_id for r in rows if r.lead_id is not None]
        leads = await self.repo.leads(lead_ids)
        consents = await self.repo.consent_map(lead_ids)
        templates = await self.repo.templates_by_id([r.template_id for r in rows if r.template_id])
        projects = await self.repo.project_facts([r.project_id for r in rows])
        owners = await self.repo.user_names(None, [lead.owner_id for lead in leads.values()])
        visits = await self.repo.visits([r.site_visit_id for r in rows if r.site_visit_id])
        assets = await self.repo.assets_by_id(
            [a for t in templates.values() for a in (t.asset_ids or ())]
        )
        for row in rows:
            lead = leads.get(row.lead_id) if row.lead_id is not None else None
            reason = (
                "lead_unavailable"
                if lead is None
                else skip_reason(
                    row.channel,
                    usable=lead.usable,
                    consent=consents.get((lead.id, row.channel)),
                    phone=lead.phone,
                    email=lead.email,
                )
            )
            if reason is not None or lead is None:
                self._skip(row, reason or "lead_unavailable", report)
                continue
            template = templates.get(row.template_id) if row.template_id else None
            if template is None or template.archived:
                self._fail(row, "The template was archived before the message went out.", report)
                continue
            if template.approval != "approved":
                self._fail(row, "The template was changed and is not approved any more.", report)
                continue
            project = projects.get(row.project_id)
            project_name = project.name if project else ""
            visit = visits.get(row.site_visit_id) if row.site_visit_id else None
            if uses_visit(template.subject, template.body) and (
                visit is None or visit.status != "scheduled"
            ):
                self._fail(
                    row, "The site visit this message is about is no longer planned.", report
                )
                continue
            values = Values.of(
                first_name=lead.first_name,
                last_name=lead.last_name,
                project_name=project_name,
                owner_name=owners.get(lead.owner_id) if lead.owner_id else None,
                project_city=project.city if project else None,
                project_address=project.address if project else None,
                visit=visit_text(visit.scheduled_at, project.timezone, visit.host_name)
                if visit is not None and project is not None
                else None,
            )
            row.body = with_links(render(template.body, values), self._links(row, template, assets))
            row.subject = render_subject(template.subject, values) if template.subject else None
            row.attempts += 1
            try:
                await self._deliver(row, lead, template, project_name)
            except PermanentError as exc:
                self._fail(row, str(exc), report)
            except Exception as exc:  # any provider failure: try again later
                logger.warning(
                    "Outreach message %s failed on attempt %s: %s",
                    row.id,
                    row.attempts,
                    type(exc).__name__,
                )
                self._retry(row, type(exc).__name__, report)
            else:
                row.error = None
                report.sent += 1

    def _links(
        self, row: OutreachMessage, template: MessageTemplate, assets: dict[uuid.UUID, Any]
    ) -> list[tuple[str, str]]:
        """One tracked link per usable content item of the template (archived or not yet
        scanned items are left out)."""
        base = self.settings.app_base_url.rstrip("/")
        secret = self.settings.jwt_secret.get_secret_value()
        links = []
        for asset_id in template.asset_ids or ():
            asset = assets.get(asset_id)
            if asset is None or asset.archived or asset.scan_status != "clean":
                continue
            token = link_token(secret, LinkTarget(row.organization_id, row.id, asset.id))
            links.append((asset.name, f"{base}/l/{token}"))
        return links

    async def _deliver(
        self, row: OutreachMessage, lead: LeadFacts, template: MessageTemplate, project_name: str
    ) -> None:
        now = _now()
        if row.channel == "email":
            address = lead.email or ""
            link = unsubscribe_link(self.settings, self.settings.jwt_secret.get_secret_value(), row)
            try:
                email = Email(
                    to=address,
                    subject=row.subject or template.name,
                    text=(row.body or "") + email_footer(project_name, link),
                )
            except ValueError as exc:
                raise PermanentError("The lead's email address cannot be used.") from exc
            row.to_address = address
            await self.sender.send(email)
            row.provider = self.settings.email_backend
            row.status = "sent"
            row.sent_at = now
            return
        provider = self.settings.outreach_provider(row.channel)
        if provider is None:
            raise PermanentError(f"{LABELS[row.channel]} is not set up on this server.")
        row.to_address = lead.phone
        # The only provider so far: the message is written to the server log, nothing leaves.
        log_provider_logger.info(
            "%s to=%s template=%s\n%s",
            row.channel.upper(),
            lead.phone,
            template.provider_template_id or template.name,
            row.body,
        )
        row.provider = provider
        row.provider_message_id = f"log-{row.id}"
        row.status = "delivered"
        row.sent_at = now
        row.delivered_at = now

    @staticmethod
    def _skip(row: OutreachMessage, reason: str, report: DispatchReport) -> None:
        row.status = "skipped"
        row.skip_reason = reason
        row.error = None
        report.skipped += 1

    @staticmethod
    def _fail(row: OutreachMessage, error: str, report: DispatchReport) -> None:
        row.status = "failed"
        row.error = error[:300]
        report.failed += 1

    @staticmethod
    def _retry(row: OutreachMessage, what: str, report: DispatchReport) -> None:
        if row.attempts >= MAX_ATTEMPTS:
            row.status = "failed"
            row.error = f"Could not send after {row.attempts} attempts ({what})."[:300]
            report.failed += 1
            return
        row.error = f"Attempt {row.attempts} failed ({what}); trying again soon."[:300]
        row.next_attempt_at = _now() + timedelta(minutes=2**row.attempts)
        report.retrying += 1

    # --- calls ---------------------------------------------------------------------------------

    async def _calls(self, report: DispatchReport, *, organization_id: uuid.UUID | None) -> None:
        most = self.settings.outreach_max_calls_per_run
        picks = 0
        while report.calls_started < most and picks < most * 4:
            rows = await self.repo.due(calls=True, limit=1, organization_id=organization_id)
            if not rows:
                return
            picks += 1
            await self._call(rows[0], report)
            await self.session.commit()

    async def _call(self, row: OutreachMessage, report: DispatchReport) -> None:
        lead_id = row.lead_id
        if lead_id is None:
            self._skip(row, "lead_unavailable", report)
            return
        lead = (await self.repo.leads([lead_id])).get(lead_id)
        consent = (await self.repo.consent_map([lead_id])).get((lead_id, "call"))
        reason = (
            "lead_unavailable"
            if lead is None
            else skip_reason(
                "call", usable=lead.usable, consent=consent, phone=lead.phone, email=lead.email
            )
        )
        if reason is not None or lead is None:
            self._skip(row, reason or "lead_unavailable", report)
            return
        phone = lead.phone

        async def placed(call_id: uuid.UUID) -> None:
            # In the same transaction as the call row, so the message is never sent twice.
            row.status = "sent"
            row.provider = "sarvam"
            row.provider_message_id = str(call_id)
            row.to_address = phone
            row.sent_at = _now()
            row.attempts += 1
            row.error = None

        result = await start_lead_call(
            self.session,
            self.settings,
            organization_id=row.organization_id,
            project_id=row.project_id,
            lead_id=lead_id,
            initiated_by=row.queued_by,
            actor_label=AUTOMATION_CALL_ACTOR if row.automation_id else CALL_ACTOR,
            idempotency_key=f"outreach-{row.id}",
            on_queued=placed,
        )
        outcome = result.outcome
        if outcome in ("started", "uncertain"):
            if row.status == "queued" and result.call_id is not None:  # placed by an earlier run
                await placed(result.call_id)
            if outcome == "uncertain":
                row.error = "Sarvam's answer was unclear; the call result arrives later."
            report.calls_started += 1
            report.sent += 1
        elif outcome == "failed":
            self._fail(row, "Sarvam refused the call.", report)
        elif outcome in ("outside_hours", "busy"):
            row.next_attempt_at = _now() + CALL_WAIT
            report.calls_waiting += 1
        elif outcome == "dnc":
            self._skip(row, "opted_out", report)
        elif outcome == "unavailable":
            self._skip(row, "lead_unavailable", report)
        elif outcome == "no_phone":
            self._skip(row, "no_phone", report)
        else:  # not_configured
            row.attempts += 1
            self._fail(row, "AI calling is not set up on this server.", report)
