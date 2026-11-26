"""Sending a running engagement campaign's message, and what became of each message.

Only a running engagement campaign sends, and only to its fixed members (``lead_campaign_members``).
A dry run counts who would get it and who would be skipped, and why, without writing anything. A
real send writes one row per member: queued, or skipped with the reason. A member already reached on
this channel is left alone, so pressing send twice queues nothing new; a member skipped before is
looked at again. The first 50 messages (not calls) go out during the request; the dispatcher sends
the rest.
"""

import base64
import binascii
import uuid
from collections import Counter
from datetime import datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.mailer import EmailSender
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.leads.interface import campaign_audience_query
from app.modules.outreach.dispatcher import LABELS, Dispatcher
from app.modules.outreach.rendering import uses_visit
from app.modules.outreach.repository import CampaignRules, OutreachRepository, lead_number
from app.modules.outreach.schemas import (
    CHANNEL_ORDER,
    AssetClicks,
    CallResult,
    ChannelReach,
    ChannelSummary,
    Delivery,
    MessageRow,
    MessagesPage,
    ReachPreview,
    SendRequest,
    SendResult,
    SentFromApp,
    SkipReason,
)
from app.modules.outreach.templates import approval_problem
from app.modules.voice.interface import calling_configured

IN_REQUEST = 50  # messages sent during the request; the dispatcher sends the rest
STATUS_WORDS = {"draft": "a draft", "scheduled": "scheduled", "completed": "completed"}
# A campaign's channels (leads module) that this module sends on.
SENDING_CHANNELS = {"whatsapp": "whatsapp", "sms": "sms", "email": "email", "ai_calling": "call"}
VISIT_ONLY = (
    "This template uses the site visit placeholders, which only work in an automation on a "
    "site visit. Choose another template."
)


def rules_of(campaign: Any) -> CampaignRules:
    return CampaignRules(
        campaign_id=campaign.id,
        skip_booked=bool(campaign.skip_booked),
        skip_contacted_days=campaign.skip_contacted_days,
    )


def cost_of(settings: Any, channel: str) -> Decimal | None:
    return getattr(settings, f"cost_{channel}", None) if settings is not None else None


async def campaign_template_problem(
    repo: OutreachRepository, org: uuid.UUID, project: uuid.UUID, template_id: uuid.UUID,
    channel: str,
) -> tuple[str, bool] | None:  # fmt: skip
    """Why this template cannot be used for a campaign send on ``channel``: (sentence, whether it
    is a conflict rather than a bad choice). None when it can."""
    template = await repo.template(org, project, template_id)
    if template is None:
        return "Choose a template of this project.", False
    if template.archived:
        return "This template is archived. Restore it or choose another.", True
    if template.channel != channel:
        return (
            f"This is a {LABELS[template.channel]} template: choose a {LABELS[channel]} one.",
            False,
        )
    problem = approval_problem(template)
    if problem is not None:
        return problem, True
    if uses_visit(template.subject, template.body):
        return VISIT_ONLY, False
    return None


def delivery_for(settings: Settings, channel: str) -> Delivery | None:
    """Where a channel's messages go on this server; None when it is not set up."""
    if channel == "email":
        return settings.email_backend
    if channel == "call":
        return "sarvam" if calling_configured(settings) else None
    return settings.outreach_provider(channel)


