"""Reading and clearing a person's own notifications. The only place that commits."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.modules.notifications.repository import NotificationRepository
from app.modules.notifications.schemas import (
    ClearAllResult,
    NotificationOut,
    NotificationPage,
    ReadAllResult,
    UnreadCount,
)

NOT_FOUND = "Notification not found."


class NotificationService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = NotificationRepository(session)

    async def list(
        self,
        org: uuid.UUID,
        user: uuid.UUID,
        *,
        project_id: uuid.UUID | None,
        unread_only: bool,
        limit: int,
        cursor: str | None,
    ) -> NotificationPage:
        rows, next_cursor = await self.repo.page(
            org, user, project_id, unread_only=unread_only, limit=limit, cursor=cursor
        )
        return NotificationPage(
            items=[NotificationOut.model_validate(r) for r in rows],
            next_cursor=next_cursor,
            unread_count=await self.repo.unread_count(org, user, project_id),
        )

    async def unread_count(
        self, org: uuid.UUID, user: uuid.UUID, project_id: uuid.UUID | None
    ) -> UnreadCount:
        return UnreadCount(unread_count=await self.repo.unread_count(org, user, project_id))

    async def mark_read(
        self, org: uuid.UUID, user: uuid.UUID, notification_id: uuid.UUID
    ) -> NotificationOut:
        row = await self.repo.mark_read(org, user, notification_id)
        if row is None:
            raise NotFoundError(NOT_FOUND)
        out = NotificationOut.model_validate(row)
        await self.session.commit()
        return out

    async def read_all(
        self, org: uuid.UUID, user: uuid.UUID, project_id: uuid.UUID | None
    ) -> ReadAllResult:
        updated = await self.repo.read_all(org, user, project_id)
        await self.session.commit()
        return ReadAllResult(updated=updated)

    async def clear(self, org: uuid.UUID, user: uuid.UUID, notification_id: uuid.UUID) -> None:
        if not await self.repo.clear(org, user, notification_id):
            raise NotFoundError(NOT_FOUND)
        await self.session.commit()

    async def clear_all(
        self, org: uuid.UUID, user: uuid.UUID, project_id: uuid.UUID | None
    ) -> ClearAllResult:
        cleared = await self.repo.clear_all(org, user, project_id)
        await self.session.commit()
        return ClearAllResult(cleared=cleared)
