"""The notifications module's public interface for other modules.

A service that wants to tell someone about an event calls ``notify`` (or
``notify_users_with_permission``) inside ITS OWN transaction: the row is added and flushed, never
committed, so the notification exists exactly when the action that caused it does. Nothing here
touches the network, and nothing here changes the caller's action: a repeat of the same
``dedupe_key`` for the same person writes nothing and returns False.

Other modules never reach into this module's models or repository.
"""

import uuid
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.interface import active_user_ids_with_permission
from app.modules.notifications.repository import NotificationRepository

TITLE_MAX = 160
BODY_MAX = 300
LINK_MAX = 200
KIND_MAX = 40
KEY_MAX = 120


def _clip(text: str, limit: int) -> str:
    """Shorten to ``limit`` characters, ending in an ellipsis when something was cut."""
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def format_rupees(amount: Decimal) -> str:
    """``Decimal('1250000.5')`` -> ``'₹12,50,000.50'`` (Indian digit grouping, two decimals)."""
    sign = "-" if amount < 0 else ""
    whole, _, fraction = f"{abs(amount):.2f}".partition(".")
    head, tail = whole[:-3], whole[-3:]
    groups: list[str] = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return f"{sign}₹{','.join([*groups, tail])}.{fraction}"


async def notify(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    kind: str,
    title: str,
    body: str | None = None,
    link: str | None = None,
    project_id: uuid.UUID | None = None,
    dedupe_key: str | None = None,
    actor_id: uuid.UUID | None = None,
) -> bool:
    """Tell ``user_id`` about an event. True when a row was written.

    Nothing is written (False) when ``actor_id`` is the recipient (nobody is told about what they
    did themselves) or when this person already has a row with the same ``dedupe_key``.
    ``link`` is an in-app path such as ``/sales/leads``. Text is clipped to the column sizes.
    """
    if actor_id is not None and actor_id == user_id:
        return False
    if link is not None and (not link.startswith("/") or link.startswith("//")):
        raise ValueError("A notification link is an in-app path that starts with a single '/'.")
    if dedupe_key is not None and len(dedupe_key) > KEY_MAX:
        raise ValueError(f"A dedupe key is at most {KEY_MAX} characters.")
    return await NotificationRepository(session).add(
        {
            "organization_id": organization_id,
            "user_id": user_id,
            "project_id": project_id,
            "kind": kind[:KIND_MAX],
            "title": _clip(title, TITLE_MAX),
            "body": _clip(body, BODY_MAX) if body else None,
            "link": link,
            "dedupe_key": dedupe_key,
        }
    )


async def notify_users_with_permission(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    permission: str,
    kind: str,
    title: str,
    body: str | None = None,
    link: str | None = None,
    project_id: uuid.UUID | None = None,
    dedupe_key: str | None = None,
    actor_id: uuid.UUID | None = None,
) -> int:
    """``notify`` every active user whose role holds ``permission``. Returns how many were told."""
    told = 0
    for user_id in await active_user_ids_with_permission(session, organization_id, permission):
        if await notify(
            session,
            organization_id=organization_id,
            user_id=user_id,
            kind=kind,
            title=title,
            body=body,
            link=link,
            project_id=project_id,
            dedupe_key=dedupe_key,
            actor_id=actor_id,
        ):
            told += 1
    return told


__all__ = ["format_rupees", "notify", "notify_users_with_permission"]
