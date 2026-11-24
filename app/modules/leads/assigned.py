"""Telling a person that a lead is now theirs (one place, so every way of assigning says the same).

Called inside the caller's transaction; it adds the notification and never commits.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.notifications.interface import notify


async def notify_assigned(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    owner_id: uuid.UUID,
    lead_name: str,
    actor_id: uuid.UUID | None,
) -> None:
    """Every assignment is its own event (no dedupe key). Skipped when assigning to oneself."""
    await notify(
        session,
        organization_id=organization_id,
        user_id=owner_id,
        kind="lead_assigned",
        title="A lead was assigned to you",
        body=lead_name,
        link="/sales/leads",
        project_id=project_id,
        actor_id=actor_id,
    )
