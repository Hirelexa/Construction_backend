"""Forecast calculation versions: how each snapshot was made, kept beside it.

``stamp`` is called once when a snapshot is made (never for a reused one) and never changes
afterwards. A snapshot without a stamp is a legacy one, reported as an unknown version. The engine
version names the calculation rules in force: raise it whenever a rule that changes figures
changes, so two snapshots with the same engine version, cutoff, scenario and source fingerprint
are comparable and identical.
"""

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.forecast.models import ForecastVersion

ENGINES = {"planning": "fpna-forecast/3", "collections": "cashflow-forecast/4"}


async def stamp(
    session: AsyncSession,
    *,
    kind: str,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    forecast_id: uuid.UUID,
    as_of: date,
    calculated_at: datetime,
    pinned: bool,
    scenario_id: uuid.UUID | None,
    source_fingerprint: str,
    source_versions: dict[str, Any],
    assumptions: dict[str, Any],
    trigger: str,
    parent_id: uuid.UUID | None,
) -> None:
    have = await session.scalar(
        select(ForecastVersion.id).where(
            ForecastVersion.kind == kind, ForecastVersion.forecast_id == forecast_id
        )
    )
    if have is not None:
        return
    session.add(
        ForecastVersion(
            organization_id=organization_id,
            project_id=project_id,
            kind=kind,
            forecast_id=forecast_id,
            engine_version=ENGINES[kind],
            calculated_at=calculated_at,
            as_of=as_of,
            pinned=pinned,
            scenario_id=scenario_id,
            source_fingerprint=source_fingerprint,
            source_versions=source_versions,
            assumptions=assumptions,
            trigger=trigger,
            parent_id=parent_id,
        )
    )
    await session.flush()
