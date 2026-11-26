"""Consent per lead and channel, and the public unsubscribe link.

A channel with no row was never asked. WhatsApp and calls need a recorded "opted in"; SMS and email
go out unless the lead opted out (``rendering.skip_reason``). Every change is written to the lead's
activity log (through the leads interface) and to the audit log, which never gets the note.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ConflictError, NotFoundError
from app.core.rate_limit import Rule, consume, rate_key
from app.db.tenancy import bind_tenant
from app.modules.auth.dependencies import (
    AuthContext,
    ClientInfo,
    record_audit,
    record_system_audit,
)
from app.modules.leads.interface import (
    LeadSummary,
    get_lead,
    list_members_query,
    log_activities,
    log_activity,
)
from app.modules.outreach.models import LeadConsent
from app.modules.outreach.rendering import UnsubscribeTarget, read_unsubscribe_token
from app.modules.outreach.repository import OutreachRepository
from app.modules.outreach.schemas import (
    CHANNEL_ORDER,
    BulkConsent,
    BulkConsentOut,
    ConsentOut,
    ConsentsOut,
    ConsentUpdate,
    LeadMessage,
    LeadMessagesOut,
    UnsubscribeOut,
)
from app.modules.projects.interface import project_exists

CHANNEL_LABELS = {"whatsapp": "WhatsApp", "sms": "SMS", "email": "Email", "call": "Calls"}
STATUS_LABELS = {"opted_in": "opted in", "opted_out": "opted out", None: "not asked"}
SOURCE_LABELS = {
    "manual": "recorded by hand",
    "form": "from a form",
    "import": "from an import",
    "reply": "from a reply",
    "unsubscribe_link": "unsubscribe link",
}
UNSUBSCRIBE_LABEL = "Unsubscribe link"
# Public endpoint: a person clicking their own link a few times is fine; a crawler is not.
UNSUBSCRIBE_RULES = [Rule(limit=20, window_seconds=60), Rule(limit=200, window_seconds=3600)]


def app_secrets(settings: Settings) -> list[str]:
    """The current app secret first, then retired ones, so old links keep working after a key
    rotation."""
    previous = [e.get_secret_value().partition(":")[2] for e in settings.jwt_previous_keys]
    return [settings.jwt_secret.get_secret_value(), *previous]


def _out(lead_id: uuid.UUID, rows: list[LeadConsent], names: dict[uuid.UUID, str]) -> ConsentsOut:
    by_channel = {r.channel: r for r in rows}
    channels: list[ConsentOut] = []
    for channel in CHANNEL_ORDER:
        row = by_channel.get(channel)
        channels.append(
            ConsentOut(
                channel=channel,
                status=row.status if row else None,
                source=row.source if row else None,
                note=row.note if row else "",
                changed_at=row.changed_at if row else None,
                changed_by_name=names.get(row.changed_by) if row and row.changed_by else None,
            )
        )
    return ConsentsOut(lead_id=lead_id, channels=channels)


class ConsentService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = OutreachRepository(session)

    async def _lead(
        self, ctx: AuthContext, project_id: uuid.UUID, lead_id: uuid.UUID
    ) -> LeadSummary:
        if not await project_exists(self.session, ctx.organization.id, project_id):
            raise NotFoundError("Project not found.")
        lead = await get_lead(
            self.session,
            ctx.organization.id,
            project_id,
            lead_id,
            viewer_id=ctx.user.id,
            see_all="sales:view_all" in ctx.permissions,
        )
        if lead is None:  # missing, or a lead this person may not open
            raise NotFoundError("Lead not found.")
        return lead

    async def _read(self, org: uuid.UUID, lead_id: uuid.UUID) -> ConsentsOut:
        rows = await self.repo.consents(org, lead_id)
        names = await self.repo.user_names(org, [r.changed_by for r in rows])
        return _out(lead_id, rows, names)

    async def messages(
        self, ctx: AuthContext, project_id: uuid.UUID, lead_id: uuid.UUID
    ) -> LeadMessagesOut:
        """What campaigns and automations sent the lead (the newest 100), with skip reasons."""
        await self._lead(ctx, project_id, lead_id)
        rows = await self.repo.lead_messages(ctx.organization.id, lead_id, LEAD_MESSAGES)
        return LeadMessagesOut(
            items=[LeadMessage.model_validate(r, from_attributes=True) for r in rows]
        )

    async def get(self, ctx: AuthContext, project_id: uuid.UUID, lead_id: uuid.UUID) -> ConsentsOut:
        await self._lead(ctx, project_id, lead_id)
        return await self._read(ctx.organization.id, lead_id)

    async def put(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        lead_id: uuid.UUID,
        data: ConsentUpdate,
    ) -> ConsentsOut:
        lead = await self._lead(ctx, project_id, lead_id)
        if not lead.usable:
            raise ConflictError(
                "This lead is archived, merged or anonymised: its consent cannot change."
            )
        org = ctx.organization.id
        current = await self.repo.consent(org, lead_id, data.channel, lock=True)
        label = CHANNEL_LABELS[data.channel]
        if data.status is None:
            if current is None:
                return await self._read(org, lead_id)
            await self.repo.clear_consent(org, lead_id, data.channel)
            detail = f"{label}: not asked (cleared)"
        else:
            if current is not None and (current.status, current.source, current.note) == (
                data.status,
                data.source,
                data.note,
            ):
                return await self._read(org, lead_id)
            await self.repo.save_consent(
                org=org,
                project=project_id,
                lead_id=lead_id,
                channel=data.channel,
                status=data.status,
                source=data.source,
                note=data.note,
                changed_by=ctx.user.id,
            )
            detail = f"{label}: {STATUS_LABELS[data.status]} ({SOURCE_LABELS[data.source]})"
        await log_activity(
            self.session,
            org=org,
            lead_id=lead_id,
            kind="note",
            detail=f"Consent: {detail}" + (f". Note: {data.note}" if data.note else ""),
            actor_id=ctx.user.id,
            actor_label=ctx.user.name,
        )
        # The audit log gets the channel and the status only: never the note.
        await record_audit(
            self.session,
            ctx,
            client,
            category="Leads",
            action="Changed consent",
            detail=detail,
            target_type="lead",
            target_id=lead_id,
        )
        await self.session.commit()
        return await self._read(org, lead_id)


LEAD_MESSAGES = 100  # the newest messages shown on a lead


class BulkConsentService:
    """One consent for many leads at once (a selection, or every member of a list): the Campaign
    page's way to record what a form, an event or an import collected. One statement writes them
    all; each changed lead gets an activity entry; the audit log gets the counts only."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = OutreachRepository(session)

    async def record(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, data: BulkConsent
    ) -> BulkConsentOut:
        org = ctx.organization.id
        if not await project_exists(self.session, org, project_id):
            raise NotFoundError("Project not found.")
        if data.list_id is not None:
            ids = await list_members_query(self.session, org, project_id, data.list_id)
            if ids is None:
                raise NotFoundError("List not found.")
            asked = await self.repo.count_ids(ids)
            target: list[uuid.UUID] | object = ids
        else:
            wanted = list(dict.fromkeys(data.lead_ids or ()))
            asked = len(wanted)
            target = wanted
        eligible = await self.repo.usable_count(org, project_id, target)  # type: ignore[arg-type]
        changed = await self.repo.save_consents(
            org=org,
            project=project_id,
            lead_ids=target,  # type: ignore[arg-type]
            channel=data.channel,
            status=data.status,
            source=data.source,
            note=data.note,
            changed_by=ctx.user.id,
            keep_opt_outs=not data.replace_opt_outs,
        )
        label = CHANNEL_LABELS[data.channel]
        detail = f"{label}: {STATUS_LABELS[data.status]} ({SOURCE_LABELS[data.source]})"
        if changed:
            note = f". Note: {data.note}" if data.note else ""
            await log_activities(
                self.session,
                org=org,
                details={lead: f"Consent: {detail}{note}" for lead in changed},
                actor_id=ctx.user.id,
                actor_label=ctx.user.name,
            )
            await record_audit(
                self.session,
                ctx,
                client,
                category="Leads",
                action="Changed consent for many leads",
                detail=f"{detail}: {len(changed)} lead(s)",
            )
        await self.session.commit()
        return BulkConsentOut(
            changed=len(changed), unchanged=eligible - len(changed), skipped=asked - eligible
        )


