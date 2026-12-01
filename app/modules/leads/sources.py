"""Lead sources, sub-sources, round robin rules and intake keys.

Sources and sub-sources belong to the organization, so "Instagram" means the same thing in every
project and can be compared across them. Round robin rules and intake keys belong to one project.
A source with leads is never deleted, only deactivated.
"""

import hashlib
import secrets
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.leads.models import IntakeKey, LeadCaptureForm, LeadSource, LeadSubSource
from app.modules.leads.repository import LeadRepository
from app.modules.leads.schemas import (
    CaptureFormCreate,
    CaptureFormOut,
    CaptureFormUpdate,
    IntakeKeyCreate,
    IntakeKeyCreated,
    IntakeKeyStatus,
    RuleOut,
    RulePut,
    RulesOut,
    SourceCreate,
    SourceList,
    SourceOut,
    SourceUpdate,
    SubSourceCreate,
    SubSourceOut,
    SubSourceUpdate,
)

KEY_PREFIX = "mlk_"
BUILT_IN = "built_in"


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _conflict(exc: IntegrityError, message: str) -> Exception:
    text = str(exc.orig)
    if "uq_lead_sources" in text or "uq_lead_sub_sources" in text:
        return ConflictError(message)
    raise exc


class SourceService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = LeadRepository(session)

    async def _audit(
        self, ctx: AuthContext, client: ClientInfo, action: str, detail: str = ""
    ) -> None:
        await record_audit(
            self.session, ctx, client, category="Leads", action=action, detail=detail
        )

    # --- sources and sub-sources ---------------------------------------------------------------

    async def list_sources(self, ctx: AuthContext) -> SourceList:
        sources, subs = await self.repo.sources(ctx.organization.id)
        by_source: dict[uuid.UUID, list[SubSourceOut]] = {s.id: [] for s in sources}
        for sub in subs:
            by_source[sub.source_id].append(SubSourceOut.model_validate(sub))
        return SourceList(
            items=[
                SourceOut(
                    id=s.id,
                    name=s.name,
                    kind=s.kind,
                    is_active=s.is_active,
                    sort_order=s.sort_order,
                    sub_sources=by_source[s.id],
                )
                for s in sources
            ]
        )

    async def create_source(
        self, ctx: AuthContext, client: ClientInfo, data: SourceCreate
    ) -> SourceOut:
        if data.kind == BUILT_IN:
            raise UnprocessableError(
                "Built-in sources are part of the product and cannot be added."
            )
        source = LeadSource(
            organization_id=ctx.organization.id,
            name=data.name,
            kind=data.kind,
            sort_order=data.sort_order,
        )
        try:
            async with self.session.begin_nested():
                self.session.add(source)
                await self.session.flush()
        except IntegrityError as exc:
            raise _conflict(exc, "A source with this name already exists.") from exc
        await self._audit(ctx, client, "Created lead source", data.name)
        await self.session.commit()
        return SourceOut(
            id=source.id,
            name=source.name,
            kind=source.kind,
            is_active=source.is_active,
            sort_order=source.sort_order,
        )

    async def update_source(
        self, ctx: AuthContext, client: ClientInfo, source_id: uuid.UUID, data: SourceUpdate
    ) -> SourceOut:
        source = await self.repo.source(ctx.organization.id, source_id)
        if source is None:
            raise NotFoundError("Source not found.")
        if data.kind == BUILT_IN:
            raise UnprocessableError("A source cannot be made a built-in one.")
        if source.kind == BUILT_IN and {"name", "kind"} & data.model_fields_set:
            # WhatsApp, AI calling and the website chatbot are wired to product features by name.
            raise ConflictError(
                "A built-in source cannot be renamed or given another type. You can switch it off."
            )
        for name in data.model_fields_set:
            value = getattr(data, name)
            if value is None:
                raise UnprocessableError(f"{name} cannot be empty.")
            setattr(source, name, value)
        try:
            async with self.session.begin_nested():
                await self.session.flush()
        except IntegrityError as exc:
            raise _conflict(exc, "A source with this name already exists.") from exc
        await self._audit(
            ctx,
            client,
            "Changed lead source",
            f"{source.name}: {', '.join(sorted(data.model_fields_set))}",
        )
        await self.session.commit()
        listed = await self.list_sources(ctx)
        return next(s for s in listed.items if s.id == source_id)

    async def create_sub_source(
        self, ctx: AuthContext, client: ClientInfo, source_id: uuid.UUID, data: SubSourceCreate
    ) -> SubSourceOut:
        source = await self.repo.source(ctx.organization.id, source_id)
        if source is None:
            raise NotFoundError("Source not found.")
        sub = LeadSubSource(
            organization_id=ctx.organization.id, source_id=source_id, name=data.name
        )
        try:
            async with self.session.begin_nested():
                self.session.add(sub)
                await self.session.flush()
        except IntegrityError as exc:
            raise _conflict(exc, "This source already has a sub-source with this name.") from exc
        await self._audit(ctx, client, "Created lead sub-source", f"{source.name} / {data.name}")
        await self.session.commit()
        return SubSourceOut.model_validate(sub)

    async def update_sub_source(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        source_id: uuid.UUID,
        sub_id: uuid.UUID,
        data: SubSourceUpdate,
    ) -> SubSourceOut:
        sub = await self.repo.sub_source(ctx.organization.id, sub_id)
        if sub is None or sub.source_id != source_id:
            raise NotFoundError("Sub-source not found.")
        for name in data.model_fields_set:
            value = getattr(data, name)
            if value is None:
                raise UnprocessableError(f"{name} cannot be empty.")
            setattr(sub, name, value)
        try:
            async with self.session.begin_nested():
                await self.session.flush()
        except IntegrityError as exc:
            raise _conflict(exc, "This source already has a sub-source with this name.") from exc
        await self._audit(ctx, client, "Changed lead sub-source", sub.name)
        await self.session.commit()
        return SubSourceOut.model_validate(sub)

    # --- round robin rules and intake keys (per project) ---------------------------------------

    async def _project(self, ctx: AuthContext, project_id: uuid.UUID) -> uuid.UUID:
        if not await self.repo.project_exists(ctx.organization.id, project_id):
            raise NotFoundError("Project not found.")
        return ctx.organization.id

    async def rules(self, ctx: AuthContext, project_id: uuid.UUID) -> RulesOut:
        org = await self._project(ctx, project_id)
        rejected = await self.repo.rejected_counts(org, project_id)
        return RulesOut(
            rules=[
                RuleOut(source_id=r.source_id, auto_assign=r.auto_assign, user_ids=members)
                for r, members in await self.repo.rules(org, project_id)
            ],
            intake_keys=[
                IntakeKeyStatus(
                    id=k.id,
                    source_id=k.source_id,
                    name=k.name,
                    key_prefix=k.key_prefix,
                    last_used_at=k.last_used_at,
                    revoked_at=k.revoked_at,
                    created_at=k.created_at,
                    rejected_last_7_days=rejected.get(k.id, 0),
                )
                for k in await self.repo.keys(org, project_id)
            ],
        )

    async def put_rule(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        source_id: uuid.UUID,
        data: RulePut,
    ) -> RuleOut:
        org = await self._project(ctx, project_id)
        source = await self.repo.source(org, source_id)
        if source is None:
            raise NotFoundError("Source not found.")
        active = await self.repo.active_user_ids(org, data.user_ids)
        if active != set(data.user_ids):
            raise UnprocessableError("Every member must be an active user of this organization.")
        rule_id = await self.repo.upsert_rule(org, project_id, source_id, data.auto_assign)
        await self.repo.set_members(org, rule_id, list(data.user_ids))
        await self._audit(
            ctx,
            client,
            "Changed round robin rule",
            f"{source.name}: {len(data.user_ids)} member(s)",
        )
        await self.session.commit()
        return RuleOut(
            source_id=source_id, auto_assign=data.auto_assign, user_ids=list(data.user_ids)
        )

    async def create_key(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        source_id: uuid.UUID,
        data: IntakeKeyCreate,
    ) -> IntakeKeyCreated:
        """The key is 32 random bytes, returned once; only its SHA-256 hash is stored."""
        org = await self._project(ctx, project_id)
        source = await self.repo.source(org, source_id)
        if source is None:
            raise NotFoundError("Source not found.")
        key = KEY_PREFIX + secrets.token_urlsafe(32)
        record = IntakeKey(
            organization_id=org,
            project_id=project_id,
            source_id=source_id,
            name=data.name,
            key_prefix=key[:12],
            key_hash=hash_key(key),
            created_by=ctx.user.id,
        )
        self.session.add(record)
        await self.session.flush()
        await self._audit(ctx, client, "Created intake key", f"{source.name}: {data.name}")
        await self.session.commit()
        return IntakeKeyCreated(
            id=record.id, name=record.name, key_prefix=record.key_prefix, key=key
        )

    async def revoke_key(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        source_id: uuid.UUID,
        key_id: uuid.UUID,
    ) -> None:
        org = await self._project(ctx, project_id)
        key = next(
            (
                k
                for k in await self.repo.keys(org, project_id)
                if k.id == key_id and k.source_id == source_id
            ),
            None,
        )
        if key is None:
            raise NotFoundError("Intake key not found.")
        if key.revoked_at is None:
            key.revoked_at = datetime.now(UTC)
            await self._audit(ctx, client, "Revoked intake key", key.name)
        await self.session.commit()

    # --- capture forms (QR & web links, per project) -------------------------------------------

    @staticmethod
    def _form_out(form: LeadCaptureForm, source_name: str) -> CaptureFormOut:
        return CaptureFormOut(
            id=form.id,
            project_id=form.project_id,
            source_id=form.source_id,
            source_name=source_name,
            name=form.name,
            token=form.token,
            campaign=form.campaign,
            headline=form.headline,
            subtitle=form.subtitle,
            is_active=form.is_active,
            submissions_count=form.submissions_count,
            last_submitted_at=form.last_submitted_at,
            created_at=form.created_at,
        )

    async def list_forms(
        self, ctx: AuthContext, project_id: uuid.UUID, *, source_id: uuid.UUID | None = None
    ) -> list[CaptureFormOut]:
        org = await self._project(ctx, project_id)
        rows = await self.repo.forms(org, project_id, source_id=source_id)
        return [self._form_out(form, source_name) for form, source_name in rows]

    async def create_form(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        source_id: uuid.UUID,
        data: CaptureFormCreate,
    ) -> CaptureFormOut:
        org = await self._project(ctx, project_id)
        source = await self.repo.source(org, source_id)
        if source is None:
            raise NotFoundError("Source not found.")
        if not source.is_active:
            raise UnprocessableError("This source is switched off.")
        token = f"frm_{secrets.token_urlsafe(16)}"
        form = LeadCaptureForm(
            organization_id=org,
            project_id=project_id,
            source_id=source_id,
            name=data.name,
            token=token,
            campaign=data.campaign,
            headline=data.headline or f"Enquire via {source.name}",
            subtitle=data.subtitle,
            created_by=ctx.user.id,
        )
        self.session.add(form)
        await self.session.flush()
        await self._audit(ctx, client, "Created lead capture form", f"{source.name}: {data.name}")
        await self.session.commit()
        return self._form_out(form, str(source.name))

    async def update_form(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        form_id: uuid.UUID,
        data: CaptureFormUpdate,
    ) -> CaptureFormOut:
        org = await self._project(ctx, project_id)
        found = await self.repo.get_form(org, project_id, form_id)
        if found is None:
            raise NotFoundError("Lead capture form not found.")
        form, source_name = found
        for field in data.model_fields_set:
            value = getattr(data, field)
            if field in ("name", "headline", "subtitle", "is_active") and value is None:
                raise UnprocessableError(f"{field} cannot be empty.")
            setattr(form, field, value)
        await self.session.flush()
        await self._audit(ctx, client, "Updated lead capture form", form.name)
        await self.session.commit()
        return self._form_out(form, source_name)

    async def delete_form(
        self, ctx: AuthContext, client: ClientInfo, project_id: uuid.UUID, form_id: uuid.UUID
    ) -> None:
        org = await self._project(ctx, project_id)
        found = await self.repo.get_form(org, project_id, form_id)
        if found is None:
            raise NotFoundError("Lead capture form not found.")
        form, _ = found
        await self.repo.delete_form(org, project_id, form_id)
        await self._audit(ctx, client, "Deleted lead capture form", form.name)
        await self.session.commit()


def etag_of(payload: Any) -> str:
    return f'"{hashlib.sha256(payload.model_dump_json().encode()).hexdigest()[:32]}"'
