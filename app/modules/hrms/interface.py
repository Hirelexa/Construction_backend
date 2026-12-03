"""Public helpers for other modules to connect accounts with employee records."""

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def link_invited_user(
    session: AsyncSession, organization_id: uuid.UUID, email: str, user_id: uuid.UUID
) -> None:
    """Attach ``user_id`` to the matching unlinked non-exited employee for ``email`` if any."""
    normalized = email.strip().lower()
    if not normalized:
        return
    await session.execute(
        text(
            "UPDATE employees SET user_id = :uid, updated_at = now() "
            "WHERE id = ("
            "  SELECT id FROM employees "
            "  WHERE organization_id = :org AND user_id IS NULL "
            "  AND status <> 'exited' AND lower(trim(email)) = :email "
            "  ORDER BY created_at ASC LIMIT 1"
            ") "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM employees WHERE organization_id = :org AND user_id = :uid"
            ")"
        ),
        {"uid": user_id, "org": organization_id, "email": normalized},
    )
