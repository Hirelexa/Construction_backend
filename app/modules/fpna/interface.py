"""The financial planning module's public interface for other modules."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.dependencies import ModuleCaller


async def export_readable(
    session: AsyncSession,
    caller: ModuleCaller,
    project_id: uuid.UUID,
    *,
    scope: str | None,
    report: str,
    scope_recorded: bool,
    departments: list[str] | None,
) -> bool:
    """Whether the caller's current department access still covers a saved FP&A export, judged at
    download time against what the file recorded when it was prepared (legacy files fail closed)."""
    from app.modules.fpna.scope import export_covered, scope_of

    current = await scope_of(session, caller, project_id)
    return export_covered(
        current, scope=scope, report=report, scope_recorded=scope_recorded, departments=departments
    )


async def refresh_fpna_forecasts(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> int:
    """Something a forecast reads changed: queue a fresh run of each latest snapshot of the project
    whose records have moved. Returns how many jobs were queued."""
    from app.modules.fpna.svc_forecast import sweep_stale

    return await sweep_stale(
        session, organization_id=organization_id, project_id=project_id, commit=False
    )
