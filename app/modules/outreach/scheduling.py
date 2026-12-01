"""Planned sends and the ``run-campaigns`` job.

A planned send is "WhatsApp with template X at this moment" on an engagement campaign. It waits
while the campaign has not started; once the moment has come and the campaign runs, the job queues
it exactly like "Send now" (same consent and skip rules, a member already reached is left alone)
and the ``send-messages`` dispatcher delivers it. A send whose campaign ended first is cancelled.

``python -m app.cli run-campaigns`` (every minute) does, in order:

1. the campaigns' calendar (leads module): scheduled campaigns whose start date has come start
   (their members are fixed then), running ones past their end date complete, and a recurring
   campaign that started gets its next occurrence;
2. copies the planned sends of each new occurrence, moved by the repeat interval;
3. queues the planned sends that are due;
4. virus scans uploaded content files (ClamAV; trusted locally).

Rows are taken with ``FOR UPDATE SKIP LOCKED`` in bounded batches, so two runs never act twice.
"""

import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.files import ClamdScanner, Scanner, TrustAllScanner
from app.core.storage import document_storage
from app.modules.auth.dependencies import (
    AuthContext,
    ClientInfo,
    record_audit,
    record_system_audit,
)
from app.modules.leads.interface import advance_campaigns
from app.modules.outreach.assets import scan_assets
from app.modules.outreach.dispatcher import LABELS
from app.modules.outreach.models import ScheduledSend
from app.modules.outreach.repository import OutreachRepository
from app.modules.outreach.schemas import ScheduledSendIn, ScheduledSendOut, ScheduledSendsOut
from app.modules.outreach.sending import (
    campaign_template_problem,
    delivery_for,
    rules_of,
)

JOB_LABEL = "Campaign schedule"
BATCH = 50
MAX_PLANNED = 20  # planned sends waiting on one campaign
FURTHEST = timedelta(days=366)


@dataclass
class ScheduleReport:
    started: int = 0
    completed: int = 0
    repeated: int = 0
    sends_queued: int = 0
    sends_failed: int = 0
    sends_cancelled: int = 0
    files_scanned: int = 0

    def text(self) -> str:
        return (
            f"Campaigns started {self.started}, completed {self.completed}, next occurrences "
            f"{self.repeated}; planned sends queued {self.sends_queued}, failed "
            f"{self.sends_failed}, cancelled {self.sends_cancelled}; content files scanned "
            f"{self.files_scanned}."
        )


def _out(row: ScheduledSend, template_name: str | None) -> ScheduledSendOut:
    return ScheduledSendOut(
        id=row.id,
        channel=row.channel,
        template_id=row.template_id,
        template_name=template_name,
        send_at=row.send_at,
        status=row.status,
        result=row.result,
        created_at=row.created_at,
        done_at=row.done_at,
    )


class ScheduleService:
    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self.repo = OutreachRepository(session)

    async def _campaign(
        self, ctx: AuthContext, project_id: uuid.UUID, campaign_id: uuid.UUID
    ) -> Any:
        org = ctx.organization.id
        if await self.repo.project_name(org, project_id) is None:
            raise NotFoundError("Project not found.")
        campaign = await self.repo.campaign(org, project_id, campaign_id)
        if campaign is None:
            raise NotFoundError("Campaign not found.")
        return campaign

    async def list(
        self, ctx: AuthContext, project_id: uuid.UUID, campaign_id: uuid.UUID
    ) -> ScheduledSendsOut:
        await self._campaign(ctx, project_id, campaign_id)
        rows = await self.repo.scheduled_sends(ctx.organization.id, campaign_id)
        return ScheduledSendsOut(items=[_out(r[0], r.template_name) for r in rows])

    async def plan(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        campaign_id: uuid.UUID,
        data: ScheduledSendIn,
    ) -> ScheduledSendsOut:
        org = ctx.organization.id
        campaign = await self._campaign(ctx, project_id, campaign_id)
        if campaign.kind != "engagement":
            raise ConflictError(
                "Only an engagement campaign sends messages: it reaches leads already here."
            )
        if campaign.status not in ("draft", "scheduled", "running"):
            raise ConflictError("This campaign is over: it sends nothing more.")
        now = datetime.now(UTC)
        if data.send_at <= now:
            raise UnprocessableError("Choose a moment in the future, or send now.")
        if data.send_at > now + FURTHEST:
            raise UnprocessableError("Plan a send at most a year ahead.")
        if delivery_for(self.settings, data.channel) is None:
            raise ConflictError(f"{LABELS[data.channel]} is not set up on this server.")
        if data.template_id is not None:
            problem = await campaign_template_problem(
                self.repo, org, project_id, data.template_id, data.channel
            )
            if problem is not None:
                raise ConflictError(problem[0]) if problem[1] else UnprocessableError(problem[0])
        if await self.repo.count_planned(campaign_id) >= MAX_PLANNED:
            raise ConflictError(f"A campaign can have at most {MAX_PLANNED} planned sends.")
        row = ScheduledSend(
            organization_id=org,
            project_id=project_id,
            campaign_id=campaign_id,
            channel=data.channel,
            template_id=data.template_id,
            send_at=data.send_at,
            created_by=ctx.user.id,
        )
        self.session.add(row)
        await self.session.flush()
        await record_audit(
            self.session,
            ctx,
            client,
            category="Marketing",
            action="Planned campaign send",
            detail=f"{campaign.name}: {LABELS[data.channel]} at {data.send_at.isoformat()}",
            target_type="campaign",
            target_id=campaign_id,
        )
        await self.session.commit()
        return await self.list(ctx, project_id, campaign_id)

    async def cancel(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        campaign_id: uuid.UUID,
        send_id: uuid.UUID,
    ) -> ScheduledSendsOut:
        campaign = await self._campaign(ctx, project_id, campaign_id)
        row = await self.repo.scheduled_send(ctx.organization.id, campaign_id, send_id, lock=True)
        if row is None:
            raise NotFoundError("Planned send not found.")
        if row.status != "planned":
            raise ConflictError("This send is no longer planned.")
        row.status, row.result, row.done_at = "cancelled", "Cancelled by hand.", datetime.now(UTC)
        await record_audit(
            self.session,
            ctx,
            client,
            category="Marketing",
            action="Cancelled planned campaign send",
            detail=f"{campaign.name}: {LABELS[row.channel]} at {row.send_at.isoformat()}",
            target_type="campaign",
            target_id=campaign_id,
        )
        await self.session.commit()
        return await self.list(ctx, project_id, campaign_id)


