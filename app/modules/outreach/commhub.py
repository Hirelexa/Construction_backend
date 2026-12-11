"""Unified Communication Hub service (S27): Manual calling, AI calling, Email, WhatsApp,
unified timeline history, and the 18-trigger registry."""

import uuid
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Select, column, func, select, table, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError
from app.core.pagination import Page, PageParams
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.automations.outbox import CRM_TRIGGER_CATALOG
from app.modules.leads.interface import get_lead, log_activity
from app.modules.outreach.models import CallLog, LeadConsent, OutreachMessage

EntityType = Literal["lead", "customer", "partner"]
CallDirection = Literal["outbound", "inbound"]
ManualCallStatus = Literal["initiated", "connected", "no_answer", "busy", "failed", "completed"]
CommChannel = Literal["whatsapp", "sms", "email"]

AUTOMATIONS_TBL = table(
    "automations",
    column("id"),
    column("organization_id"),
    column("project_id"),
    column("active"),
    column("trigger_type"),
)
OUTBOX_TBL = table(
    "crm_domain_events_outbox",
    column("id"),
    column("organization_id"),
    column("project_id"),
    column("event_type"),
    column("status"),
)
VOICE_CALLS_TBL = table(
    "voice_calls",
    column("id"),
    column("organization_id"),
    column("project_id"),
    column("lead_id"),
    column("status"),
    column("outcome"),
    column("disposition"),
    column("duration_seconds"),
    column("summary"),
    column("created_at"),
)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CallLogCreate(Strict):
    entity_type: EntityType = "lead"
    entity_id: uuid.UUID
    direction: CallDirection = "outbound"
    phone_e164: str = Field(min_length=4, max_length=20)
    status: ManualCallStatus = "completed"
    outcome: str | None = Field(default=None, max_length=40)
    duration_seconds: int = Field(default=0, ge=0, le=86400)
    notes: str = Field(default="", max_length=1000)
    provider_ref: str | None = Field(default=None, max_length=200)
    called_at: datetime | None = None


class CallLogOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    entity_type: str
    entity_id: uuid.UUID
    lead_id: uuid.UUID | None
    direction: str
    phone_e164: str
    status: str
    outcome: str | None
    duration_seconds: int
    notes: str
    provider_ref: str | None
    logged_by: uuid.UUID | None
    called_at: datetime
    created_at: datetime


class CommHubSendRequest(Strict):
    entity_type: EntityType = "lead"
    entity_id: uuid.UUID
    channel: CommChannel
    to_address: str = Field(min_length=3, max_length=320)
    subject: str | None = Field(default=None, max_length=200)
    body: str = Field(min_length=1, max_length=5000)
    template_id: uuid.UUID | None = None


class CommHubSendOut(BaseModel):
    id: uuid.UUID
    entity_type: str
    entity_id: uuid.UUID
    channel: str
    status: str
    to_address: str | None
    sent_at: datetime | None
    queued_at: datetime


class CommHubHistoryItem(BaseModel):
    id: uuid.UUID
    kind: Literal["manual_call", "ai_call", "message"]
    channel: str
    entity_type: str
    entity_id: uuid.UUID | None
    status: str
    summary: str
    occurred_at: datetime


class TriggerCatalogOut(BaseModel):
    event_type: str
    label: str
    category: str
    channels: list[str]
    description: str
    outbox_count: int


def _call_out(row: CallLog) -> CallLogOut:
    return CallLogOut(
        id=row.id,
        project_id=row.project_id,
        entity_type=row.entity_type,
        entity_id=row.entity_id,
        lead_id=row.lead_id,
        direction=row.direction,
        phone_e164=row.phone_e164,
        status=row.status,
        outcome=row.outcome,
        duration_seconds=row.duration_seconds,
        notes=row.notes,
        provider_ref=row.provider_ref,
        logged_by=row.logged_by,
        called_at=row.called_at,
        created_at=row.created_at,
    )


