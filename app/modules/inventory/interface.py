"""The inventory module's public interface for other modules (read-only).

The project setup status asks how much of a project's structure exists. Other modules call these
functions and never reach into inventory's models or repository. Nothing here commits.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.inventory.models import ParkingArea, ParkingSlot, Tower, Unit, UnitHold, UnitType
from app.modules.inventory.repository import EFFECTIVE_STATUS, UnitFilters, apply_unit_filters
from app.modules.search.helpers import join_detail, prefix_rank, words
from app.modules.search.types import SearchHit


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


async def count_unit_types(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> int:
    """The flat types (2 BHK, 3 BHK ...) the project has."""
    return (
        await session.scalar(
            select(func.count())
            .select_from(UnitType)
            .where(UnitType.organization_id == organization_id, UnitType.project_id == project_id)
        )
        or 0
    )


@dataclass(frozen=True)
class UnitTypeStats:
    """The flats of one flat type, counted and measured in one query."""

    unit_type_id: uuid.UUID
    name: str
    bedrooms: int | None
    flats: int
    open_flats: int
    min_saleable: Decimal | None
    max_saleable: Decimal | None
    avg_saleable: Decimal | None
    total_saleable: Decimal
    avg_carpet: Decimal | None
    avg_balcony: Decimal | None
    avg_common: Decimal | None
    corner: int
    ready: int
    mortgaged: int
    landowner: int
    developer: int


async def unit_type_stats(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> list[UnitTypeStats]:
    """Every flat type of the project with its flats counted and measured, in one grouped query.
    A flat type with no flats yet is there with zeros."""
    flats = func.count(Unit.id)
    rows = await session.execute(
        select(
            UnitType.id,
            UnitType.name,
            UnitType.bedrooms,
            flats,
            flats.filter(EFFECTIVE_STATUS == "open"),
            func.min(Unit.saleable_area),
            func.max(Unit.saleable_area),
            func.avg(Unit.saleable_area),
            func.coalesce(func.sum(Unit.saleable_area), 0),
            func.avg(Unit.carpet_area),
            func.avg(Unit.balcony_area),
            func.avg(Unit.common_area),
            flats.filter(Unit.is_corner.is_(True)),
            flats.filter(Unit.ready_to_move_in.is_(True)),
            flats.filter(Unit.is_mortgaged.is_(True)),
            flats.filter(Unit.allocation == "landowner"),
            flats.filter(Unit.allocation == "developer"),
        )
        .select_from(UnitType)
        .outerjoin(
            Unit,
            and_(
                Unit.unit_type_id == UnitType.id,
                Unit.organization_id == UnitType.organization_id,
            ),
        )
        .where(UnitType.organization_id == organization_id, UnitType.project_id == project_id)
        .group_by(UnitType.id, UnitType.name, UnitType.bedrooms, UnitType.sort_order)
        .order_by(UnitType.sort_order, UnitType.name)
    )
    return [UnitTypeStats(*row) for row in rows.all()]


async def count_units_of_types(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    unit_type_ids: Sequence[uuid.UUID],
) -> int:
    """The flats of the project that are of one of these flat types."""
    if not unit_type_ids:
        return 0
    return (
        await session.scalar(
            select(func.count())
            .select_from(Unit)
            .where(
                Unit.organization_id == organization_id,
                Unit.project_id == project_id,
                Unit.unit_type_id.in_(unit_type_ids),
            )
        )
        or 0
    )


async def unit_type_exists(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    unit_type_id: uuid.UUID,
) -> bool:
    """Whether the flat type belongs to this project (a room or an opening can only use its own)."""
    return (
        await session.scalar(
            select(UnitType.id).where(
                UnitType.organization_id == organization_id,
                UnitType.project_id == project_id,
                UnitType.id == unit_type_id,
            )
        )
        is not None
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


@dataclass(frozen=True)
class TowerFacts:
    towers: int  # buildings of kind tower (a clubhouse has no design to approve)
    approved: int
    floors: int  # the floors of those towers, added up
    residential_floors: int  # those floors less podium, commercial, service and refuge floors


async def tower_facts(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> TowerFacts:
    """How many towers the project has, how many have an approved design, and their floors."""
    towers, approved, floors, residential = (
        await session.execute(
            select(
                func.count(),
                func.count().filter(Tower.design_status == "approved"),
                func.coalesce(func.sum(Tower.floors), 0),
                func.coalesce(
                    func.sum(
                        func.greatest(
                            Tower.floors
                            - Tower.podium_levels
                            - Tower.commercial_floors
                            - Tower.service_floors
                            - Tower.refuge_floors,
                            0,
                        )
                    ),
                    0,
                ),
            ).where(
                Tower.organization_id == organization_id,
                Tower.project_id == project_id,
                Tower.kind == "tower",
            )
        )
    ).one()
    return TowerFacts(
        towers=towers,
        approved=approved,
        floors=int(floors),
        residential_floors=int(residential),
    )


async def tower_exists(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID, tower_id: uuid.UUID
) -> bool:
    """Whether the building belongs to this project (a floor can only be set up for one of them)."""
    return (
        await session.scalar(
            select(Tower.id).where(
                Tower.organization_id == organization_id,
                Tower.project_id == project_id,
                Tower.id == tower_id,
            )
        )
        is not None
    )


@dataclass(frozen=True)
class TowerLayout:
    """What a building is made of, for setting up the record of each of its floors."""

    kind: str
    floors: int
    podium_levels: int
    commercial_floors: int
    service_floors: int
    refuge_floors: int
    floor_height_m: Decimal | None
    building_height_m: Decimal | None
    flats_by_floor: dict[int, int]  # floor number -> flats on it (empty before any are set up)


async def tower_layout(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID, tower_id: uuid.UUID
) -> TowerLayout | None:
    """The design of one building of the project and the flats on each of its floors."""
    tower = await session.scalar(
        select(Tower).where(
            Tower.organization_id == organization_id,
            Tower.project_id == project_id,
            Tower.id == tower_id,
        )
    )
    if tower is None:
        return None
    rows = await session.execute(
        select(Unit.floor, func.count())
        .where(
            Unit.organization_id == organization_id,
            Unit.project_id == project_id,
            Unit.tower_id == tower_id,
        )
        .group_by(Unit.floor)
    )
    return TowerLayout(
        kind=tower.kind,
        floors=tower.floors,
        podium_levels=tower.podium_levels,
        commercial_floors=tower.commercial_floors,
        service_floors=tower.service_floors,
        refuge_floors=tower.refuge_floors,
        floor_height_m=tower.floor_height_m,
        building_height_m=tower.building_height_m,
        flats_by_floor={int(floor): int(n) for floor, n in rows.all()},
    )


__all__ = [
    "TowerFacts",
    "TowerLayout",
    "UnitTypeStats",
    "count_parking_slots",
    "count_towers",
    "count_unit_types",
    "count_units",
    "count_units_of_types",
    "tower_exists",
    "tower_facts",
    "tower_layout",
    "unit_type_exists",
    "unit_type_stats",
]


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


async def search_units(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID | None,
    text: str,
    limit: int,
) -> list[SearchHit]:
    """The flats whose number contains ``text``, as the unit list's filter does. Numbers that start
    with the text come first, then by number. The caller checks ``inventory:view``. Read-only."""
    statement = (
        select(
            Unit.id,
            Unit.project_id,
            Unit.number,
            Tower.name.label("tower_name"),
            UnitType.name.label("unit_type_name"),
            EFFECTIVE_STATUS.label("status"),
        )
        .join(Tower, and_(Tower.id == Unit.tower_id, Tower.organization_id == Unit.organization_id))
        .join(
            UnitType,
            and_(
                UnitType.id == Unit.unit_type_id, UnitType.organization_id == Unit.organization_id
            ),
        )
        .where(Unit.organization_id == organization_id)
    )
    if project_id is not None:
        statement = statement.where(Unit.project_id == project_id)
    statement = (
        apply_unit_filters(statement, UnitFilters(q=text))
        .order_by(prefix_rank(Unit.number, text), Unit.number, Unit.id)
        .limit(limit)
    )
    rows = (await session.execute(statement)).all()
    return [
        SearchHit(
            id=row.id,
            title=row.number,
            detail=join_detail(row.tower_name, row.unit_type_name, words(row.status)),
            project_id=row.project_id,
        )
        for row in rows
    ]


__all__ = ["count_parking_slots", "count_towers", "count_units", "search_units"]
