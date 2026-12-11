"""Public automation & domain outbox interface consumed by other modules.

Nothing here commits so callers include event publication inside their own atomic transaction.
"""

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.automations.models import CRMDomainEventOutbox


async def publish_domain_event(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    project_id: uuid.UUID,
    event_type: str,
    entity_type: str,
    entity_id: uuid.UUID,
    payload: Mapping[str, Any] | None = None,
) -> uuid.UUID:
    """Enqueue a domain event inside the caller's open transaction."""
    event = CRMDomainEventOutbox(
        organization_id=org_id,
        project_id=project_id,
        event_type=event_type.strip()[:64],
        entity_type=entity_type.strip()[:40],
        entity_id=entity_id,
        payload=dict(payload or {}),
        status="pending",
    )
    session.add(event)
    await session.flush()
    return event.id
