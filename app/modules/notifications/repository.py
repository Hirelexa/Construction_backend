"""Data access only: no business rules, no commits.

Every query takes the organization and the recipient. A person only ever reaches their own rows;
row level security is a second wall behind that, not a substitute for it.
"""

import base64
import binascii
import uuid
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import ColumnElement, and_, func, not_, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult, Result
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import UnprocessableError
from app.modules.notifications.models import Notification


def encode_cursor(created_at: datetime, row_id: uuid.UUID) -> str:
    raw = f"{created_at.isoformat()}|{row_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        stamp, ident = base64.urlsafe_b64decode(padded.encode()).decode().split("|")
        parsed = datetime.fromisoformat(stamp)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed, uuid.UUID(ident)
    except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise UnprocessableError("The cursor is not valid.") from exc


def _count(result: Result[Any]) -> int:
    return int(cast(CursorResult[Any], result).rowcount or 0)


CRM_LINK_PREFIXES = (
    "/finance",
    "/sales",
    "/leads",
    "/inventory",
    "/marketing",
    "/owners",
    "/partners",
    "/milestones",
    "/presales",
    "/postsales",
    "/commhub",
    "/reports",
    "/dashboard",
)


def _visible(
    org: uuid.UUID,
    user: uuid.UUID,
    project: uuid.UUID | None,
    *,
    include_crm: bool = True,
    include_hrms: bool = True,
) -> list[ColumnElement[bool]]:
    """The caller's own, uncleared rows scoped to the modules they hold."""
    clauses = [
        Notification.organization_id == org,
        Notification.user_id == user,
        Notification.cleared_at.is_(None),
    ]
    if project is not None:
        clauses.append(or_(Notification.project_id == project, Notification.project_id.is_(None)))
    if not include_crm:
        clauses.append(
            or_(
                Notification.link.is_(None),
                not_(or_(*(Notification.link.like(f"{p}%") for p in CRM_LINK_PREFIXES))),
            )
        )
    if not include_hrms:
        clauses.append(
            or_(
                Notification.link.is_(None),
                not_(Notification.link.like("/hrms%")),
            )
        )
    return clauses


class NotificationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, values: dict[str, Any]) -> bool:
        """Insert one row. False when the same person already has this ``dedupe_key``."""
        statement = (
            insert(Notification)
            .values(**values)
            .on_conflict_do_nothing(index_elements=["user_id", "dedupe_key"])
            .returning(Notification.id)
        )
        return await self.session.scalar(statement) is not None

    async def page(
        self,
        org: uuid.UUID,
        user: uuid.UUID,
        project: uuid.UUID | None,
        *,
        unread_only: bool,
        limit: int,
        cursor: str | None,
        include_crm: bool = True,
        include_hrms: bool = True,
    ) -> tuple[list[Notification], str | None]:
        statement = (
            select(Notification)
            .where(
                *_visible(
                    org,
                    user,
                    project,
                    include_crm=include_crm,
                    include_hrms=include_hrms,
                )
            )
            .execution_options(populate_existing=True)
        )
        if unread_only:
            statement = statement.where(Notification.read_at.is_(None))
        if cursor:
            stamp, ident = decode_cursor(cursor)
            statement = statement.where(
                tuple_(Notification.created_at, Notification.id) < tuple_(stamp, ident)
            )
        statement = statement.order_by(Notification.created_at.desc(), Notification.id.desc())
        rows = list((await self.session.scalars(statement.limit(limit + 1))).all())
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            next_cursor = encode_cursor(rows[-1].created_at, rows[-1].id)
        return rows, next_cursor

    async def unread_count(
        self,
        org: uuid.UUID,
        user: uuid.UUID,
        project: uuid.UUID | None,
        *,
        include_crm: bool = True,
        include_hrms: bool = True,
    ) -> int:
        statement = (
            select(func.count())
            .select_from(Notification)
            .where(
                *_visible(
                    org,
                    user,
                    project,
                    include_crm=include_crm,
                    include_hrms=include_hrms,
                ),
                Notification.read_at.is_(None),
            )
        )
        return await self.session.scalar(statement) or 0

    async def mark_read(
        self, org: uuid.UUID, user: uuid.UUID, notification_id: uuid.UUID
    ) -> Notification | None:
        """Keeps the first ``read_at``. None when it is not the caller's, or was cleared."""
        statement = (
            update(Notification)
            .where(
                Notification.id == notification_id,
                Notification.organization_id == org,
                Notification.user_id == user,
                Notification.cleared_at.is_(None),
            )
            .values(read_at=func.coalesce(Notification.read_at, func.now()))
            .returning(Notification)
            .execution_options(populate_existing=True)
        )
        return await self.session.scalar(statement)

    async def clear(self, org: uuid.UUID, user: uuid.UUID, notification_id: uuid.UUID) -> bool:
        """Sets ``cleared_at`` once. False when the row is not the caller's."""
        statement = (
            update(Notification)
            .where(
                Notification.id == notification_id,
                Notification.organization_id == org,
                Notification.user_id == user,
            )
            .values(cleared_at=func.coalesce(Notification.cleared_at, func.now()))
            .returning(Notification.id)
        )
        return await self.session.scalar(statement) is not None

    async def read_all(
        self,
        org: uuid.UUID,
        user: uuid.UUID,
        project: uuid.UUID | None,
        *,
        include_crm: bool = True,
        include_hrms: bool = True,
    ) -> int:
        statement = (
            update(Notification)
            .where(
                and_(
                    *_visible(
                        org,
                        user,
                        project,
                        include_crm=include_crm,
                        include_hrms=include_hrms,
                    )
                ),
                Notification.read_at.is_(None),
            )
            .values(read_at=func.now())
        )
        return _count(await self.session.execute(statement))

    async def clear_all(
        self,
        org: uuid.UUID,
        user: uuid.UUID,
        project: uuid.UUID | None,
        *,
        include_crm: bool = True,
        include_hrms: bool = True,
    ) -> int:
        statement = (
            update(Notification)
            .where(
                and_(
                    *_visible(
                        org,
                        user,
                        project,
                        include_crm=include_crm,
                        include_hrms=include_hrms,
                    )
                )
            )
            .values(cleared_at=func.now())
        )
        return _count(await self.session.execute(statement))
