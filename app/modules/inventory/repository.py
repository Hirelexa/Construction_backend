"""Data access only: no business rules, no commits.

Every method takes the organization and filters on it. Row level security is a second wall behind
this one, not a substitute for it. The read paths select columns (projections), not entities, so a
list of 1,000 units is one query and a small amount of memory.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import (
    Select,
    Uuid,
    and_,
    bindparam,
    case,
    delete,
    func,
    insert,
    literal,
    literal_column,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.inventory.milestone_models import UnitMilestone
from app.modules.inventory.models import (
    BuildingFloor,
    ParkingArea,
    ParkingPriceOption,
    ParkingSlot,
    SiteRoad,
    SiteShape,
    Tower,
    Unit,
    UnitHold,
    UnitStatusHistory,
    UnitType,
)
from app.modules.inventory.planning_models import InventoryBatch, Mortgage, MortgageUnit
from app.modules.planning.models import OwnershipAllocation

# price = saleable area x base rate + floor rise + view charge. One definition, used everywhere.
PRICE = func.round(
    Unit.saleable_area * Unit.base_rate
    + Unit.floor_rise_amount
    + Unit.view_charge_amount
    + Unit.additional_price_amount,
    2,
)

# A hold counts as expired once expires_at has passed, even before the sweep writes the release.
_expired_hold = (
    select(literal(1))
    .where(
        UnitHold.unit_id == Unit.id,
        UnitHold.released_at.is_(None),
        UnitHold.expires_at <= func.clock_timestamp(),
    )
    .correlate(Unit)
    .exists()
)
EFFECTIVE_STATUS = case((and_(Unit.status == "hold", _expired_hold), "open"), else_=Unit.status)


@dataclass(frozen=True)
class UnitFilters:
    """The one filter object. The list, the grid, the stats and the bulk transition all use it."""

    tower_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    unit_type_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    facing: Sequence[str] = field(default_factory=tuple)
    status: Sequence[str] = field(default_factory=tuple)
    floor_min: int | None = None
    floor_max: int | None = None
    price_min: Decimal | None = None
    price_max: Decimal | None = None
    q: str | None = None
    floor: Sequence[int] = field(default_factory=tuple)
    area_min: Decimal | None = None
    area_max: Decimal | None = None
    label: Sequence[str] = field(default_factory=tuple)
    mortgaged: bool | None = None
    allocation: Sequence[str] = field(default_factory=tuple)
    mortgage_state: Sequence[str] = field(default_factory=tuple)
    construction_status: Sequence[str] = field(default_factory=tuple)
    sales_state: Sequence[str] = field(default_factory=tuple)


def _mortgage_state() -> Any:
    active_status = (
        select(Mortgage.status)
        .join(
            MortgageUnit,
            and_(
                MortgageUnit.mortgage_id == Mortgage.id,
                MortgageUnit.organization_id == Mortgage.organization_id,
            ),
        )
        .where(
            MortgageUnit.unit_id == Unit.id,
            MortgageUnit.organization_id == Unit.organization_id,
            MortgageUnit.project_id == Unit.project_id,
            MortgageUnit.released_at.is_(None),
            Mortgage.status.in_(("active", "release_pending")),
        )
        .limit(1)
        .correlate(Unit)
        .scalar_subquery()
    )
    return case(
        (active_status == "release_pending", "release_pending"),
        (active_status == "active", "mortgaged"),
        (Unit.is_mortgaged.is_(True), "mortgaged"),
        else_="clear",
    )


def _construction_status() -> Any:
    total = (
        select(func.count(UnitMilestone.id))
        .where(
            UnitMilestone.unit_id == Unit.id,
            UnitMilestone.organization_id == Unit.organization_id,
            UnitMilestone.project_id == Unit.project_id,
        )
        .correlate(Unit)
        .scalar_subquery()
    )
    approved = (
        select(func.count(UnitMilestone.id))
        .where(
            UnitMilestone.unit_id == Unit.id,
            UnitMilestone.organization_id == Unit.organization_id,
            UnitMilestone.project_id == Unit.project_id,
            UnitMilestone.status == "approved",
        )
        .correlate(Unit)
        .scalar_subquery()
    )
    progress = (
        select(func.count(UnitMilestone.id))
        .where(
            UnitMilestone.unit_id == Unit.id,
            UnitMilestone.organization_id == Unit.organization_id,
            UnitMilestone.project_id == Unit.project_id,
            UnitMilestone.status.in_(("in_progress", "submitted")),
        )
        .correlate(Unit)
        .scalar_subquery()
    )
    return case(
        (total == 0, "not_started"),
        (approved == total, "complete"),
        (progress > 0, "in_progress"),
        else_="not_started",
    )


def _sales_state() -> Any:
    mortgage_state = _mortgage_state()
    eligible = (
        select(OwnershipAllocation.eligible_for_developer_sales)
        .where(
            OwnershipAllocation.id == Unit.ownership_allocation_id,
            OwnershipAllocation.organization_id == Unit.organization_id,
            OwnershipAllocation.project_id == Unit.project_id,
        )
        .correlate(Unit)
        .scalar_subquery()
    )
    return case(
        (Unit.status.in_(("booked", "registered")), "booked"),
        (mortgage_state != "clear", "blocked"),
        (EFFECTIVE_STATUS == "hold", "reserved"),
        (
            EFFECTIVE_STATUS == "open",
            case(
                (and_(Unit.allocation == "landowner", eligible.is_(False)), "blocked"),
                else_="available",
            ),
        ),
        else_="blocked",
    )


def apply_unit_filters(statement: Select[Any], f: UnitFilters) -> Select[Any]:
    if f.tower_id:
        statement = statement.where(Unit.tower_id.in_(f.tower_id))
    if f.unit_type_id:
        statement = statement.where(Unit.unit_type_id.in_(f.unit_type_id))
    if f.facing:
        statement = statement.where(Unit.facing.in_(f.facing))
    if f.status:
        statement = statement.where(EFFECTIVE_STATUS.in_(f.status))
    if f.floor_min is not None:
        statement = statement.where(Unit.floor >= f.floor_min)
    if f.floor_max is not None:
        statement = statement.where(Unit.floor <= f.floor_max)
    if f.price_min is not None:
        statement = statement.where(f.price_min <= PRICE)
    if f.price_max is not None:
        statement = statement.where(f.price_max >= PRICE)
    if f.floor:
        statement = statement.where(Unit.floor.in_(f.floor))
    if f.area_min is not None:
        statement = statement.where(Unit.saleable_area >= f.area_min)
    if f.area_max is not None:
        statement = statement.where(Unit.saleable_area <= f.area_max)
    if f.label:
        statement = statement.where(Unit.labels.overlap(list(f.label)))
    if f.mortgaged is not None:
        statement = statement.where(Unit.is_mortgaged.is_(f.mortgaged))
    if f.allocation:
        statement = statement.where(Unit.allocation.in_(f.allocation))
    if f.mortgage_state:
        statement = statement.where(_mortgage_state().in_(f.mortgage_state))
    if f.construction_status:
        statement = statement.where(_construction_status().in_(f.construction_status))
    if f.sales_state:
        statement = statement.where(_sales_state().in_(f.sales_state))
    if f.q:
        escaped = f.q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        statement = statement.where(Unit.number.ilike(f"%{escaped}%", escape="\\"))
    return statement


def _mine(org: uuid.UUID, project: uuid.UUID) -> Any:
    return and_(Unit.organization_id == org, Unit.project_id == project)


_GRID = (
    Unit.id,
    Unit.number,
    Unit.tower_id,
    Unit.unit_type_id,
    Unit.floor,
    Unit.position,
    Unit.facing,
    EFFECTIVE_STATUS.label("status"),
    Unit.saleable_area,
    PRICE.label("price"),
    Unit.allocation,
    Unit.is_mortgaged,
    Unit.inventory_number,
)
_FULL: tuple[Any, ...] = (
    *_GRID,
    Tower.name.label("tower_name"),
    UnitType.name.label("unit_type_name"),
    UnitType.bedrooms.label("bedrooms"),
    Unit.view_label,
    Unit.carpet_area,
    Unit.base_rate,
    Unit.floor_rise_amount,
    Unit.view_charge_amount,
    Unit.additional_price_amount,
    Unit.additional_price_reason,
    Unit.version,
    Unit.labels,
    Unit.is_corner,
    Unit.ready_to_move_in,
    Unit.corpus_fund,
    Unit.maintenance_deposit,
    Unit.balcony_area,
    Unit.walls_area,
    Unit.common_area,
    Unit.land_share,
    Unit.north,
    Unit.south,
    Unit.east,
    Unit.west,
    Unit.associate_id,
    Unit.plan_reference,
    Unit.ownership_allocation_id,
    select(InventoryBatch.baseline_version)
    .where(
        InventoryBatch.id == Unit.generation_batch_id,
        InventoryBatch.organization_id == Unit.organization_id,
        InventoryBatch.project_id == Unit.project_id,
    )
    .correlate(Unit)
    .scalar_subquery()
    .label("baseline_version"),
    select(func.concat(ParkingArea.name, "-", ParkingSlot.bay_number))
    .select_from(ParkingSlot)
    .join(
        ParkingArea,
        and_(
            ParkingArea.id == ParkingSlot.area_id,
            ParkingArea.organization_id == Unit.organization_id,
            ParkingArea.project_id == Unit.project_id,
        ),
    )
    .where(
        ParkingSlot.unit_id == Unit.id,
        ParkingSlot.organization_id == Unit.organization_id,
        ParkingSlot.status == "allotted",
    )
    .order_by(ParkingSlot.bay_number)
    .limit(1)
    .correlate(Unit)
    .scalar_subquery()
    .label("parking_label"),
    _construction_status().label("construction_status"),
    _mortgage_state().label("mortgage_state"),
    _sales_state().label("sales_state"),
    literal_column("(SELECT u.name FROM users u WHERE u.id = units.associate_id)").label(
        "associate_name"
    ),
)


class InventoryRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- the project -------------------------------------------------------------------------

    async def project_exists(self, org: uuid.UUID, project: uuid.UUID) -> bool:
        """Raw SQL on purpose: the projects module's internals are not this module's business."""
        found = await self.session.scalar(
            text("SELECT 1 FROM projects WHERE id = :p AND organization_id = :o"),
            {"p": project, "o": org},
        )
        return found is not None

    # --- structure ---------------------------------------------------------------------------

    async def towers(self, org: uuid.UUID, project: uuid.UUID) -> Sequence[Tower]:
        result = await self.session.scalars(
            select(Tower)
            .where(Tower.organization_id == org, Tower.project_id == project)
            .order_by(Tower.sort_order, Tower.name)
        )
        return result.all()

    async def site_roads(self, org: uuid.UUID, project: uuid.UUID) -> Sequence[SiteRoad]:
        result = await self.session.scalars(
            select(SiteRoad)
            .where(SiteRoad.organization_id == org, SiteRoad.project_id == project)
            .order_by(SiteRoad.created_at, SiteRoad.id)
        )
        return result.all()

    async def site_shapes(self, org: uuid.UUID, project: uuid.UUID) -> Sequence[SiteShape]:
        result = await self.session.scalars(
            select(SiteShape)
            .where(SiteShape.organization_id == org, SiteShape.project_id == project)
            .order_by(SiteShape.kind, SiteShape.created_at, SiteShape.id)
        )
        return result.all()

    async def clear_site_shapes(self, org: uuid.UUID, project: uuid.UUID) -> None:
        await self.session.execute(
            delete(SiteShape).where(
                SiteShape.organization_id == org, SiteShape.project_id == project
            )
        )

    async def clear_site_roads(self, org: uuid.UUID, project: uuid.UUID) -> None:
        await self.session.execute(
            delete(SiteRoad).where(SiteRoad.organization_id == org, SiteRoad.project_id == project)
        )

    async def building_floors(self, org: uuid.UUID, project: uuid.UUID) -> Sequence[BuildingFloor]:
        result = await self.session.scalars(
            select(BuildingFloor)
            .where(BuildingFloor.organization_id == org, BuildingFloor.project_id == project)
            .order_by(BuildingFloor.tower_id, BuildingFloor.floor)
        )
        return result.all()

    async def get_building_floor(
        self, org: uuid.UUID, project: uuid.UUID, tower_id: uuid.UUID, floor: int
    ) -> BuildingFloor | None:
        return await self.session.scalar(
            select(BuildingFloor).where(
                BuildingFloor.organization_id == org,
                BuildingFloor.project_id == project,
                BuildingFloor.tower_id == tower_id,
                BuildingFloor.floor == floor,
            )
        )

    async def delete_building_floor(self, item: BuildingFloor) -> None:
        await self.session.delete(item)
        await self.session.flush()

    async def unit_types(self, org: uuid.UUID, project: uuid.UUID) -> Sequence[UnitType]:
        result = await self.session.scalars(
            select(UnitType)
            .where(UnitType.organization_id == org, UnitType.project_id == project)
            .order_by(UnitType.sort_order, UnitType.name)
        )
        return result.all()

    async def parking_areas(self, org: uuid.UUID, project: uuid.UUID) -> Sequence[ParkingArea]:
        result = await self.session.scalars(
            select(ParkingArea)
            .where(ParkingArea.organization_id == org, ParkingArea.project_id == project)
            .order_by(ParkingArea.sort_order, ParkingArea.name)
        )
        return result.all()

    async def parking_prices(
        self, org: uuid.UUID, project: uuid.UUID
    ) -> Sequence[ParkingPriceOption]:
        result = await self.session.scalars(
            select(ParkingPriceOption)
            .where(
                ParkingPriceOption.organization_id == org,
                ParkingPriceOption.project_id == project,
            )
            .order_by(ParkingPriceOption.sort_order, ParkingPriceOption.code)
        )
        return result.all()

    async def get_parking_price(
        self, org: uuid.UUID, project: uuid.UUID, option_id: uuid.UUID
    ) -> ParkingPriceOption | None:
        return await self.session.scalar(
            select(ParkingPriceOption).where(
                ParkingPriceOption.id == option_id,
                ParkingPriceOption.organization_id == org,
                ParkingPriceOption.project_id == project,
            )
        )

    async def delete_parking_price(self, option: ParkingPriceOption) -> None:
        await self.session.delete(option)
        await self.session.flush()

    async def parking_summary(self, org: uuid.UUID, project: uuid.UUID) -> Sequence[Any]:
        """The bays of each parking area, counted by level and status."""
        count = func.count()
        result = await self.session.execute(
            select(
                ParkingArea.id.label("area_id"),
                ParkingArea.tower_id,
                ParkingSlot.level_code,
                count.label("total"),
                count.filter(ParkingSlot.status == "free").label("free"),
                count.filter(ParkingSlot.status == "allotted").label("allotted"),
                count.filter(ParkingSlot.status == "separate_sale").label("separate_sale"),
            )
            .join(
                ParkingSlot,
                (ParkingSlot.area_id == ParkingArea.id)
                & (ParkingSlot.organization_id == ParkingArea.organization_id),
            )
            .where(ParkingArea.organization_id == org, ParkingArea.project_id == project)
            .group_by(ParkingArea.id, ParkingArea.tower_id, ParkingSlot.level_code)
            .order_by(ParkingArea.id, ParkingSlot.level_code)
        )
        return result.all()

    async def tower_parking_area(
        self, org: uuid.UUID, project: uuid.UUID, tower: Tower, name: str
    ) -> ParkingArea | None:
        """The tower's parking area, or an unattached one with the name it would get."""
        area = await self.session.scalar(
            select(ParkingArea).where(
                ParkingArea.organization_id == org,
                ParkingArea.project_id == project,
                ParkingArea.tower_id == tower.id,
            )
        )
        if area is not None:
            return area
        return await self.session.scalar(
            select(ParkingArea).where(
                ParkingArea.organization_id == org,
                ParkingArea.project_id == project,
                ParkingArea.name == name,
                ParkingArea.tower_id.is_(None),
            )
        )

    async def bays_by_status(self, org: uuid.UUID, area_id: uuid.UUID) -> dict[str, int]:
        """The bays of an area counted by status."""
        rows = await self.session.execute(
            select(ParkingSlot.status, func.count())
            .where(ParkingSlot.organization_id == org, ParkingSlot.area_id == area_id)
            .group_by(ParkingSlot.status)
        )
        return {status: int(count) for status, count in rows.all()}

    async def bays_by_level(self, org: uuid.UUID, area_id: uuid.UUID) -> tuple[dict[str, int], int]:
        """The bays of an area by level, and the highest bay number in use."""
        rows = await self.session.execute(
            select(ParkingSlot.level_code, func.count(), func.max(ParkingSlot.bay_number))
            .where(ParkingSlot.organization_id == org, ParkingSlot.area_id == area_id)
            .group_by(ParkingSlot.level_code)
        )
        counts: dict[str, int] = {}
        highest = 0
        for level, count, top in rows.all():
            counts[level] = count
            highest = max(highest, top or 0)
        return counts, highest

    async def get_tower(
        self, org: uuid.UUID, project: uuid.UUID, tower_id: uuid.UUID
    ) -> Tower | None:
        return await self.session.scalar(
            select(Tower).where(
                Tower.id == tower_id, Tower.organization_id == org, Tower.project_id == project
            )
        )

    async def get_unit_type(
        self, org: uuid.UUID, project: uuid.UUID, type_id: uuid.UUID
    ) -> UnitType | None:
        return await self.session.scalar(
            select(UnitType).where(
                UnitType.id == type_id,
                UnitType.organization_id == org,
                UnitType.project_id == project,
            )
        )

    async def get_parking_area(
        self, org: uuid.UUID, project: uuid.UUID, area_id: uuid.UUID
    ) -> ParkingArea | None:
        return await self.session.scalar(
            select(ParkingArea).where(
                ParkingArea.id == area_id,
                ParkingArea.organization_id == org,
                ParkingArea.project_id == project,
            )
        )

    async def add(self, entity: Any) -> None:
        self.session.add(entity)
        await self.session.flush()

    async def add_all(self, entities: Sequence[Any]) -> None:
        self.session.add_all(entities)
        await self.session.flush()

    async def add_units(self, rows: list[dict[str, Any]]) -> None:
        """Insert many units in one statement batch (the structure generator)."""
        if rows:
            await self.session.execute(insert(Unit), rows)

    async def next_inventory_number(self, org: uuid.UUID, project: uuid.UUID) -> int:
        current = await self.session.scalar(
            select(func.max(Unit.inventory_number)).where(_mine(org, project))
        )
        return int(current or 0) + 1

    # --- units: reads ------------------------------------------------------------------------

    async def count_units(self, org: uuid.UUID, project: uuid.UUID, f: UnitFilters) -> int:
        statement = apply_unit_filters(
            select(func.count()).select_from(Unit).where(_mine(org, project)), f
        )
        return int(await self.session.scalar(statement) or 0)

    async def saleable_area(self, org: uuid.UUID, project: uuid.UUID, f: UnitFilters) -> Decimal:
        statement = apply_unit_filters(
            select(func.coalesce(func.sum(Unit.saleable_area), 0))
            .select_from(Unit)
            .where(_mine(org, project)),
            f,
        )
        return Decimal(await self.session.scalar(statement) or 0)

    async def list_units(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        f: UnitFilters,
        *,
        full: bool,
        limit: int,
        offset: int,
    ) -> Sequence[Row[Any]]:
        columns = _FULL if full else _GRID
        statement = (
            select(*columns)
            .join(
                Tower,
                and_(Tower.id == Unit.tower_id, Tower.organization_id == Unit.organization_id),
            )
            .join(
                UnitType,
                and_(
                    UnitType.id == Unit.unit_type_id,
                    UnitType.organization_id == Unit.organization_id,
                ),
            )
            .where(_mine(org, project))
        )
        statement = (
            apply_unit_filters(statement, f)
            .order_by(Tower.sort_order, Tower.name, Unit.floor, Unit.position, Unit.id)
            .limit(limit)
            .offset(offset)
        )
        return (await self.session.execute(statement)).all()

    async def unit_ids(
        self, org: uuid.UUID, project: uuid.UUID, f: UnitFilters, limit: int
    ) -> list[uuid.UUID]:
        statement = apply_unit_filters(select(Unit.id).where(_mine(org, project)), f)
        statement = statement.order_by(Unit.number, Unit.id).limit(limit)
        return list((await self.session.scalars(statement)).all())

    async def stats(
        self, org: uuid.UUID, project: uuid.UUID, f: UnitFilters, group_by: str
    ) -> list[tuple[str, str, int]]:
        """One grouped query: (key, label, count)."""
        key: Any
        if group_by == "status":
            key = EFFECTIVE_STATUS
            statement = select(key, key, func.count()).select_from(Unit)
            group: tuple[Any, ...] = (key,)
        elif group_by == "tower":
            statement = (
                select(Tower.id, Tower.name, func.count())
                .select_from(Unit)
                .join(
                    Tower,
                    and_(Tower.id == Unit.tower_id, Tower.organization_id == Unit.organization_id),
                )
            )
            group = (Tower.id, Tower.name, Tower.sort_order)
        elif group_by == "allocation":
            key = func.coalesce(Unit.allocation, "unassigned")
            statement = select(key, key, func.count()).select_from(Unit)
            group = (key,)
        else:
            statement = (
                select(UnitType.id, UnitType.name, func.count())
                .select_from(Unit)
                .join(
                    UnitType,
                    and_(
                        UnitType.id == Unit.unit_type_id,
                        UnitType.organization_id == Unit.organization_id,
                    ),
                )
            )
            group = (UnitType.id, UnitType.name, UnitType.sort_order)
        statement = apply_unit_filters(statement.where(_mine(org, project)), f).group_by(*group)
        if group_by in {"tower", "unit_type"}:
            statement = statement.order_by(group[2], group[1])
        elif group_by == "allocation":
            statement = statement.order_by(group[0])
        rows = (await self.session.execute(statement)).all()
        return [(str(r[0]), str(r[1]), int(r[2])) for r in rows]

    async def get_unit_row(
        self, org: uuid.UUID, project: uuid.UUID, unit_id: uuid.UUID
    ) -> Row[Any] | None:
        statement = (
            select(*_FULL)
            .join(
                Tower,
                and_(Tower.id == Unit.tower_id, Tower.organization_id == Unit.organization_id),
            )
            .join(
                UnitType,
                and_(
                    UnitType.id == Unit.unit_type_id,
                    UnitType.organization_id == Unit.organization_id,
                ),
            )
            .where(_mine(org, project), Unit.id == unit_id)
        )
        return (await self.session.execute(statement)).first()

    async def get_unit(self, org: uuid.UUID, project: uuid.UUID, unit_id: uuid.UUID) -> Unit | None:
        return await self.session.scalar(
            select(Unit).where(_mine(org, project), Unit.id == unit_id)
        )

    async def statuses(
        self, org: uuid.UUID, project: uuid.UUID, ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, tuple[str, str]]:
        """id -> (number, effective status) for the units that exist in this project."""
        rows = await self.session.execute(
            select(Unit.id, Unit.number, EFFECTIVE_STATUS).where(
                _mine(org, project), Unit.id.in_(ids)
            )
        )
        return {r[0]: (r[1], r[2]) for r in rows}

    async def active_hold(self, unit_id: uuid.UUID) -> UnitHold | None:
        return await self.session.scalar(
            select(UnitHold).where(
                UnitHold.unit_id == unit_id,
                UnitHold.released_at.is_(None),
                UnitHold.expires_at > func.clock_timestamp(),
            )
        )

    async def history(self, unit_id: uuid.UUID, limit: int) -> Sequence[UnitStatusHistory]:
        result = await self.session.scalars(
            select(UnitStatusHistory)
            .where(UnitStatusHistory.unit_id == unit_id)
            .order_by(UnitStatusHistory.created_at.desc(), UnitStatusHistory.id)
            .limit(limit)
        )
        return result.all()

    async def has_history(self, unit_id: uuid.UUID) -> bool:
        found = await self.session.scalar(
            select(UnitStatusHistory.id).where(UnitStatusHistory.unit_id == unit_id).limit(1)
        )
        return found is not None

    # --- units: writes -----------------------------------------------------------------------

    async def update_unit(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        unit_id: uuid.UUID,
        version: int,
        values: dict[str, Any],
    ) -> Unit | None:
        """Optimistic edit: only the version the client read, and only a unit that is not frozen."""
        result = await self.session.execute(
            update(Unit)
            .where(
                _mine(org, project),
                Unit.id == unit_id,
                Unit.version == version,
                Unit.status.notin_(("booked", "registered")),
            )
            .values(**values, version=Unit.version + 1, updated_at=func.now())
            .returning(Unit)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def update_details(
        self, org: uuid.UUID, project: uuid.UUID, unit_id: uuid.UUID, values: dict[str, Any]
    ) -> str | None:
        """The flat's number when it was updated, else None. Not versioned and not frozen: these
        facts and tags do not price the flat."""
        result = await self.session.execute(
            update(Unit)
            .where(_mine(org, project), Unit.id == unit_id)
            .values(**values, updated_at=func.now())
            .returning(Unit.number)
        )
        return result.scalar_one_or_none()

    async def active_user(self, org: uuid.UUID, user_id: uuid.UUID) -> bool:
        found = await self.session.scalar(
            text(
                "SELECT 1 FROM users WHERE id = :u AND organization_id = :o AND status = 'active'"
            ),
            {"u": user_id, "o": org},
        )
        return found is not None

    async def bulk_labels(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        ids: Sequence[uuid.UUID],
        add: Sequence[str],
        remove: Sequence[str],
    ) -> int:
        """Add and remove labels on many flats in one statement. A flat keeps at most 20 labels."""
        result = await self.session.execute(
            text(
                "UPDATE units SET updated_at = now(), labels = ARRAY(SELECT DISTINCT l FROM "
                "unnest(units.labels || CAST(:add AS text[])) AS l "
                "WHERE l <> ALL (CAST(:remove AS text[])) ORDER BY l) "
                "WHERE organization_id = :org AND project_id = :project AND id = ANY(:ids) "
                "RETURNING id"
            ),
            {
                "org": org,
                "project": project,
                "ids": list(ids),
                "add": list(add),
                "remove": list(remove),
            },
        )
        return len(result.all())

    async def delete_unit(self, unit: Unit) -> None:
        await self.session.delete(unit)
        await self.session.flush()

    async def move_units(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        ids: Sequence[uuid.UUID],
        from_status: str,
        to_status: str,
    ) -> list[tuple[uuid.UUID, str]]:
        """The conditional update: only units still in ``from_status`` move. No read-then-write."""
        result = await self.session.execute(
            update(Unit)
            .where(_mine(org, project), Unit.id.in_(ids), Unit.status == from_status)
            .values(status=to_status, status_changed_at=func.clock_timestamp())
            .returning(Unit.id, Unit.number)
        )
        return [(r[0], r[1]) for r in result]

    async def add_history(self, rows: list[dict[str, Any]]) -> None:
        if rows:
            await self.session.execute(insert(UnitStatusHistory), rows)

    async def add_holds(self, rows: list[dict[str, Any]]) -> None:
        if rows:
            await self.session.execute(insert(UnitHold), rows)

    async def count_active_holds(self, user_id: uuid.UUID) -> int:
        return int(
            await self.session.scalar(
                select(func.count())
                .select_from(UnitHold)
                .where(
                    UnitHold.held_by == user_id,
                    UnitHold.released_at.is_(None),
                    UnitHold.expires_at > func.clock_timestamp(),
                )
            )
            or 0
        )

    async def active_holds_of(self, unit_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, UnitHold]:
        result = await self.session.scalars(
            select(UnitHold).where(
                UnitHold.unit_id.in_(unit_ids),
                UnitHold.released_at.is_(None),
                UnitHold.expires_at > func.clock_timestamp(),
            )
        )
        return {h.unit_id: h for h in result}

    async def release_holds(self, unit_ids: Sequence[uuid.UUID], reason: str) -> None:
        await self.session.execute(
            update(UnitHold)
            .where(UnitHold.unit_id.in_(unit_ids), UnitHold.released_at.is_(None))
            .values(released_at=func.clock_timestamp(), release_reason=reason)
        )

    async def extend_holds(self, unit_ids: Sequence[uuid.UUID], hours: int) -> list[uuid.UUID]:
        """Once per hold: only a live, never-extended hold moves."""
        result = await self.session.execute(
            update(UnitHold)
            .where(
                UnitHold.unit_id.in_(unit_ids),
                UnitHold.released_at.is_(None),
                UnitHold.expires_at > func.clock_timestamp(),
                UnitHold.extended_at.is_(None),
            )
            .values(
                expires_at=UnitHold.expires_at + func.make_interval(0, 0, 0, 0, hours),
                extended_at=func.clock_timestamp(),
            )
            .returning(UnitHold.unit_id)
        )
        return [r[0] for r in result]

    async def release_expired(
        self,
        *,
        org: uuid.UUID | None = None,
        project: uuid.UUID | None = None,
        unit_ids: Sequence[uuid.UUID] | None = None,
        limit: int = 500,
    ) -> int:
        """Write the release that an expired hold has already earned. Returns how many were done.

        Safe to run twice at once: the rows are locked with SKIP LOCKED and the unit moves back to
        ``open`` only if it is still on ``hold``.
        """
        statement = text(
            """
            WITH expired AS (
              SELECT h.id, h.unit_id
              FROM unit_holds h
              JOIN units u ON u.id = h.unit_id AND u.organization_id = h.organization_id
              WHERE h.released_at IS NULL AND h.expires_at <= clock_timestamp()
                AND (CAST(:org AS uuid) IS NULL OR h.organization_id = :org)
                AND (CAST(:project AS uuid) IS NULL OR u.project_id = :project)
                AND (CAST(:ids AS uuid[]) IS NULL OR h.unit_id = ANY(:ids))
              ORDER BY h.expires_at
              LIMIT :limit
              FOR UPDATE OF h SKIP LOCKED
            ), released AS (
              UPDATE unit_holds h SET released_at = clock_timestamp(), release_reason = 'expired'
              FROM expired e WHERE h.id = e.id
              RETURNING h.unit_id
            ), moved AS (
              UPDATE units u SET status = 'open', status_changed_at = clock_timestamp()
              FROM released r WHERE u.id = r.unit_id AND u.status = 'hold'
              RETURNING u.id, u.organization_id
            ), logged AS (
              INSERT INTO unit_status_history
                (organization_id, unit_id, from_status, to_status, changed_by,
                 changed_by_label, reason)
              SELECT organization_id, id, 'hold', 'open', NULL, 'system', 'hold expired' FROM moved
              RETURNING 1
            )
            SELECT count(*) FROM released
            """
        ).bindparams(
            bindparam("org", type_=Uuid),
            bindparam("project", type_=Uuid),
            bindparam("ids", type_=ARRAY(Uuid)),
        )
        value = await self.session.scalar(
            statement,
            {
                "org": org,
                "project": project,
                "ids": list(unit_ids) if unit_ids is not None else None,
                "limit": limit,
            },
        )
        return int(value or 0)

    # --- parking -----------------------------------------------------------------------------

    async def list_slots(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        *,
        area_id: uuid.UUID | None,
        status: str | None,
        unit_id: uuid.UUID | None,
        limit: int,
        offset: int,
        vehicle_type: str | None = None,
        floors: Sequence[int] = (),
    ) -> tuple[Sequence[Row[Any]], int]:
        def narrow(statement: Select[Any]) -> Select[Any]:
            statement = statement.where(
                ParkingSlot.organization_id == org, ParkingArea.project_id == project
            )
            if vehicle_type:
                statement = statement.where(ParkingSlot.vehicle_type == vehicle_type)
            if floors:
                statement = statement.where(ParkingSlot.floor.in_(floors))
            if area_id:
                statement = statement.where(ParkingSlot.area_id == area_id)
            if status:
                statement = statement.where(ParkingSlot.status == status)
            if unit_id:
                statement = statement.where(ParkingSlot.unit_id == unit_id)
            return statement

        total = await self.session.scalar(
            narrow(
                select(func.count())
                .select_from(ParkingSlot)
                .join(
                    ParkingArea,
                    and_(
                        ParkingArea.id == ParkingSlot.area_id,
                        ParkingArea.organization_id == ParkingSlot.organization_id,
                    ),
                )
            )
        )
        rows = await self.session.execute(
            narrow(self._slot_select())
            .order_by(ParkingArea.sort_order, ParkingArea.name, ParkingSlot.bay_number)
            .limit(limit)
            .offset(offset)
        )
        return rows.all(), int(total or 0)

    @staticmethod
    def _slot_select() -> Select[Any]:
        return cast(
            Select[Any],
            select(
                ParkingSlot.id,
                ParkingSlot.area_id,
                ParkingArea.name.label("area_name"),
                ParkingSlot.bay_number,
                ParkingSlot.vehicle_type,
                ParkingSlot.level_code,
                ParkingSlot.size_label,
                ParkingSlot.floor,
                ParkingSlot.status,
                ParkingSlot.unit_id,
                Unit.number.label("unit_number"),
                ParkingSlot.sale_price,
                ParkingSlot.version,
            )
            .select_from(ParkingSlot)
            .join(
                ParkingArea,
                and_(
                    ParkingArea.id == ParkingSlot.area_id,
                    ParkingArea.organization_id == ParkingSlot.organization_id,
                ),
            )
            .outerjoin(
                Unit,
                and_(
                    Unit.id == ParkingSlot.unit_id,
                    Unit.organization_id == ParkingSlot.organization_id,
                ),
            ),
        )

    async def slots_for_unit(self, org: uuid.UUID, unit_id: uuid.UUID) -> Sequence[Row[Any]]:
        rows = await self.session.execute(
            self._slot_select()
            .where(ParkingSlot.organization_id == org, ParkingSlot.unit_id == unit_id)
            .order_by(ParkingArea.sort_order, ParkingArea.name, ParkingSlot.bay_number)
        )
        return cast(Sequence[Row[Any]], rows.all())

    async def slot_row(
        self, org: uuid.UUID, project: uuid.UUID, slot_id: uuid.UUID
    ) -> Row[Any] | None:
        rows = await self.session.execute(
            self._slot_select().where(
                ParkingSlot.organization_id == org,
                ParkingArea.project_id == project,
                ParkingSlot.id == slot_id,
            )
        )
        return cast(Row[Any] | None, rows.first())

    async def get_slot(
        self, org: uuid.UUID, project: uuid.UUID, slot_id: uuid.UUID
    ) -> ParkingSlot | None:
        return await self.session.scalar(
            select(ParkingSlot)
            .join(
                ParkingArea,
                and_(
                    ParkingArea.id == ParkingSlot.area_id,
                    ParkingArea.organization_id == ParkingSlot.organization_id,
                ),
            )
            .where(
                ParkingSlot.organization_id == org,
                ParkingArea.project_id == project,
                ParkingSlot.id == slot_id,
            )
        )

    async def update_slot(
        self, slot_id: uuid.UUID, version: int, values: dict[str, Any]
    ) -> ParkingSlot | None:
        result = await self.session.execute(
            update(ParkingSlot)
            .where(ParkingSlot.id == slot_id, ParkingSlot.version == version)
            .values(**values, version=ParkingSlot.version + 1, updated_at=func.now())
            .returning(ParkingSlot)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def delete_slot(self, slot: ParkingSlot) -> None:
        await self.session.delete(slot)
        await self.session.flush()

    async def clear_slots_of(self, unit_ids: Sequence[uuid.UUID]) -> None:
        """Used by the booking flow later: free every bay allotted to these units."""
        await self.session.execute(
            update(ParkingSlot)
            .where(ParkingSlot.unit_id.in_(unit_ids))
            .values(status="free", unit_id=None, version=ParkingSlot.version + 1)
        )

    # --- import ------------------------------------------------------------------------------

    async def units_by_number(
        self, org: uuid.UUID, project: uuid.UUID, numbers: Sequence[str]
    ) -> dict[str, Unit]:
        result = await self.session.scalars(
            select(Unit).where(_mine(org, project), Unit.number.in_(numbers))
        )
        return {u.number: u for u in result}

    async def slots_by_key(
        self, org: uuid.UUID, area_ids: Sequence[uuid.UUID]
    ) -> dict[tuple[uuid.UUID, int], ParkingSlot]:
        result = await self.session.scalars(
            select(ParkingSlot).where(
                ParkingSlot.organization_id == org, ParkingSlot.area_id.in_(area_ids)
            )
        )
        return {(s.area_id, s.bay_number): s for s in result}


__all__ = ["EFFECTIVE_STATUS", "PRICE", "InventoryRepository", "UnitFilters", "apply_unit_filters"]