def encode_cursor(moment: datetime, ident: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(f"{moment.isoformat()}|{ident}".encode()).decode()


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        moment, _, ident = base64.urlsafe_b64decode(cursor.encode()).decode().partition("|")
        parsed = datetime.fromisoformat(moment)
        if parsed.tzinfo is None:
            raise ValueError("naive")
        return parsed, uuid.UUID(ident)
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise UnprocessableError("The cursor is not valid.") from exc


class SendService:
    def __init__(self, session: AsyncSession, settings: Settings, sender: EmailSender) -> None:
        self.session = session
        self.settings = settings
        self.sender = sender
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

    async def send(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        campaign_id: uuid.UUID,
        data: SendRequest,
    ) -> SendResult:
        org = ctx.organization.id
        campaign = await self._campaign(ctx, project_id, campaign_id)
        if campaign.kind != "engagement":
            raise ConflictError(
                "Only an engagement campaign sends messages: it reaches leads already here."
            )
        if campaign.status != "running":
            raise ConflictError(
                f"Only a running campaign sends messages. This one is "
                f"{STATUS_WORDS.get(campaign.status, campaign.status)}."
            )
        if data.template_id is not None:
            problem = await campaign_template_problem(
                self.repo, org, project_id, data.template_id, data.channel
            )
            if problem is not None:
                raise ConflictError(problem[0]) if problem[1] else UnprocessableError(problem[0])
        delivery = delivery_for(self.settings, data.channel)
        rules = rules_of(campaign)

        if data.dry_run:
            will_send, already, skipped = 0, 0, Counter[str]()
            for row in await self.repo.dry_run(org, project_id, rules, data.channel):
                if row.already:
                    already += row.people
                elif row.reason is None:
                    will_send += row.people
                else:
                    skipped[row.reason] += row.people
            return SendResult(
                dry_run=True,
                channel=data.channel,
                will_send=will_send,
                skipped=cast(dict[SkipReason, int], dict(skipped)),
                already_sent=already,
                delivery=delivery,
            )

        if delivery is None:
            raise ConflictError(f"{LABELS[data.channel]} is not set up on this server.")
        written = await self.repo.queue(
            org, project_id, rules, data.channel, data.template_id, ctx.user.id
        )
        queued = sum(1 for r in written if r.status == "queued")
        skipped = Counter(r.skip_reason for r in written if r.status == "skipped")
        already = await self.repo.member_count(org, campaign_id) - len(written)
        await record_audit(
            self.session,
            ctx,
            client,
            category="Marketing",
            action="Sent campaign messages",
            detail=(
                f"{campaign.name}: {LABELS[data.channel]}, {queued} queued, "
                f"{sum(skipped.values())} skipped, {already} already sent"
            ),
            target_type="campaign",
            target_id=campaign_id,
        )
        await self.session.commit()

        sent_now = 0
        if data.channel != "call" and queued:
            report = await Dispatcher(self.session, self.settings, self.sender).run(
                limit=IN_REQUEST, calls=False, campaign_id=campaign_id, organization_id=org
            )
            sent_now = report.sent
        return SendResult(
            dry_run=False,
            channel=data.channel,
            will_send=queued,
            skipped=cast(dict[SkipReason, int], dict(skipped)),
            already_sent=already,
            sent_now=sent_now,
            still_queued=await self.repo.count_queued(org, campaign_id, data.channel),
            delivery=delivery,
        )

    async def reach(
        self, ctx: AuthContext, project_id: uuid.UUID, campaign_id: uuid.UUID
    ) -> ReachPreview:
        """Before (or while) a campaign sends: per sending channel, who a send would reach now,
        who would be skipped and why, and the estimated cost. Writes nothing."""
        org = ctx.organization.id
        campaign = await self._campaign(ctx, project_id, campaign_id)
        if campaign.kind != "engagement":
            raise ConflictError(
                "Only an engagement campaign sends messages: it reaches leads already here."
            )
        started = campaign.status in ("running", "completed", "cancelled")
        people: Any = None
        if not started:
            people = await campaign_audience_query(self.session, org, project_id, campaign_id)
        if people is None and not started:
            count = 0
        elif people is None:
            count = await self.repo.member_count(org, campaign_id)
        else:
            count = await self.repo.count_ids(people)
        costs = await self.repo.settings(org, project_id)
        channels: list[ChannelReach] = []
        rules = rules_of(campaign)
        for name in campaign.channels:
            channel = SENDING_CHANNELS.get(name)
            if channel is None:
                continue
            will, already, skipped = 0, 0, Counter[str]()
            if count:
                for row in await self.repo.dry_run(org, project_id, rules, channel, people):
                    if row.already:
                        already += row.people
                    elif row.reason is None:
                        will += row.people
                    else:
                        skipped[row.reason] += row.people
            each = cost_of(costs, channel)
            channels.append(
                ChannelReach(
                    channel=channel,
                    will_reach=will,
                    already_sent=already,
                    skipped=cast(dict[SkipReason, int], dict(skipped)),
                    cost_each=each,
                    estimated_cost=each * will if each is not None else None,
                    delivery=delivery_for(self.settings, channel),
                )
            )
        known = [c.estimated_cost for c in channels if c.estimated_cost is not None]
        return ReachPreview(
            people=count,
            basis="members" if started else "audience",
            channels=channels,
            estimated_cost=sum(known, Decimal(0)) if known else None,
        )

    async def messages(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        campaign_id: uuid.UUID,
        *,
        status: str | None,
        channel: str | None,
        limit: int,
        cursor: str | None,
    ) -> MessagesPage:
        org = ctx.organization.id
        await self._campaign(ctx, project_id, campaign_id)
        counts: dict[str, Counter[str]] = {}
        for row in await self.repo.summary(org, campaign_id):
            counts.setdefault(row.channel, Counter())[row.status] = row.n
        summary = [
            ChannelSummary(
                channel=c,
                queued=counts[c]["queued"],
                sent=counts[c]["sent"],
                delivered=counts[c]["delivered"],
                failed=counts[c]["failed"],
                skipped=counts[c]["skipped"],
            )
            for c in CHANNEL_ORDER
            if c in counts
        ]
        rows = await self.repo.messages(
            org,
            campaign_id,
            status=status,
            channel=channel,
            after=decode_cursor(cursor) if cursor else None,
            limit=limit + 1,
            viewer_id=ctx.user.id,
            see_all="sales:view_all" in ctx.permissions,
            see_own="sales:view" in ctx.permissions,
        )
        page = rows[:limit]
        calls = [
            CallResult(outcome=r.outcome, disposition=r.disposition, calls=int(r.n))
            for r in await self.repo.call_results(org, campaign_id)
        ]
        calls.sort(key=lambda c: (-c.calls, c.outcome or "", c.disposition or ""))
        return MessagesPage(
            summary=summary,
            sent_from_app=SentFromApp(
                sent=sum(s.sent + s.delivered for s in summary),
                delivered=sum(s.delivered for s in summary),
            ),
            calls=calls,
            clicks=[
                AssetClicks(asset_id=r.asset_id, name=r.name, people=int(r.people))
                for r in await self.repo.campaign_clicks(org, campaign_id)
            ],
            items=[
                MessageRow(
                    id=r.id,
                    lead_id=r.lead_id,
                    lead_number=lead_number(r.lead_number),
                    lead_name=(f"{r.first_name} {r.last_name}".strip() or None)
                    if r.visible
                    else None,
                    channel=r.channel,
                    status=r.status,
                    skip_reason=r.skip_reason,
                    error=r.error,
                    template_name=r.template_name,
                    attempts=r.attempts,
                    queued_at=r.queued_at,
                    sent_at=r.sent_at,
                    delivered_at=r.delivered_at,
                )
                for r in page
            ],
            next_cursor=encode_cursor(page[-1].queued_at, page[-1].id)
            if len(rows) > limit
            else None,
        )
