"""Message templates: WhatsApp, SMS and email texts with placeholders, and their preview.

A template is archived, never deleted. Placeholders are only ``{first_name}``, ``{last_name}``,
``{project_name}`` and ``{owner_name}``; anything else in braces is refused when saved, so a lead is
never sent a literal ``{price}``.
"""

import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.pagination import Page, PageParams
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.leads.interface import get_lead, lead_owner_name
from app.modules.outreach.consents import CHANNEL_LABELS
from app.modules.outreach.models import MessageTemplate
from app.modules.outreach.rendering import (
    Values,
    email_footer,
    render,
    render_subject,
    unknown_message,
    unknown_placeholders,
)
from app.modules.outreach.repository import OutreachRepository
from app.modules.outreach.schemas import (
    PreviewOut,
    PreviewRequest,
    TemplateCreate,
    TemplateOut,
    TemplateUpdate,
)

STALE = "Someone else changed this template meanwhile. Reload it and try again."
TAKEN = "A template with this name already exists."
SAMPLE = {"first_name": "Asha", "last_name": "Rao"}
LINK_SAMPLE = "(unsubscribe link)"


def check_placeholders(*texts: str | None) -> None:
    unknown = unknown_placeholders(*texts)
    if unknown:
        raise UnprocessableError(unknown_message(unknown))


class TemplateService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = OutreachRepository(session)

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
            rows[0].organization_id if rows else None, [r.created_by for r in rows]
        )
        out = []
        for row in rows:
            item = TemplateOut.model_validate(row)
            item.created_by_name = names.get(row.created_by) if row.created_by else None
            out.append(item)
        return out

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
        row = MessageTemplate(
            organization_id=ctx.organization.id,
            project_id=project_id,
            name=data.name,
            channel=data.channel,
            subject=data.subject,
            body=data.body,
            provider_template_id=data.provider_template_id,
            created_by=ctx.user.id,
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
        archiving = data.archived is not None and data.archived != row.archived
        if data.archived is not None:
            row.archived = data.archived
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

    async def preview(
        self, ctx: AuthContext, project_id: uuid.UUID, data: PreviewRequest
    ) -> PreviewOut:
        project_name = await self._project(ctx, project_id)
        if data.template_id is not None:
            template = await self._template(ctx, project_id, data.template_id)
            channel, subject, body = template.channel, template.subject, template.body
        else:
            if data.channel is None or data.body is None:  # the schema already refuses this
                raise UnprocessableError("Send a template_id, or a channel and a body.")
            channel, subject, body = data.channel, data.subject, data.body
            check_placeholders(subject, body)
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
            )
        else:
            values = Values.of(
                first_name=SAMPLE["first_name"],
                last_name=SAMPLE["last_name"],
                project_name=project_name,
                owner_name=ctx.user.name,
            )
        text = render(body, values)
        if channel == "email":  # what the lead sees: the unsubscribe footer is added to each email
            text += email_footer(project_name, LINK_SAMPLE)
        return PreviewOut(
            channel=channel,
            subject=render_subject(subject, values) if subject else None,
            body=text,
            sample=data.lead_id is None,
        )
