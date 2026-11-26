"""Message templates: WhatsApp, SMS and email texts with placeholders, and their preview.

A template is archived, never deleted. Placeholders are the fixed list in
``rendering.PLACEHOLDERS``;
anything else in braces is refused when saved, so a lead is never sent a literal ``{price}``. The
visit placeholders only work in a message about one site visit (an automation on a visit trigger).

Approval (maker-checker): when the project's sending settings ask for it, a new template, or one
whose text changed, is ``pending`` until someone other than the person who last wrote it approves
it; only an approved template can be sent. Without the setting every template is approved as it
is saved.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.pagination import Page, PageParams
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.leads.interface import get_lead, lead_owner_name
from app.modules.outreach.consents import CHANNEL_LABELS
from app.modules.outreach.models import MessageTemplate, OutreachSettings
from app.modules.outreach.rendering import (
    Values,
    Visit,
    email_footer,
    render,
    render_subject,
    unknown_message,
    unknown_placeholders,
    uses_visit,
    with_links,
)
from app.modules.outreach.repository import OutreachRepository
from app.modules.outreach.schemas import (
    ApprovalIn,
    PreviewOut,
    PreviewRequest,
    SettingsIn,
    SettingsOut,
    TemplateCreate,
    TemplateOut,
    TemplateUpdate,
)

STALE = "Someone else changed this template meanwhile. Reload it and try again."
TAKEN = "A template with this name already exists."
SAMPLE = {"first_name": "Asha", "last_name": "Rao"}
SAMPLE_VISIT = Visit(date="Sat 5 Dec 2026", time="11:00 AM", host=None)
LINK_SAMPLE = "(unsubscribe link)"
TEXT_FIELDS = frozenset({"subject", "body", "provider_template_id", "asset_ids"})


def approval_problem(template: MessageTemplate) -> str | None:
    """Why this template may not be sent yet (approval), or None."""
    if template.approval == "pending":
        return "This template is waiting for approval."
    if template.approval == "rejected":
        note = f" ({template.approval_note})" if template.approval_note else ""
        return f"This template was rejected{note}. Change it and have it approved."
    return None


def check_placeholders(*texts: str | None) -> None:
    unknown = unknown_placeholders(*texts)
    if unknown:
        raise UnprocessableError(unknown_message(unknown))


class TemplateService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = OutreachRepository(session)

    async def _check_assets(
        self, org: uuid.UUID, project_id: uuid.UUID, ids: list[uuid.UUID]
    ) -> list[tuple[str, str]]:
        """The content items must be this project's and not archived. Returns (name, sample
        link) for the preview."""
        found = []
        for asset_id in dict.fromkeys(ids):
            asset = await self.repo.asset(org, project_id, asset_id)
            if asset is None:
                raise UnprocessableError("Choose content from this project's library.")
            if asset.archived:
                raise UnprocessableError(f"{asset.name} is archived. Restore it or remove it.")
            found.append((asset.name, "(tracked link)"))
        return found

    async def _project(self, ctx: AuthContext, project_id: uuid.UUID) -> str:
        name = await self.repo.project_name(ctx.organization.id, project_id)
        if name is None:
            raise NotFoundError("Project not found.")
        return name

    async def _template(
        self, ctx: AuthContext, project_id: uuid.UUID, template_id: uuid.UUID, *, lock: bool = False
    ) -> MessageTemplate:
        await self._project(ctx, project_id)
        row = await self.repo.template(ctx.organization.id, project_id, template_id, lock=lock)
        if row is None:
            raise NotFoundError("Template not found.")
        return row

    async def _out(self, rows: list[MessageTemplate]) -> list[TemplateOut]:
        names = await self.repo.user_names(
            rows[0].organization_id if rows else None,
            [u for r in rows for u in (r.created_by, r.approved_by, r.changed_by)],
        )
        out = []
        for row in rows:
            item = TemplateOut.model_validate(row)
            item.created_by_name = names.get(row.created_by) if row.created_by else None
            item.approved_by_name = names.get(row.approved_by) if row.approved_by else None
            item.changed_by_name = names.get(row.changed_by) if row.changed_by else None
            item.uses_visit = uses_visit(row.subject, row.body)
            out.append(item)
        return out

    async def _approval_required(self, org: uuid.UUID, project_id: uuid.UUID) -> bool:
        settings = await self.repo.settings(org, project_id)
        return settings is not None and settings.approval_required

    @staticmethod
    def _approve(row: MessageTemplate, user: uuid.UUID | None, required: bool) -> None:
        """A text just written: pending when approval is required, otherwise approved as is."""
        row.changed_by = user
        row.approval_note = ""
        if required:
            row.approval, row.approved_by, row.approved_at = "pending", None, None
        else:
            row.approval, row.approved_by, row.approved_at = "approved", user, datetime.now(UTC)

    async def _audit(
        self, ctx: AuthContext, client: ClientInfo, action: str, row: MessageTemplate, more: str
    ) -> None:
        # The name and the channel only: never the text.
        await record_audit(
            self.session,
            ctx,
            client,
            category="Marketing",
            action=action,
            detail=f"{row.name} ({CHANNEL_LABELS[row.channel]}){more}",
            target_type="message_template",
            target_id=row.id,
        )

    async def _save(self, new: MessageTemplate | None = None) -> None:
        try:
            async with self.session.begin_nested():
                if new is not None:
                    self.session.add(new)
                await self.session.flush()
        except IntegrityError as exc:
            if "uq_message_templates_project_id_name" in str(exc.orig):
                raise ConflictError(TAKEN) from exc
            raise

    async def find(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        *,
        channel: str | None,
        archived: bool,
        q: str | None,
        page: PageParams,
    ) -> Page[TemplateOut]:
        await self._project(ctx, project_id)
        rows, total = await self.repo.templates(
            ctx.organization.id,
            project_id,
            channel=channel,
            archived=archived,
            q=q,
            limit=page.limit,
            offset=page.offset,
        )
        return Page[TemplateOut](
            items=await self._out(rows), total=total, limit=page.limit, offset=page.offset
        )

    async def get(
        self, ctx: AuthContext, project_id: uuid.UUID, template_id: uuid.UUID
    ) -> TemplateOut:
        return (await self._out([await self._template(ctx, project_id, template_id)]))[0]

    async def create(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, data: TemplateCreate
    ) -> TemplateOut:
        await self._project(ctx, project_id)
        check_placeholders(data.subject, data.body)
        await self._check_assets(ctx.organization.id, project_id, data.asset_ids)
        row = MessageTemplate(
            organization_id=ctx.organization.id,
            project_id=project_id,
            name=data.name,
            channel=data.channel,
            subject=data.subject,
            body=data.body,
            provider_template_id=data.provider_template_id,
            asset_ids=data.asset_ids,
            created_by=ctx.user.id,
        )
        self._approve(
            row, ctx.user.id, await self._approval_required(ctx.organization.id, project_id)
        )
        await self._save(row)
        await self._audit(ctx, client, "Created message template", row, "")
        await self.session.commit()
        await self.session.refresh(row)
        return (await self._out([row]))[0]

    async def update(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        template_id: uuid.UUID,
        data: TemplateUpdate,
    ) -> TemplateOut:
        row = await self._template(ctx, project_id, template_id, lock=True)
        if row.version != data.version:
            raise ConflictError(STALE)
        sent = data.model_fields_set - {"version"}
        if "subject" in sent:
            if row.channel == "email" and data.subject is None:
                raise UnprocessableError("An email template needs a subject.")
            if row.channel != "email" and data.subject is not None:
                raise UnprocessableError("Only an email template has a subject.")
        if (
            "provider_template_id" in sent
            and row.channel != "whatsapp"
            and data.provider_template_id is not None
        ):
            raise UnprocessableError("Only a WhatsApp template has an approved template name.")
        subject = data.subject if "subject" in sent else row.subject
        body = data.body if data.body is not None else row.body
        check_placeholders(subject, body)
        if data.name is not None:
            row.name = data.name
        if "subject" in sent:
            row.subject = data.subject
        if data.body is not None:
            row.body = data.body
        if "provider_template_id" in sent:
            row.provider_template_id = data.provider_template_id
        if "asset_ids" in sent:
            wanted = list(dict.fromkeys(data.asset_ids or ()))
            if wanted != list(row.asset_ids or ()):
                await self._check_assets(ctx.organization.id, project_id, wanted)
            row.asset_ids = wanted
        archiving = data.archived is not None and data.archived != row.archived
        if data.archived is not None:
            row.archived = data.archived
        if sent & TEXT_FIELDS:  # a new text needs a new approval (when the project asks for it)
            required = await self._approval_required(ctx.organization.id, project_id)
            self._approve(row, ctx.user.id, required)
        row.version += 1
        await self._save()
        if archiving:
            action = "Archived message template" if row.archived else "Restored message template"
            await self._audit(ctx, client, action, row, "")
        if sent - {"archived"}:
            changed = ", ".join(sorted(sent - {"archived"})).replace("_", " ")
            await self._audit(ctx, client, "Changed message template", row, f": {changed}")
        await self.session.commit()
        await self.session.refresh(row)
        return (await self._out([row]))[0]

    async def decide(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        template_id: uuid.UUID,
        data: ApprovalIn,
    ) -> TemplateOut:
        """Approve or reject a template. The person who last wrote it cannot approve it."""
        row = await self._template(ctx, project_id, template_id, lock=True)
        if row.version != data.version:
            raise ConflictError(STALE)
        writer = row.changed_by or row.created_by
        if data.decision == "approve" and writer == ctx.user.id:
            raise ConflictError(
                "Someone other than the person who wrote this template has to approve it."
            )
        target = "approved" if data.decision == "approve" else "rejected"
        if row.approval == target and row.approval_note == data.note:
            return (await self._out([row]))[0]
        row.approval, row.approval_note = target, data.note
        row.approved_by, row.approved_at = ctx.user.id, datetime.now(UTC)
        row.version += 1
        await self._save()
        action = (
            "Approved message template" if target == "approved" else "Rejected message template"
        )
        await self._audit(ctx, client, action, row, "")
        await self.session.commit()
        await self.session.refresh(row)
        return (await self._out([row]))[0]

    async def preview(
        self, ctx: AuthContext, project_id: uuid.UUID, data: PreviewRequest
    ) -> PreviewOut:
        project_name = await self._project(ctx, project_id)
        facts = (await self.repo.project_facts([project_id])).get(project_id)
        place = {
            "project_city": facts.city if facts else None,
            "project_address": facts.address if facts else None,
            "visit": SAMPLE_VISIT,
        }
        if data.template_id is not None:
            template = await self._template(ctx, project_id, data.template_id)
            channel, subject, body = template.channel, template.subject, template.body
            asset_ids = list(template.asset_ids or ())
        else:
            if data.channel is None or data.body is None:  # the schema already refuses this
                raise UnprocessableError("Send a template_id, or a channel and a body.")
            channel, subject, body = data.channel, data.subject, data.body
            check_placeholders(subject, body)
            asset_ids = data.asset_ids
        if data.lead_id is not None:
            lead = await get_lead(
                self.session,
                ctx.organization.id,
                project_id,
                data.lead_id,
                viewer_id=ctx.user.id,
                see_all="sales:view_all" in ctx.permissions,
            )
            if lead is None:
                raise NotFoundError("Lead not found.")
            owner = (
                await lead_owner_name(self.session, ctx.organization.id, lead.owner_id)
                if lead.owner_id
                else None
            )
            values = Values.of(
                first_name=lead.first_name,
                last_name=lead.last_name,
                project_name=project_name,
                owner_name=owner,
                **place,  # type: ignore[arg-type]
            )
        else:
            values = Values.of(
                first_name=SAMPLE["first_name"],
                last_name=SAMPLE["last_name"],
                project_name=project_name,
                owner_name=ctx.user.name,
                **place,  # type: ignore[arg-type]
            )
        links = await self._check_assets(ctx.organization.id, project_id, asset_ids)
        text = with_links(render(body, values), links)
        if channel == "email":  # what the lead sees: the unsubscribe footer is added to each email
            text += email_footer(project_name, LINK_SAMPLE)
        return PreviewOut(
            channel=channel,
            subject=render_subject(subject, values) if subject else None,
            body=text,
            sample=data.lead_id is None,
        )


COST_FIELDS = ("cost_whatsapp", "cost_sms", "cost_email", "cost_call")


class SettingsService:
    """A project's sending settings: template approval and the cost of a message per channel."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = OutreachRepository(session)

    async def _project(self, ctx: AuthContext, project_id: uuid.UUID) -> None:
        if await self.repo.project_name(ctx.organization.id, project_id) is None:
            raise NotFoundError("Project not found.")

    async def _out(self, row: OutreachSettings | None) -> SettingsOut:
        if row is None:
            return SettingsOut(
                approval_required=False,
                cost_whatsapp=None,
                cost_sms=None,
                cost_email=None,
                cost_call=None,
                version=0,
                updated_at=None,
                updated_by_name=None,
            )
        names = await self.repo.user_names(row.organization_id, [row.updated_by])
        return SettingsOut(
            approval_required=row.approval_required,
            cost_whatsapp=row.cost_whatsapp,
            cost_sms=row.cost_sms,
            cost_email=row.cost_email,
            cost_call=row.cost_call,
            version=row.version,
            updated_at=row.updated_at,
            updated_by_name=names.get(row.updated_by) if row.updated_by else None,
        )

    async def get(self, ctx: AuthContext, project_id: uuid.UUID) -> SettingsOut:
        await self._project(ctx, project_id)
        return await self._out(await self.repo.settings(ctx.organization.id, project_id))

    async def put(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, data: SettingsIn
    ) -> SettingsOut:
        await self._project(ctx, project_id)
        org = ctx.organization.id
        row = await self.repo.settings(org, project_id, lock=True)
        if (row.version if row else 0) != data.version:
            raise ConflictError("Someone else changed these settings meanwhile. Reload them.")
        if row is None:
            row = OutreachSettings(organization_id=org, project_id=project_id, version=0)
            self.session.add(row)
        row.approval_required = data.approval_required
        for name in COST_FIELDS:
            setattr(row, name, getattr(data, name))
        row.updated_by = ctx.user.id
        row.updated_at = datetime.now(UTC)
        row.version = (row.version or 0) + 1
        await self.session.flush()
        await record_audit(
            self.session,
            ctx,
            client,
            category="Marketing",
            action="Changed sending settings",
            detail=f"Approval {'required' if data.approval_required else 'not required'}",
        )
        await self.session.commit()
        await self.session.refresh(row)
        return await self._out(row)
