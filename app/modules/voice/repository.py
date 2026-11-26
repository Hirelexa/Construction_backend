"""Persistence queries for voice calls."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.voice.models import VoiceCall


class VoiceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def by_idempotency_key(self, organization_id: uuid.UUID, key: str) -> VoiceCall | None:
        return await self.session.scalar(
            select(VoiceCall).where(
                VoiceCall.organization_id == organization_id,
                VoiceCall.idempotency_key == key,
            )
        )

    async def active_for_lead(self, project_id: uuid.UUID, lead_id: uuid.UUID) -> VoiceCall | None:
        return await self.session.scalar(
            select(VoiceCall).where(
                VoiceCall.project_id == project_id,
                VoiceCall.lead_id == lead_id,
                VoiceCall.status.in_(("queued", "ringing", "unknown")),
            )
        )

    async def has_dnc(self, project_id: uuid.UUID, lead_id: uuid.UUID) -> bool:
        return (
            await self.session.scalar(
                select(VoiceCall.id)
                .where(
                    VoiceCall.project_id == project_id,
                    VoiceCall.lead_id == lead_id,
                    VoiceCall.disposition == "dnc",
                )
                .limit(1)
            )
        ) is not None

    async def by_id(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        call_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> VoiceCall | None:
        statement = select(VoiceCall).where(
            VoiceCall.id == call_id,
            VoiceCall.organization_id == organization_id,
            VoiceCall.project_id == project_id,
        )
        if lock:
            statement = statement.with_for_update()
        return await self.session.scalar(statement)

    async def by_id_for_attempt(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        call_id: uuid.UUID,
    ) -> VoiceCall | None:
        return await self.session.scalar(
            select(VoiceCall)
            .where(
                VoiceCall.id == call_id,
                VoiceCall.organization_id == organization_id,
                VoiceCall.project_id == project_id,
            )
            .with_for_update()
        )

    async def list_for_lead(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, lead_id: uuid.UUID
    ) -> list[VoiceCall]:
        rows = await self.session.scalars(
            select(VoiceCall)
            .where(
                VoiceCall.organization_id == organization_id,
                VoiceCall.project_id == project_id,
                VoiceCall.lead_id == lead_id,
            )
            .order_by(VoiceCall.created_at.desc(), VoiceCall.id.desc())
            .limit(20)
        )
        return list(rows)
