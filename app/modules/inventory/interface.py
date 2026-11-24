"""The inventory module's public interface for other modules (read-only).

The project setup status asks how much of a project's structure exists. Other modules call these
functions and never reach into inventory's models or repository. Nothing here commits.
"""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.inventory.models import ParkingArea, ParkingSlot, Tower, Unit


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