async def _queue_due(session: AsyncSession, settings: Settings, report: ScheduleReport) -> None:
    repo = OutreachRepository(session)
    for _ in range(20):  # bounded: at most 1,000 planned sends per run
        rows = await repo.due_sends(BATCH)
        if not rows:
            return
        for row in rows:
            send: ScheduledSend = row[0]
            send.done_at = datetime.now(UTC)
            if row.campaign_status != "running":
                send.status, send.result = "cancelled", "The campaign ended before this send."
                report.sends_cancelled += 1
                continue
            campaign = await repo.campaign(send.organization_id, send.project_id, send.campaign_id)
            problem: str | None = None
            if delivery_for(settings, send.channel) is None:
                problem = f"{LABELS[send.channel]} is not set up on this server."
            elif send.template_id is not None:
                found = await campaign_template_problem(
                    repo, send.organization_id, send.project_id, send.template_id, send.channel
                )
                problem = found[0] if found else None
            if problem is not None or campaign is None:
                send.status, send.result = "failed", (problem or "Campaign not found.")[:300]
                report.sends_failed += 1
                continue
            written = await repo.queue(
                send.organization_id,
                send.project_id,
                rules_of(campaign),
                send.channel,
                send.template_id,
                send.created_by,
            )
            queued = sum(1 for r in written if r.status == "queued")
            skipped = Counter(r.skip_reason for r in written if r.status == "skipped")
            send.status = "done"
            send.result = f"{queued} queued, {sum(skipped.values())} skipped."
            report.sends_queued += 1
            await record_system_audit(
                session,
                send.organization_id,
                label=JOB_LABEL,
                category="Marketing",
                action="Sent campaign messages",
                detail=f"{campaign.name}: {LABELS[send.channel]}, {send.result}",
                target_type="campaign",
                target_id=send.campaign_id,
            )
        await session.commit()


def _scanner(settings: Settings) -> Scanner | None:
    """ClamAV when ``CLAMAV_HOST`` is set; locally (and in tests) files are trusted; otherwise
    uploaded files wait until a scanner is configured."""
    if settings.clamav_host:
        return ClamdScanner(settings.clamav_host, settings.clamav_port)
    if settings.environment in ("local", "test"):
        return TrustAllScanner()
    return None


async def run_campaign_schedule(session: AsyncSession, settings: Settings) -> ScheduleReport:
    """What ``app.cli run-campaigns`` does once (see the module docstring)."""
    report = ScheduleReport()
    scanner = _scanner(settings)
    if scanner is not None:
        report.files_scanned = await scan_assets(session, document_storage(settings), scanner)
    calendar = await advance_campaigns(session)
    report.started, report.completed = calendar.started, calendar.completed
    repo = OutreachRepository(session)
    for source, target, days in calendar.repeated:
        await repo.copy_planned(source, target, days)
        report.repeated += 1
    await session.commit()
    await _queue_due(session, settings, report)
    await session.commit()
    return report
