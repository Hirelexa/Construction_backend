"""The financial planning module's public interface for other modules."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession


async def refresh_fpna_forecasts(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> int:
    """Something a forecast reads changed: queue a fresh run of each latest snapshot of the project
    whose records have moved. Returns how many jobs were queued."""
    from app.modules.fpna.svc_forecast import sweep_stale

    return await sweep_stale(
        session, organization_id=organization_id, project_id=project_id, commit=False
    )
