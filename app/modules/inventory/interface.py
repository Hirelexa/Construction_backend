"""The inventory module's public interface for other modules (read-only).

The project setup status asks how much of a project's structure exists. Other modules call these
functions and never reach into inventory's models or repository. Nothing here commits.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.inventory.models import ParkingArea, ParkingSlot, Tower, Unit, UnitHold


async def count_towers(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> int:
    return (
        await session.scalar(
            select(func.count())
            .select_from(Tower)
            .where(Tower.organization_id == organization_id, Tower.project_id == project_id)
        )
        or 0
    )


async def count_units(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> int:
    """The flats of the project, whatever their status."""
    return (
        await session.scalar(
            select(func.count())
            .select_from(Unit)
            .where(Unit.organization_id == organization_id, Unit.project_id == project_id)
        )
        or 0
    )


async def count_parking_slots(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> int:
    """The parking bays of the project (a bay belongs to an area, an area to the project)."""
    return (
        await session.scalar(
            select(func.count())
            .select_from(ParkingSlot)
            .join(
                ParkingArea,
                (ParkingArea.id == ParkingSlot.area_id)
                & (ParkingArea.organization_id == ParkingSlot.organization_id),
            )
            .where(
                ParkingSlot.organization_id == organization_id,
                ParkingArea.project_id == project_id,
            )
        )
        or 0
    )


__all__ = ["count_parking_slots", "count_towers", "count_units"]


@dataclass(frozen=True)
class ExpiringHold:
    organization_id: uuid.UUID
    project_id: uuid.UUID
    unit_id: uuid.UUID
    unit_number: str
    held_by: uuid.UUID
    expires_at: datetime


async def holds_expiring(
    session: AsyncSession,
    *,
    within: timedelta = timedelta(hours=2),
    limit: int = 500,
    offset: int = 0,
) -> list[ExpiringHold]:
    """Active holds with a known holder that run out within ``within``, for the reminder job. Runs
    outside any organization (the job's role sees every one). Read-only."""
    statement = (
        select(
            UnitHold.organization_id,
            Unit.project_id,
            UnitHold.unit_id,
            Unit.number,
            UnitHold.held_by,
            UnitHold.expires_at,
        )
        .join(
            Unit, (Unit.id == UnitHold.unit_id) & (Unit.organization_id == UnitHold.organization_id)
        )
        .where(
            UnitHold.released_at.is_(None),
            UnitHold.held_by.is_not(None),
            UnitHold.expires_at > func.now(),
            UnitHold.expires_at <= func.now() + within,
        )
        .order_by(UnitHold.expires_at, UnitHold.id)
        .limit(limit)
        .offset(offset)
    )
    return [
        ExpiringHold(
            organization_id=r.organization_id,
            project_id=r.project_id,
            unit_id=r.unit_id,
            unit_number=r.number,
            held_by=r.held_by,
            expires_at=r.expires_at,
        )
        for r in (await session.execute(statement)).all()
    ]
