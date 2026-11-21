"""Small helpers shared by the Owners services."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit

CATEGORY = "Owners"


async def audit(
    session: AsyncSession,
    ctx: AuthContext,
    client: ClientInfo,
    action: str,
    *,
    target_type: str,
    target_id: uuid.UUID | None,
    detail: str = "",
) -> None:
    """One audit entry in the caller's transaction. ``detail`` must never hold a PAN or a file."""
    await record_audit(
        session,
        ctx,
        client,
        category=CATEGORY,
        action=action,
        detail=detail,
        target_type=target_type,
        target_id=target_id,
    )