class CommHubService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _assert_project(self, org_id: uuid.UUID, project_id: uuid.UUID) -> None:
        found = await self.session.scalar(
            text("SELECT 1 FROM projects WHERE id = :p AND organization_id = :o"),
            {"p": project_id, "o": org_id},
        )
        if found is None:
            raise NotFoundError("Project not found.")

    async def _assert_entity(
        self, auth: AuthContext, project_id: uuid.UUID, entity_type: str, entity_id: uuid.UUID
    ) -> None:
        org = auth.organization.id
        if entity_type == "lead":
            lead = await get_lead(
                self.session,
                org,
                project_id,
                entity_id,
                viewer_id=auth.user.id,
                see_all="sales:view_all" in auth.permissions
                or "marketing:view" in auth.permissions,
            )
            if lead is None:
                raise NotFoundError("Lead not found.")
        elif entity_type == "customer":
            ok = await self.session.scalar(
                text("SELECT 1 FROM customers WHERE id = :c AND organization_id = :o"),
                {"c": entity_id, "o": org},
            )
            if ok is None:
                raise NotFoundError("Customer not found.")
        elif entity_type == "partner":
            ok = await self.session.scalar(
                text("SELECT 1 FROM partners WHERE id = :p AND organization_id = :o"),
                {"p": entity_id, "o": org},
            )
            if ok is None:
                raise NotFoundError("Partner not found.")

    async def list_calls(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        page: PageParams,
        *,
        entity_type: str | None = None,
        entity_id: uuid.UUID | None = None,
        direction: str | None = None,
        status: str | None = None,
    ) -> Page[CallLogOut]:
        org = auth.organization.id
        await self._assert_project(org, project_id)
        stmt: Select[tuple[CallLog]] = select(CallLog).where(
            CallLog.organization_id == org,
            CallLog.project_id == project_id,
        )
        if entity_type:
            stmt = stmt.where(CallLog.entity_type == entity_type)
        if entity_id:
            stmt = stmt.where(CallLog.entity_id == entity_id)
        if direction:
            stmt = stmt.where(CallLog.direction == direction)
        if status:
            stmt = stmt.where(CallLog.status == status)
        total = (await self.session.scalar(select(func.count()).select_from(stmt.subquery()))) or 0
        rows = list(
            await self.session.scalars(
                stmt.order_by(CallLog.called_at.desc(), CallLog.id.desc())
                .offset(page.offset)
                .limit(page.limit)
            )
        )
        return Page(
            items=[_call_out(r) for r in rows], total=total, limit=page.limit, offset=page.offset
        )

    async def create_call(
        self, auth: AuthContext, client: ClientInfo, project_id: uuid.UUID, data: CallLogCreate
    ) -> CallLogOut:
        org = auth.organization.id
        await self._assert_project(org, project_id)
        await self._assert_entity(auth, project_id, data.entity_type, data.entity_id)

        now = datetime.now(UTC)
        row = CallLog(
            organization_id=org,
            project_id=project_id,
            entity_type=data.entity_type,
            entity_id=data.entity_id,
            lead_id=data.entity_id if data.entity_type == "lead" else None,
            direction=data.direction,
            phone_e164=data.phone_e164,
            status=data.status,
            outcome=data.outcome,
            duration_seconds=data.duration_seconds,
            notes=data.notes,
            provider_ref=data.provider_ref,
            logged_by=auth.user.id,
            called_at=data.called_at or now,
        )
        self.session.add(row)
        if data.entity_type == "lead":
            summary = f"{data.direction.title()} call ({data.status})"
            if data.outcome:
                summary += f" · {data.outcome}"
            if data.notes:
                summary += f" — {data.notes}"
            await log_activity(
                self.session,
                org=org,
                lead_id=data.entity_id,
                kind="call",
                detail=summary,
                actor_id=auth.user.id,
                actor_label=auth.user.name,
            )
        await record_audit(
            self.session,
            auth,
            client,
            category="Leads",
            action="Logged manual call",
            detail=f"{data.entity_type}:{data.entity_id} ({data.status})",
            target_type="call_log",
            target_id=row.id,
        )
        await self.session.commit()
        return _call_out(row)

    async def send(
        self, auth: AuthContext, client: ClientInfo, project_id: uuid.UUID, data: CommHubSendRequest
    ) -> CommHubSendOut:
        org = auth.organization.id
        await self._assert_project(org, project_id)
        await self._assert_entity(auth, project_id, data.entity_type, data.entity_id)

        if data.entity_type == "lead":
            consent_status = await self.session.scalar(
                select(LeadConsent.status).where(
                    LeadConsent.organization_id == org,
                    LeadConsent.project_id == project_id,
                    LeadConsent.lead_id == data.entity_id,
                    LeadConsent.channel == data.channel,
                )
            )
            if consent_status == "opted_out":
                raise ConflictError(f"Recipient has opted out of {data.channel}.")

        now = datetime.now(UTC)
        msg = OutreachMessage(
            organization_id=org,
            project_id=project_id,
            lead_id=data.entity_id if data.entity_type == "lead" else None,
            entity_type=data.entity_type,
            entity_id=data.entity_id,
            channel=data.channel,
            template_id=data.template_id,
            to_address=data.to_address,
            subject=data.subject,
            body=data.body,
            status="sent",
            provider="commhub",
            queued_by=auth.user.id,
            queued_at=now,
            sent_at=now,
        )
        self.session.add(msg)
        if data.entity_type == "lead":
            await log_activity(
                self.session,
                org=org,
                lead_id=data.entity_id,
                kind="note",
                detail=f"Sent {data.channel}: {(data.subject or data.body)[:180]}",
                actor_id=auth.user.id,
                actor_label=auth.user.name,
            )
        await record_audit(
            self.session,
            auth,
            client,
            category="Marketing",
            action=f"Dispatched {data.channel}",
            detail=f"{data.entity_type}:{data.entity_id}",
            target_type="outreach_message",
            target_id=msg.id,
        )
        await self.session.commit()
        return CommHubSendOut(
            id=msg.id,
            entity_type=msg.entity_type,
            entity_id=msg.entity_id or data.entity_id,
            channel=msg.channel,
            status=msg.status,
            to_address=msg.to_address,
            sent_at=msg.sent_at,
            queued_at=msg.queued_at,
        )

    async def history(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        page: PageParams,
        *,
        entity_type: str | None = None,
        entity_id: uuid.UUID | None = None,
        channel: str | None = None,
    ) -> Page[CommHubHistoryItem]:
        org = auth.organization.id
        await self._assert_project(org, project_id)
        items: list[CommHubHistoryItem] = []

        if channel in (None, "manual_call", "call"):
            call_stmt = select(CallLog).where(
                CallLog.organization_id == org,
                CallLog.project_id == project_id,
            )
            if entity_type:
                call_stmt = call_stmt.where(CallLog.entity_type == entity_type)
            if entity_id:
                call_stmt = call_stmt.where(CallLog.entity_id == entity_id)
            for c in await self.session.scalars(
                call_stmt.order_by(CallLog.called_at.desc()).limit(200)
            ):
                items.append(
                    CommHubHistoryItem(
                        id=c.id,
                        kind="manual_call",
                        channel="manual_call",
                        entity_type=c.entity_type,
                        entity_id=c.entity_id,
                        status=c.status,
                        summary=f"{c.direction.title()} to {c.phone_e164}"
                        + (f" · {c.outcome}" if c.outcome else "")
                        + (f" — {c.notes}" if c.notes else ""),
                        occurred_at=c.called_at,
                    )
                )

        if channel in (None, "ai_call", "call") and entity_type in (None, "lead"):
            vc_stmt = select(
                VOICE_CALLS_TBL.c.id,
                VOICE_CALLS_TBL.c.lead_id,
                VOICE_CALLS_TBL.c.status,
                VOICE_CALLS_TBL.c.outcome,
                VOICE_CALLS_TBL.c.disposition,
                VOICE_CALLS_TBL.c.summary,
                VOICE_CALLS_TBL.c.created_at,
            ).where(
                VOICE_CALLS_TBL.c.organization_id == org,
                VOICE_CALLS_TBL.c.project_id == project_id,
            )
            if entity_id:
                vc_stmt = vc_stmt.where(VOICE_CALLS_TBL.c.lead_id == entity_id)
            for row in (
                await self.session.execute(
                    vc_stmt.order_by(VOICE_CALLS_TBL.c.created_at.desc()).limit(200)
                )
            ).all():
                parts = [p for p in (row.outcome, row.disposition, row.summary) if p]
                items.append(
                    CommHubHistoryItem(
                        id=row.id,
                        kind="ai_call",
                        channel="ai_call",
                        entity_type="lead",
                        entity_id=row.lead_id,
                        status=row.status,
                        summary=" · ".join(parts) if parts else "AI voice call",
                        occurred_at=row.created_at,
                    )
                )

        if channel not in ("manual_call", "ai_call"):
            msg_stmt = select(OutreachMessage).where(
                OutreachMessage.organization_id == org,
                OutreachMessage.project_id == project_id,
            )
            if channel:
                msg_stmt = msg_stmt.where(OutreachMessage.channel == channel)
            if entity_type:
                msg_stmt = msg_stmt.where(OutreachMessage.entity_type == entity_type)
            if entity_id:
                msg_stmt = msg_stmt.where(
                    (OutreachMessage.entity_id == entity_id)
                    | (OutreachMessage.lead_id == entity_id)
                )
            for m in await self.session.scalars(
                msg_stmt.order_by(OutreachMessage.queued_at.desc()).limit(200)
            ):
                items.append(
                    CommHubHistoryItem(
                        id=m.id,
                        kind="message",
                        channel=m.channel,
                        entity_type=m.entity_type,
                        entity_id=m.entity_id or m.lead_id,
                        status=m.status,
                        summary=(m.subject or m.body or f"{m.channel} message")[:240],
                        occurred_at=m.sent_at or m.queued_at,
                    )
                )

        items.sort(key=lambda item: item.occurred_at, reverse=True)
        total = len(items)
        window = items[page.offset : page.offset + page.limit]
        return Page(items=window, total=total, limit=page.limit, offset=page.offset)

    async def triggers(self, auth: AuthContext, project_id: uuid.UUID) -> list[TriggerCatalogOut]:
        org = auth.organization.id
        await self._assert_project(org, project_id)
        counts_rows = (
            await self.session.execute(
                select(OUTBOX_TBL.c.event_type, func.count().label("cnt"))
                .where(OUTBOX_TBL.c.organization_id == org, OUTBOX_TBL.c.project_id == project_id)
                .group_by(OUTBOX_TBL.c.event_type)
            )
        ).all()
        counts = {r.event_type: int(r.cnt) for r in counts_rows}
        return [
            TriggerCatalogOut(
                event_type=t.event_type,
                label=t.label,
                category=t.category,
                channels=list(t.channels),
                description=t.description,
                outbox_count=counts.get(t.event_type, 0),
            )
            for t in CRM_TRIGGER_CATALOG
        ]