class UnsubscribeService:
    """The public link in every campaign email. The token carries only ids and is signed with the
    app secret; the organization it names is bound before anything is read."""

    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self.repo = OutreachRepository(session)

    async def _resolve(self, token: str, ip: str | None) -> tuple[UnsubscribeTarget, str]:
        # Counted first: consume() commits, and nothing else is written yet.
        await consume(self.session, rate_key("unsubscribe:ip", ip or "unknown"), UNSUBSCRIBE_RULES)
        target = read_unsubscribe_token(app_secrets(self.settings), token)
        invalid = NotFoundError("This unsubscribe link is not valid.")
        if target is None:
            raise invalid
        await bind_tenant(self.session, target.organization_id)
        org, project = target.organization_id, target.project_id
        name = await self.repo.project_name(org, project)
        lead = await self.repo.lead_link(org, project, target.lead_id)
        if name is None or lead is None:
            raise invalid
        if lead.merged_into_id is not None:  # the person now lives in the lead it was merged into
            kept = await self.repo.lead_link(org, project, lead.merged_into_id)
            if kept is not None:
                target = UnsubscribeTarget(org, project, kept.id)
        return target, name

    async def _opted_out(self, target: UnsubscribeTarget) -> bool:
        row = await self.repo.consent(target.organization_id, target.lead_id, "email")
        return row is not None and row.status == "opted_out"

    async def check(self, token: str, ip: str | None) -> UnsubscribeOut:
        target, name = await self._resolve(token, ip)
        return UnsubscribeOut(project_name=name, unsubscribed=await self._opted_out(target))

    async def unsubscribe(self, token: str, ip: str | None) -> UnsubscribeOut:
        target, name = await self._resolve(token, ip)
        org, lead_id = target.organization_id, target.lead_id
        current = await self.repo.consent(org, lead_id, "email", lock=True)
        if current is not None and current.status == "opted_out":
            return UnsubscribeOut(project_name=name, unsubscribed=True)  # already: nothing to do
        await self.repo.save_consent(
            org=org,
            project=target.project_id,
            lead_id=lead_id,
            channel="email",
            status="opted_out",
            source="unsubscribe_link",
            note="",
            changed_by=None,
        )
        detail = "Email: opted out (unsubscribe link)"
        await log_activity(
            self.session,
            org=org,
            lead_id=lead_id,
            kind="note",
            detail=f"Consent: {detail}",
            actor_id=None,
            actor_label=UNSUBSCRIBE_LABEL,
        )
        await record_system_audit(
            self.session,
            org,
            label=UNSUBSCRIBE_LABEL,
            category="Leads",
            action="Changed consent",
            detail=detail,
            target_type="lead",
            target_id=lead_id,
        )
        await self.session.commit()
        return UnsubscribeOut(project_name=name, unsubscribed=True)
