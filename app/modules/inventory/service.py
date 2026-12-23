"""Business rules and transaction boundaries (commit happens here, once per use case).

The rules that matter most:
- Status changes only through ``transition``. A change is a conditional UPDATE (``WHERE status =
  :from``), so two people racing for one unit cannot both win; there is no read-then-write.
- Every status change writes an append-only history row in the same transaction.
- A hold that has expired is treated as released by every read, whether or not the sweep has run.
"""

import hashlib
import math
import uuid
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.foundation.interface import release_blocker
from app.modules.inventory import floor_plans, importer
from app.modules.inventory.booking import available_bays, free_bays_by_level
from app.modules.inventory.models import (
    BuildingFloor,
    ParkingArea,
    ParkingPriceOption,
    ParkingSlot,
    SiteRoad,
    SiteShape,
    Tower,
    Unit,
    UnitType,
)
from app.modules.inventory.repository import InventoryRepository, UnitFilters
from app.modules.inventory.schemas import (
    MAX_GENERATED_BAYS,
    BulkLabels,
    BulkLabelsResult,
    ChangedUnit,
    FloorFacilityOut,
    FloorFacilitySet,
    FloorPlanOut,
    FloorPlanRoom,
    HistoryOut,
    HoldOut,
    ImportIssue,
    ImportReport,
    LevelLayout,
    ParkingAreaCreate,
    ParkingAreaOut,
    ParkingAreaUpdate,
    ParkingBaysAdd,
    ParkingBaysAdded,
    ParkingLevelNeed,
    ParkingLevelOut,
    ParkingOptionOut,
    ParkingPriceCreate,
    ParkingPriceOut,
    ParkingPriceUpdate,
    ParkingSlotCreate,
    ParkingSlotDetails,
    ParkingSlotOut,
    ParkingSlotUpdate,
    PriceBreakup,
    SiteLayoutSet,
    SiteRoadOut,
    SiteShapeOut,
    SkippedUnit,
    StatRow,
    StatsOut,
    StructureOut,
    TowerBaysFromFlats,
    TowerBaysPlan,
    TowerCreate,
    TowerOut,
    TowerParkingOut,
    TowerParkingSet,
    TowerUpdate,
    TransitionFilters,
    TransitionRequest,
    TransitionResult,
    UnitBayOut,
    UnitCreate,
    UnitDetail,
    UnitDetailsUpdate,
    UnitFull,
    UnitTypeCreate,
    UnitTypeOut,
    UnitTypeUpdate,
    UnitUpdate,
)
from app.modules.planning.models import OwnershipAllocation

MAX_BULK = 1000
EXPORT_MAX_ROWS = 50_000
HISTORY_LIMIT = 20
FROZEN = ("booked", "registered")
STATUS_ORDER = ("not_released", "open", "hold", "booked", "registered")
STATUS_LABEL = {
    "not_released": "Not released",
    "open": "Open for booking",
    "hold": "On hold",
    "booked": "Booked",
    "registered": "Registered",
}
# What an action needs the unit to be, and the permission it takes.
_EXPECTED = {
    "open": "not released",
    "hold_back": "open",
    "hold": "open",
    "release": "on hold",
    "extend": "on hold",
}
_AUDIT_ACTION = {
    "open": "Opened units for booking",
    "hold_back": "Held units back",
    "hold": "Placed hold",
    "release": "Released hold",
    "extend": "Extended hold",
}


def _wrong_state(current: str, action: str) -> str:
    return f"The unit is {STATUS_LABEL[current].lower()}; it must be {_EXPECTED[action]}."


def to_filters(body: TransitionFilters | None) -> UnitFilters:
    if body is None:
        return UnitFilters()
    return UnitFilters(
        tower_id=tuple(body.tower_id),
        unit_type_id=tuple(body.unit_type_id),
        facing=tuple(body.facing),
        status=tuple(body.status),
        floor_min=body.floor_min,
        floor_max=body.floor_max,
        price_min=body.price_min,
        price_max=body.price_max,
        q=body.q,
    )


def _conflict_from(exc: IntegrityError) -> Exception:
    """A database constraint that the pre-checks did not catch, in words a person can act on."""
    text = str(exc.orig)
    known = {
        "uq_units_project_id_number": "A unit with this number already exists.",
        "uq_units_tower_id_floor_position": "Another unit is already at this floor and position.",
        "uq_towers_project_id_name": "A tower with this name already exists.",
        "uq_unit_types_project_id_name": "A unit type with this name already exists.",
        "uq_parking_areas_project_id_name": "A parking area with this name already exists.",
        "uq_parking_price_options_project_id_code": "This parking package already has a price.",
        "uq_parking_slots_area_id_bay_number": "This bay number already exists in the area.",
        "uq_unit_holds_one_active": "Someone else just placed a hold on this unit.",
        "ck_units_saleable_covers_carpet": "The saleable area cannot be below the carpet area.",
    }
    for name, message in known.items():
        if name in text:
            return ConflictError(message)
    if "fk_parking_slots_unit_id_units" in text or "fk_unit_status_history" in text:
        return ConflictError("This unit is still referenced by parking or history.")
    raise exc


def _check_design(floors: int, commercial: int, service: int, refuge: int) -> None:
    """The commercial, service and refuge floors are among the building's floors."""
    if commercial + service + refuge > floors:
        raise UnprocessableError(
            f"The commercial, service and refuge floors ({commercial + service + refuge}) cannot"
            f" be more than the {floors} floors of the building."
        )


def parking_area_name(tower: str) -> str:
    """The parking area set up with a tower, for example ``A parking``."""
    return f"{tower} parking"


class InventoryService:
    def __init__(self, session: AsyncSession, *, hold_hours: int, max_holds: int) -> None:
        self.session = session
        self.repo = InventoryRepository(session)
        self.hold_hours = hold_hours
        self.max_holds = max_holds

    async def _project(self, ctx: AuthContext, project_id: uuid.UUID) -> uuid.UUID:
        if not await self.repo.project_exists(ctx.organization.id, project_id):
            raise NotFoundError("Project not found.")
        return ctx.organization.id

    async def _audit(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        action: str,
        detail: str = "",
        target: uuid.UUID | None = None,
    ) -> None:
        await record_audit(
            self.session,
            ctx,
            client,
            category="Inventory",
            action=action,
            detail=detail,
            target_type="unit" if target else None,
            target_id=target,
        )

    # --- structure ---------------------------------------------------------------------------

    async def structure(self, ctx: AuthContext, project_id: uuid.UUID) -> tuple[StructureOut, str]:
        org = await self._project(ctx, project_id)
        out = StructureOut(
            towers=[TowerOut.model_validate(t) for t in await self.repo.towers(org, project_id)],
            unit_types=[
                UnitTypeOut.model_validate(t) for t in await self.repo.unit_types(org, project_id)
            ],
            parking_areas=[
                ParkingAreaOut.model_validate(a)
                for a in await self.repo.parking_areas(org, project_id)
            ],
            parking_prices=[
                ParkingPriceOut.model_validate(p)
                for p in await self.repo.parking_prices(org, project_id)
            ],
            parking_summary=[
                ParkingLevelOut.model_validate(r, from_attributes=True)
                for r in await self.repo.parking_summary(org, project_id)
            ],
            floor_facilities=[
                FloorFacilityOut.model_validate(f)
                for f in await self.repo.building_floors(org, project_id)
            ],
            site_roads=[
                SiteRoadOut.model_validate(r) for r in await self.repo.site_roads(org, project_id)
            ],
            site_shapes=[
                SiteShapeOut.model_validate(s) for s in await self.repo.site_shapes(org, project_id)
            ],
        )
        # The ETag comes from the data itself, so nothing is cached in memory between requests.
        etag = hashlib.sha256(out.model_dump_json().encode()).hexdigest()[:32]
        return out, f'"{etag}"'

    async def create_tower(
        self, ctx: AuthContext, project_id: uuid.UUID, data: TowerCreate, client: ClientInfo
    ) -> TowerOut:
        org = await self._project(ctx, project_id)
        if data.kind != "tower" and data.parking_levels:
            raise UnprocessableError(f"A {data.kind} has no parking of its own.")
        _check_design(data.floors, data.commercial_floors, data.service_floors, data.refuge_floors)
        tower = Tower(organization_id=org, project_id=project_id, **data.model_dump())
        return await self._save_structure(ctx, client, tower, TowerOut, f"Added tower {data.name}")

    async def update_tower(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        tower_id: uuid.UUID,
        data: TowerUpdate,
        client: ClientInfo,
    ) -> TowerOut:
        org = await self._project(ctx, project_id)
        tower = await self.repo.get_tower(org, project_id, tower_id)
        if tower is None:
            raise NotFoundError("Tower not found.")
        if tower.kind != "tower" and data.parking_levels:
            raise UnprocessableError(f"{tower.name} is a {tower.kind}; it has no parking.")
        changes = data.model_dump(exclude_unset=True)
        _check_design(
            changes.get("floors", tower.floors),
            changes.get("commercial_floors", tower.commercial_floors),
            changes.get("service_floors", tower.service_floors),
            changes.get("refuge_floors", tower.refuge_floors),
        )
        for field, value in changes.items():
            setattr(tower, field, value)
        return await self._save_structure(
            ctx, client, tower, TowerOut, f"Edited tower {tower.name}"
        )

    async def set_site_layout(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        data: SiteLayoutSet,
        client: ClientInfo,
    ) -> list[TowerOut]:
        """Save where the buildings of the project stand on the site plan, all in one go. Every
        building must be one of this project's; one given no coordinates goes back to the 3D
        view's own placement."""
        org = await self._project(ctx, project_id)
        towers = {t.id: t for t in await self.repo.towers(org, project_id)}
        for place in data.towers:
            if place.tower_id not in towers:
                raise UnprocessableError("A building in the layout is not part of this project.")
        for place in data.towers:
            tower = towers[place.tower_id]
            cents = Decimal("0.01")
            tower.site_x_m = None if place.x_m is None else place.x_m.quantize(cents)
            tower.site_y_m = None if place.y_m is None else place.y_m.quantize(cents)
            tower.site_rotation = place.rotation if place.x_m is not None else 0
        if data.roads is not None:
            await self.repo.clear_site_roads(org, project_id)
            for road in data.roads:
                await self.repo.add(
                    SiteRoad(organization_id=org, project_id=project_id, **road.model_dump())
                )
        if data.shapes is not None:
            await self.repo.clear_site_shapes(org, project_id)
            for shape in data.shapes:
                await self.repo.add(
                    SiteShape(
                        organization_id=org,
                        project_id=project_id,
                        **shape.model_dump(mode="json"),
                    )
                )
        await self._audit(ctx, client, "Arranged the buildings, roads and spaces on the site plan")
        await self.session.commit()
        return [TowerOut.model_validate(t) for t in towers.values()]

    async def set_tower_parking(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        tower_id: uuid.UUID,
        data: TowerParkingSet,
        client: ClientInfo,
    ) -> TowerParkingOut:
        """Bring a tower's parking up to the bays per level asked for: add the levels and bays that
        are missing, in the tower's own parking area (made on the first call). Nothing is removed,
        so asking for less than there already is refused."""
        org = await self._project(ctx, project_id)
        tower = await self.repo.get_tower(org, project_id, tower_id)
        if tower is None:
            raise NotFoundError("Tower not found.")
        if tower.kind != "tower":
            raise UnprocessableError(
                f"{tower.name} is a {tower.kind}; it has no parking of its own."
            )
        if len(data.levels) < tower.parking_levels:
            raise UnprocessableError(
                f"{tower.name} already has {tower.parking_levels} parking levels; "
                "levels cannot be removed here."
            )
        area = await self.repo.tower_parking_area(
            org, project_id, tower, parking_area_name(tower.name)
        )
        existing: dict[str, int] = {}
        highest = 0
        if area is None:
            area = ParkingArea(
                organization_id=org,
                project_id=project_id,
                tower_id=tower.id,
                name=parking_area_name(tower.name),
            )
            await self.repo.add(area)
        else:
            area.tower_id = tower.id
            existing, highest = await self.repo.bays_by_level(org, area.id)
        bays: list[ParkingSlot] = []
        for level, wanted in enumerate(data.levels, start=1):
            code = f"B{level}"
            have = existing.get(code, 0)
            if wanted < have:
                raise UnprocessableError(
                    f"Level {code} already has {have} bays; bays cannot be removed here."
                )
            for _ in range(wanted - have):
                highest += 1
                bays.append(
                    ParkingSlot(
                        organization_id=org,
                        area_id=area.id,
                        bay_number=highest,
                        vehicle_type="car",
                        level_code=code,
                        floor=-level,
                    )
                )
        tower.parking_levels = len(data.levels)
        try:
            await self.repo.add_all(bays)
            await self._audit(
                ctx,
                client,
                f"Set up parking for tower {tower.name}",
                f"{len(data.levels)} levels, {len(bays)} bays added",
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise _conflict_from(exc) from exc
        return TowerParkingOut(tower=TowerOut.model_validate(tower), bays_added=len(bays))

    async def set_tower_bays_from_flats(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        tower_id: uuid.UUID,
        data: TowerBaysFromFlats,
        client: ClientInfo,
    ) -> TowerBaysPlan:
        """Create the bays a tower needs for its flats: ``bays_per_flat`` for each flat, which come
        with it, and ``extra_percent`` of that many again for sale. Only the shortfall is created,
        spread over the levels, so asking again never doubles the bays. With ``preview`` nothing is
        written."""
        org = await self._project(ctx, project_id)
        tower = await self.repo.get_tower(org, project_id, tower_id)
        if tower is None:
            raise NotFoundError("Tower not found.")
        if tower.kind != "tower":
            raise UnprocessableError(
                f"{tower.name} is a {tower.kind}; it has no parking of its own."
            )
        levels = data.levels or max(tower.parking_levels, 1)
        if levels < tower.parking_levels:
            raise UnprocessableError(
                f"{tower.name} already has {tower.parking_levels} parking levels; "
                "levels cannot be removed here."
            )
        flats = await self.repo.count_units(org, project_id, UnitFilters(tower_id=(tower.id,)))
        if flats == 0:
            raise UnprocessableError(f"{tower.name} has no flats yet, so there is nothing to size.")
        included_wanted = flats * data.bays_per_flat
        extra_wanted = math.ceil(included_wanted * data.extra_percent / 100)
        area = await self.repo.tower_parking_area(
            org, project_id, tower, parking_area_name(tower.name)
        )
        by_status: dict[str, int] = {}
        highest = 0
        if area is not None:
            by_status = await self.repo.bays_by_status(org, area.id)
            _, highest = await self.repo.bays_by_level(org, area.id)
        included_have = by_status.get("free", 0) + by_status.get("allotted", 0)
        extra_have = by_status.get("separate_sale", 0)
        included_added = max(0, included_wanted - included_have)
        extra_added = max(0, extra_wanted - extra_have)
        if highest + included_added + extra_added > MAX_GENERATED_BAYS:
            raise UnprocessableError(
                f"{tower.name} would have more than {MAX_GENERATED_BAYS} bays; "
                "set its bays level by level instead."
            )
        single_levels = {
            p.code for p in await self.repo.parking_prices(org, project_id) if "+" not in p.code
        }
        plan = TowerBaysPlan(
            tower=TowerOut.model_validate(tower),
            flats=flats,
            levels=levels,
            included_wanted=included_wanted,
            extra_wanted=extra_wanted,
            included_have=included_have,
            extra_have=extra_have,
            included_added=included_added,
            extra_added=extra_added,
            unpriced_levels=[f"B{n}" for n in range(1, levels + 1) if f"B{n}" not in single_levels],
            applied=False,
        )
        if data.preview or included_added + extra_added == 0:
            return plan
        if area is None:
            area = ParkingArea(
                organization_id=org,
                project_id=project_id,
                tower_id=tower.id,
                name=parking_area_name(tower.name),
            )
            await self.repo.add(area)
        else:
            area.tower_id = tower.id
        # The bays that come with a flat first, then those for sale, each group dealt out over the
        # levels in turn so the basements fill evenly.
        kinds = ["free"] * included_added + ["separate_sale"] * extra_added
        group_index = {"free": 0, "separate_sale": 0}
        bays: list[ParkingSlot] = []
        for kind in kinds:
            level = group_index[kind] % levels + 1
            group_index[kind] += 1
            highest += 1
            bays.append(
                ParkingSlot(
                    organization_id=org,
                    area_id=area.id,
                    bay_number=highest,
                    vehicle_type="car",
                    level_code=f"B{level}",
                    floor=-level,
                    status=kind,
                    sale_price=data.extra_price if kind == "separate_sale" else None,
                )
            )
        tower.parking_levels = max(tower.parking_levels, levels)
        try:
            await self.repo.add_all(bays)
            await self._audit(
                ctx,
                client,
                f"Set up parking for tower {tower.name} from its flats",
                f"{flats} flats: {included_added} bays with the flats, {extra_added} for sale",
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise _conflict_from(exc) from exc
        return plan.model_copy(update={"applied": True, "tower": TowerOut.model_validate(tower)})

    async def _non_tower(
        self, org: uuid.UUID, project_id: uuid.UUID, tower_id: uuid.UUID, floor: int
    ) -> Tower:
        tower = await self.repo.get_tower(org, project_id, tower_id)
        if tower is None:
            raise NotFoundError("Building not found.")
        if tower.kind == "tower":
            raise UnprocessableError(f"{tower.name} is a tower of flats; its floors have flats.")
        if floor > tower.floors:
            raise UnprocessableError(f"{tower.name} has {tower.floors} floors.")
        return tower

    async def set_floor_facility(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        tower_id: uuid.UUID,
        floor: int,
        data: FloorFacilitySet,
        client: ClientInfo,
    ) -> FloorFacilityOut:
        """Say what one floor of a clubhouse or other building is (a second call changes it)."""
        org = await self._project(ctx, project_id)
        tower = await self._non_tower(org, project_id, tower_id, floor)
        item = await self.repo.get_building_floor(org, project_id, tower_id, floor)
        if item is None:
            item = BuildingFloor(
                organization_id=org, project_id=project_id, tower_id=tower_id, floor=floor
            )
        item.name, item.kind, item.notes = data.name, data.kind, data.notes or None
        await self.repo.add(item)
        await self._audit(
            ctx, client, "Named building floor", f"{tower.name} floor {floor}: {data.name}"
        )
        await self.session.commit()
        return FloorFacilityOut.model_validate(item)

    async def clear_floor_facility(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        tower_id: uuid.UUID,
        floor: int,
        client: ClientInfo,
    ) -> None:
        org = await self._project(ctx, project_id)
        tower = await self._non_tower(org, project_id, tower_id, floor)
        item = await self.repo.get_building_floor(org, project_id, tower_id, floor)
        if item is None:
            raise NotFoundError("That floor has no name to clear.")
        await self.repo.delete_building_floor(item)
        await self._audit(ctx, client, "Cleared building floor", f"{tower.name} floor {floor}")
        await self.session.commit()

    async def _level_area(
        self, org: uuid.UUID, project_id: uuid.UUID, area_id: uuid.UUID, level_code: str
    ) -> ParkingArea:
        """The parking area, checked to have this level: a tower's area only has its own levels."""
        area = await self.repo.get_parking_area(org, project_id, area_id)
        if area is None:
            raise NotFoundError("Parking area not found.")
        if area.tower_id is not None:
            tower = await self.repo.get_tower(org, project_id, area.tower_id)
            if tower is not None and int(level_code[1:]) > tower.parking_levels:
                raise UnprocessableError(
                    f"{tower.name} has {tower.parking_levels} parking levels; "
                    f"there is no {level_code}."
                )
        return area

    async def set_level_layout(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        area_id: uuid.UUID,
        level_code: str,
        data: LevelLayout,
        client: ClientInfo,
    ) -> ParkingAreaOut:
        """Save how one level is drawn. Bays are not touched, only the rows they are shown in."""
        org = await self._project(ctx, project_id)
        area = await self._level_area(org, project_id, area_id, level_code)
        area.layout = {**area.layout, level_code: data.model_dump()}  # a new dict: JSONB change
        await self._audit(
            ctx,
            client,
            "Changed parking layout",
            f"{area.name} {level_code}: {data.bays_per_row} per row",
        )
        await self.session.commit()
        return ParkingAreaOut.model_validate(area)

    async def add_level_bays(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        area_id: uuid.UUID,
        level_code: str,
        data: ParkingBaysAdd,
        client: ClientInfo,
    ) -> ParkingBaysAdded:
        """Add free bays at the end of one level, numbered on from the area's highest bay."""
        org = await self._project(ctx, project_id)
        area = await self._level_area(org, project_id, area_id, level_code)
        _, highest = await self.repo.bays_by_level(org, area.id)
        bays = [
            ParkingSlot(
                organization_id=org,
                area_id=area.id,
                bay_number=highest + n,
                vehicle_type=data.vehicle_type,
                level_code=level_code,
                floor=-int(level_code[1:]),
            )
            for n in range(1, data.count + 1)
        ]
        try:
            await self.repo.add_all(bays)
            await self._audit(
                ctx, client, "Added parking bays", f"{area.name} {level_code}: {data.count} bays"
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise _conflict_from(exc) from exc
        return ParkingBaysAdded(added=len(bays))

    async def parking_options(
        self, ctx: AuthContext, project_id: uuid.UUID, unit_id: uuid.UUID
    ) -> list[ParkingOptionOut]:
        """The project's parking packages for this flat, each with what it needs on every level
        and whether that many bays are free now (in the flat's own tower)."""
        org = await self._project(ctx, project_id)
        free = await free_bays_by_level(self.session, org, project_id, unit_id)
        out: list[ParkingOptionOut] = []
        for option in await self.repo.parking_prices(org, project_id):
            counts: dict[str, int] = {}
            for level in option.code.split("+"):
                counts[level] = counts.get(level, 0) + 1
            needs = [
                ParkingLevelNeed(level=lv, needed=n, free=free.get(lv, 0))
                for lv, n in sorted(counts.items())
            ]
            short = [n for n in needs if n.free < n.needed]
            reason = (
                "; ".join(
                    f"{n.level}: needs {n.needed}, {n.free} free"
                    if n.free
                    else f"{n.level}: none free"
                    for n in short
                )
                or None
            )
            out.append(
                ParkingOptionOut(
                    id=option.id,
                    code=option.code,
                    price=option.price,
                    available=not short,
                    needs=needs,
                    reason=reason,
                )
            )
        return out

    async def unit_bays(
        self, ctx: AuthContext, project_id: uuid.UUID, unit_id: uuid.UUID
    ) -> list[UnitBayOut]:
        """The bays in the flat's own tower that it can be booked with, and what each costs."""
        org = await self._project(ctx, project_id)
        bays = await available_bays(self.session, org, project_id, unit_id)
        return [UnitBayOut.model_validate(b, from_attributes=True) for b in bays]

    async def create_unit_type(
        self, ctx: AuthContext, project_id: uuid.UUID, data: UnitTypeCreate, client: ClientInfo
    ) -> UnitTypeOut:
        org = await self._project(ctx, project_id)
        item = UnitType(organization_id=org, project_id=project_id, **data.model_dump())
        return await self._save_structure(
            ctx, client, item, UnitTypeOut, f"Added unit type {data.name}"
        )

    async def update_unit_type(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        type_id: uuid.UUID,
        data: UnitTypeUpdate,
        client: ClientInfo,
    ) -> UnitTypeOut:
        org = await self._project(ctx, project_id)
        item = await self.repo.get_unit_type(org, project_id, type_id)
        if item is None:
            raise NotFoundError("Unit type not found.")
        for field, value in data.model_dump(exclude_unset=True).items():
            setattr(item, field, value)
        return await self._save_structure(
            ctx, client, item, UnitTypeOut, f"Edited unit type {item.name}"
        )

    async def create_parking_area(
        self, ctx: AuthContext, project_id: uuid.UUID, data: ParkingAreaCreate, client: ClientInfo
    ) -> ParkingAreaOut:
        org = await self._project(ctx, project_id)
        item = ParkingArea(organization_id=org, project_id=project_id, **data.model_dump())
        return await self._save_structure(
            ctx, client, item, ParkingAreaOut, f"Added parking area {data.name}"
        )

    async def update_parking_area(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        area_id: uuid.UUID,
        data: ParkingAreaUpdate,
        client: ClientInfo,
    ) -> ParkingAreaOut:
        org = await self._project(ctx, project_id)
        item = await self.repo.get_parking_area(org, project_id, area_id)
        if item is None:
            raise NotFoundError("Parking area not found.")
        for field, value in data.model_dump(exclude_unset=True).items():
            setattr(item, field, value)
        return await self._save_structure(
            ctx, client, item, ParkingAreaOut, f"Edited parking area {item.name}"
        )

    async def create_parking_price(
        self, ctx: AuthContext, project_id: uuid.UUID, data: ParkingPriceCreate, client: ClientInfo
    ) -> ParkingPriceOut:
        org = await self._project(ctx, project_id)
        item = ParkingPriceOption(organization_id=org, project_id=project_id, **data.model_dump())
        return await self._save_structure(
            ctx, client, item, ParkingPriceOut, f"Added parking price {data.code}"
        )

    async def update_parking_price(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        option_id: uuid.UUID,
        data: ParkingPriceUpdate,
        client: ClientInfo,
    ) -> ParkingPriceOut:
        org = await self._project(ctx, project_id)
        item = await self.repo.get_parking_price(org, project_id, option_id)
        if item is None:
            raise NotFoundError("Parking price not found.")
        for field, value in data.model_dump(exclude_unset=True).items():
            setattr(item, field, value)
        return await self._save_structure(
            ctx, client, item, ParkingPriceOut, f"Edited parking price {item.code}"
        )

    async def delete_parking_price(
        self, ctx: AuthContext, project_id: uuid.UUID, option_id: uuid.UUID, client: ClientInfo
    ) -> None:
        org = await self._project(ctx, project_id)
        item = await self.repo.get_parking_price(org, project_id, option_id)
        if item is None:
            raise NotFoundError("Parking price not found.")
        await self.repo.delete_parking_price(item)
        await self._audit(ctx, client, f"Removed parking price {item.code}")
        await self.session.commit()

    async def _save_structure[T](
        self, ctx: AuthContext, client: ClientInfo, entity: Any, out: type[T], action: str
    ) -> T:
        try:
            await self.repo.add(entity)
            await self._audit(ctx, client, action)
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise _conflict_from(exc) from exc
        return out.model_validate(entity)  # type: ignore[attr-defined, no-any-return]

    # --- units: reads ------------------------------------------------------------------------

    async def list_units(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        f: UnitFilters,
        *,
        full: bool,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[Any], int]:
        org = await self._project(ctx, project_id)
        rows = await self.repo.list_units(org, project_id, f, full=full, limit=limit, offset=offset)
        return rows, await self.repo.count_units(org, project_id, f)

    async def stats(
        self, ctx: AuthContext, project_id: uuid.UUID, f: UnitFilters, group_by: str
    ) -> StatsOut:
        org = await self._project(ctx, project_id)
        found = await self.repo.stats(org, project_id, f, group_by)
        if group_by == "status":
            counts = {key: n for key, _, n in found}
            rows = [
                StatRow(key=s, label=STATUS_LABEL[s], count=counts.get(s, 0)) for s in STATUS_ORDER
            ]
        else:
            rows = [StatRow(key=k, label=label, count=n) for k, label, n in found]
        return StatsOut(
            group_by=group_by,
            total=sum(r.count for r in rows),
            rows=rows,
            saleable_area=await self.repo.saleable_area(org, project_id, f),
        )

    async def unit_detail(
        self, ctx: AuthContext, project_id: uuid.UUID, unit_id: uuid.UUID, *, history: bool
    ) -> UnitDetail:
        org = await self._project(ctx, project_id)
        row = await self.repo.get_unit_row(org, project_id, unit_id)
        if row is None:
            raise NotFoundError("Unit not found.")
        full = UnitFull.model_validate(dict(row._mapping))
        hold = await self.repo.active_hold(unit_id)
        slots = await self.repo.slots_for_unit(org, unit_id)
        past = await self.repo.history(unit_id, HISTORY_LIMIT) if history else None
        return UnitDetail(
            **full.model_dump(),
            price_breakup=PriceBreakup(
                base=(full.saleable_area * full.base_rate).quantize(Decimal("0.01"), ROUND_HALF_UP),
                floor_rise=full.floor_rise_amount,
                view_charge=full.view_charge_amount,
                additional_price=full.additional_price_amount,
                additional_price_reason=full.additional_price_reason,
                total=full.price,
            ),
            parking_slots=[ParkingSlotOut.model_validate(dict(s._mapping)) for s in slots],
            hold=(
                HoldOut(
                    id=hold.id,
                    held_by_label=hold.held_by_label,
                    note=hold.note,
                    expires_at=hold.expires_at,
                    extended=hold.extended_at is not None,
                )
                if hold
                else None
            ),
            history=[HistoryOut.model_validate(h, from_attributes=True) for h in past]
            if past is not None
            else None,
            server_time=datetime.now(UTC),
        )

    async def floor_plan(
        self, ctx: AuthContext, project_id: uuid.UUID, unit_id: uuid.UUID
    ) -> FloorPlanOut:
        """The flat's rooms from the parameter file: its own entry, else its type's."""
        org = await self._project(ctx, project_id)
        row = await self.repo.get_unit_row(org, project_id, unit_id)
        if row is None:
            raise NotFoundError("Unit not found.")
        unit = UnitFull.model_validate(dict(row._mapping))
        found = floor_plans.rooms_for(unit.number, unit.unit_type_name)
        if found is None:
            raise NotFoundError(f"No floor plan parameters for {unit.number} or its type.")
        source, rooms = found
        return FloorPlanOut(
            unit_id=unit.id,
            unit_number=unit.number,
            unit_type_name=unit.unit_type_name,
            source=source,
            carpet_area=unit.carpet_area,
            total_sqft=sum(r.sqft for r in rooms),
            rooms=[FloorPlanRoom(name=r.name, kind=r.kind, sqft=r.sqft) for r in rooms],
        )

    # --- units: writes -----------------------------------------------------------------------

    async def _check_refs(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        tower_id: uuid.UUID | None,
        type_id: uuid.UUID | None,
        floor: int | None,
        ownership_allocation_id: uuid.UUID | None = None,
    ) -> None:
        if tower_id is not None:
            tower = await self.repo.get_tower(org, project_id, tower_id)
            if tower is None:
                raise UnprocessableError("Unknown tower.")
            if tower.kind != "tower":
                raise UnprocessableError(f"{tower.name} is a {tower.kind}; it has no flats.")
            if floor is not None and floor > tower.floors:
                raise UnprocessableError(f"Tower {tower.name} has {tower.floors} floors.")
        if type_id is not None and await self.repo.get_unit_type(org, project_id, type_id) is None:
            raise UnprocessableError("Unknown unit type.")
        if ownership_allocation_id is not None:
            allocation = await self.session.scalar(
                select(OwnershipAllocation).where(
                    OwnershipAllocation.id == ownership_allocation_id,
                    OwnershipAllocation.organization_id == org,
                    OwnershipAllocation.project_id == project_id,
                )
            )
            if allocation is None:
                raise UnprocessableError("Unknown ownership allocation.")

    async def create_unit(
        self, ctx: AuthContext, project_id: uuid.UUID, data: UnitCreate, client: ClientInfo
    ) -> UnitDetail:
        org = await self._project(ctx, project_id)
        await self._check_refs(
            org,
            project_id,
            data.tower_id,
            data.unit_type_id,
            data.floor,
            data.ownership_allocation_id,
        )
        unit = Unit(
            organization_id=org,
            project_id=project_id,
            inventory_number=await self.repo.next_inventory_number(org, project_id),
            **data.model_dump(),
        )
        try:
            await self.repo.add(unit)
            await self._audit(ctx, client, "Added unit", unit.number, unit.id)
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise _conflict_from(exc) from exc
        return await self.unit_detail(ctx, project_id, unit.id, history=False)

    async def update_unit(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        unit_id: uuid.UUID,
        data: UnitUpdate,
        client: ClientInfo,
    ) -> UnitDetail:
        org = await self._project(ctx, project_id)
        unit = await self.repo.get_unit(org, project_id, unit_id)
        if unit is None:
            raise NotFoundError("Unit not found.")
        if unit.status in FROZEN:
            raise ConflictError("Booked and registered units cannot be changed.")
        values = data.model_dump(exclude_unset=True, exclude={"version"})
        saleable = values.get("saleable_area", unit.saleable_area)
        carpet = values.get("carpet_area", unit.carpet_area)
        if saleable < carpet:
            raise UnprocessableError("The saleable area cannot be smaller than the carpet area.")
        await self._check_refs(
            org,
            project_id,
            values.get("tower_id"),
            values.get("unit_type_id"),
            values.get("floor"),
            values.get("ownership_allocation_id"),
        )
        money = (
            "base_rate",
            "floor_rise_amount",
            "view_charge_amount",
            "additional_price_amount",
        )
        priced = [
            f"{f.replace('_', ' ')} {getattr(unit, f)} to {values[f]}"
            for f in money
            if f in values and Decimal(values[f]) != getattr(unit, f)
        ]
        number = unit.number
        try:
            updated = await self.repo.update_unit(org, project_id, unit_id, data.version, values)
        except IntegrityError as exc:
            await self.session.rollback()
            raise _conflict_from(exc) from exc
        if updated is None:
            await self.session.rollback()
            raise ConflictError("This unit was changed by someone else. Reload it and try again.")
        if priced:
            await self._audit(
                ctx, client, "Changed unit price", f"{number}: " + "; ".join(priced), unit_id
            )
        else:
            await self._audit(ctx, client, "Edited unit", number, unit_id)
        await self.session.commit()
        return await self.unit_detail(ctx, project_id, unit_id, history=False)

    async def update_details(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        unit_id: uuid.UUID,
        data: UnitDetailsUpdate,
        client: ClientInfo,
    ) -> UnitDetail:
        """Labels, flags, deposits, side dimensions and the associate: allowed on a booked flat."""
        org = await self._project(ctx, project_id)
        values = data.model_dump(exclude_unset=True)
        if "is_mortgaged" in values:
            raise UnprocessableError("Mortgage status is managed by the mortgage register.")
        associate = values.get("associate_id")
        if associate is not None and not await self.repo.active_user(org, associate):
            raise UnprocessableError("The associate is not an active user.")
        number = await self.repo.update_details(org, project_id, unit_id, values)
        if number is None:
            raise NotFoundError("Unit not found.")
        await self._audit(
            ctx, client, "Edited unit details", f"{number}: " + ", ".join(sorted(values)), unit_id
        )
        await self.session.commit()
        return await self.unit_detail(ctx, project_id, unit_id, history=False)

    async def bulk_labels(
        self, ctx: AuthContext, project_id: uuid.UUID, data: BulkLabels, client: ClientInfo
    ) -> BulkLabelsResult:
        org = await self._project(ctx, project_id)
        try:
            changed = await self.repo.bulk_labels(org, project_id, data.ids, data.add, data.remove)
        except DBAPIError as exc:  # a flat would hold more than 20 labels
            await self.session.rollback()
            raise UnprocessableError("A flat can have at most 20 labels.") from exc
        parts = []
        if data.add:
            parts.append("added " + ", ".join(data.add))
        if data.remove:
            parts.append("removed " + ", ".join(data.remove))
        await self._audit(
            ctx, client, "Changed unit labels", f"{changed} flats: " + "; ".join(parts)
        )
        await self.session.commit()
        return BulkLabelsResult(changed=changed)

    async def export_units(
        self, ctx: AuthContext, project_id: uuid.UUID, f: UnitFilters, client: ClientInfo
    ) -> list[list[Any]]:
        """The inventory list as rows for a CSV: the list's filters and columns, audited."""
        org = await self._project(ctx, project_id)
        found = await self.repo.list_units(
            org, project_id, f, full=True, limit=EXPORT_MAX_ROWS + 1, offset=0
        )
        if len(found) > EXPORT_MAX_ROWS:
            raise UnprocessableError(
                f"That is more than {EXPORT_MAX_ROWS} flats. Narrow the filters."
            )
        await self._audit(ctx, client, "Exported inventory", f"{len(found)} flats")
        await self.session.commit()
        return [
            [
                r.number,
                r.tower_name,
                r.floor,
                r.unit_type_name,
                r.facing,
                r.saleable_area,
                r.status,
                ", ".join(r.labels or []),
                "yes" if r.is_mortgaged else "no",
                "yes" if r.is_corner else "no",
                "yes" if r.ready_to_move_in else "no",
                r.corpus_fund,
                r.maintenance_deposit,
                r.north,
                r.south,
                r.east,
                r.west,
                r.associate_name,
            ]
            for r in found
        ]

    async def delete_unit(
        self, ctx: AuthContext, project_id: uuid.UUID, unit_id: uuid.UUID, client: ClientInfo
    ) -> None:
        org = await self._project(ctx, project_id)
        unit = await self.repo.get_unit(org, project_id, unit_id)
        if unit is None:
            raise NotFoundError("Unit not found.")
        if unit.status != "not_released" or await self.repo.has_history(unit_id):
            raise ConflictError("Only a unit that was never released can be deleted.")
        number = unit.number
        try:
            await self.repo.delete_unit(unit)
            await self._audit(ctx, client, "Deleted unit", number)
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise _conflict_from(exc) from exc

    # --- transitions -------------------------------------------------------------------------

    @staticmethod
    def _require(ctx: AuthContext, action: str) -> None:
        held = ctx.permissions
        ok = {
            "open": "inventory:open" in held,
            "hold_back": "inventory:open" in held,
            "hold": "inventory:hold" in held,
            "release": "inventory:hold" in held or "inventory:open" in held,
            "extend": "inventory:manage" in held,
        }[action]
        if not ok:
            raise ForbiddenError

    async def transition(
        self, ctx: AuthContext, project_id: uuid.UUID, body: TransitionRequest, client: ClientInfo
    ) -> TransitionResult:
        """The only way to change a unit's status, for one unit or many (same code, same rules)."""
        self._require(ctx, body.action)
        org = await self._project(ctx, project_id)
        if body.action == "open":
            # A project can hold the sale back until its design is ready.
            blocker = await release_blocker(self.session, org, project_id)
            if blocker:
                raise ConflictError(blocker)
        if body.unit_ids is not None:
            ids = list(dict.fromkeys(body.unit_ids))
        else:
            ids = await self.repo.unit_ids(org, project_id, to_filters(body.filters), MAX_BULK + 1)
        if len(ids) > MAX_BULK:
            raise UnprocessableError(f"That is more than {MAX_BULK} units. Narrow the filters.")

        changed: list[tuple[uuid.UUID, str]] = []
        reasons: dict[uuid.UUID, str] = {}
        if ids:
            try:
                changed, reasons = await self._run(ctx, org, project_id, body, ids)
            except IntegrityError as exc:
                await self.session.rollback()
                raise _conflict_from(exc) from exc

        done = {uid for uid, _ in changed}
        skipped_ids = [uid for uid in ids if uid not in done]
        known = await self.repo.statuses(org, project_id, skipped_ids) if skipped_ids else {}
        skipped = [
            SkippedUnit(
                id=uid,
                number=known[uid][0] if uid in known else None,
                reason=reasons.get(uid)
                or (
                    "Not found in this project."
                    if uid not in known
                    else _wrong_state(known[uid][1], body.action)
                ),
            )
            for uid in skipped_ids
        ]
        if len(ids) == 1 and skipped:
            await self.session.rollback()
            if skipped[0].number is None:
                raise NotFoundError("Unit not found.")
            raise ConflictError(skipped[0].reason)
        if changed:
            note = f" ({body.note})" if body.note else ""
            await self._audit(
                ctx,
                client,
                _AUDIT_ACTION[body.action],
                f"{len(changed)} changed, {len(skipped)} skipped{note}",
            )
        await self.session.commit()
        return TransitionResult(
            action=body.action,
            changed=len(changed),
            skipped=len(skipped),
            changed_units=[ChangedUnit(id=uid, number=n) for uid, n in changed],
            skipped_units=skipped,
        )

    async def _run(
        self,
        ctx: AuthContext,
        org: uuid.UUID,
        project: uuid.UUID,
        body: TransitionRequest,
        ids: list[uuid.UUID],
    ) -> tuple[list[tuple[uuid.UUID, str]], dict[uuid.UUID, str]]:
        repo = self.repo
        action = body.action
        reasons: dict[uuid.UUID, str] = {}
        if action in ("hold", "hold_back"):
            await repo.release_expired(
                org=org, project=project, unit_ids=ids
            )  # an expired hold is gone

        if action == "open":
            changed = await repo.move_units(org, project, ids, "not_released", "open")
            await self._history(ctx, changed, "not_released", "open", body.note)
        elif action == "hold_back":
            changed = await repo.move_units(org, project, ids, "open", "not_released")
            await self._history(ctx, changed, "open", "not_released", body.note)
        elif action == "hold":
            quota = max(0, self.max_holds - await repo.count_active_holds(ctx.user.id))
            current = await repo.statuses(org, project, ids)
            open_ids = [uid for uid in ids if current.get(uid, ("", ""))[1] == "open"]
            for uid in open_ids[quota:]:
                reasons[uid] = f"Hold limit reached ({self.max_holds} active holds)."
            changed = await repo.move_units(org, project, open_ids[:quota], "open", "hold")
            expires = datetime.now(UTC).replace(microsecond=0)
            await repo.add_holds(
                [
                    {
                        "organization_id": org,
                        "unit_id": uid,
                        "held_by": ctx.user.id,
                        "held_by_label": ctx.user.name,
                        "note": body.note,
                        "expires_at": expires + timedelta(hours=self.hold_hours),
                    }
                    for uid, _ in changed
                ]
            )
            await self._history(ctx, changed, "open", "hold", body.note)
        elif action == "release":
            await repo.release_expired(org=org, project=project, unit_ids=ids)
            holds = await repo.active_holds_of(ids)
            may_release_any = "inventory:open" in ctx.permissions
            eligible = []
            for uid in ids:
                hold = holds.get(uid)
                if hold is None:
                    continue
                if may_release_any or hold.held_by == ctx.user.id:
                    eligible.append(uid)
                else:
                    reasons[uid] = "Held by someone else."
            changed = await repo.move_units(org, project, eligible, "hold", "open")
            await repo.release_holds([uid for uid, _ in changed], "released")
            await self._history(ctx, changed, "hold", "open", body.note)
        else:  # extend: the hold moves, the unit's status does not
            extended = set(await repo.extend_holds(ids, self.hold_hours))
            numbers = await repo.statuses(org, project, list(extended))
            changed = [(uid, numbers[uid][0]) for uid in ids if uid in extended and uid in numbers]
            for uid in ids:
                if uid not in extended:
                    reasons[uid] = "There is no live hold, or it was already extended once."
        return changed, reasons

    async def _history(
        self,
        ctx: AuthContext,
        changed: list[tuple[uuid.UUID, str]],
        from_status: str,
        to_status: str,
        reason: str | None,
    ) -> None:
        await self.repo.add_history(
            [
                {
                    "organization_id": ctx.organization.id,
                    "unit_id": uid,
                    "from_status": from_status,
                    "to_status": to_status,
                    "changed_by": ctx.user.id,
                    "changed_by_label": ctx.user.name,
                    "reason": reason,
                }
                for uid, _ in changed
            ]
        )

    # --- parking -----------------------------------------------------------------------------

    async def list_slots(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        *,
        area_id: uuid.UUID | None,
        status: str | None,
        unit_id: uuid.UUID | None,
        limit: int,
        offset: int,
        vehicle_type: str | None = None,
        floors: Sequence[int] = (),
    ) -> tuple[list[ParkingSlotOut], int]:
        org = await self._project(ctx, project_id)
        rows, total = await self.repo.list_slots(
            org,
            project_id,
            area_id=area_id,
            status=status,
            unit_id=unit_id,
            limit=limit,
            offset=offset,
            vehicle_type=vehicle_type,
            floors=floors,
        )
        return [ParkingSlotOut.model_validate(dict(r._mapping)) for r in rows], total

    async def create_slot(
        self, ctx: AuthContext, project_id: uuid.UUID, data: ParkingSlotCreate, client: ClientInfo
    ) -> ParkingSlotOut:
        org = await self._project(ctx, project_id)
        area = await self.repo.get_parking_area(org, project_id, data.area_id)
        if area is None:
            raise UnprocessableError("Unknown parking area.")
        slot = ParkingSlot(organization_id=org, **data.model_dump())
        try:
            await self.repo.add(slot)
            await self._audit(
                ctx, client, "Added parking bay", f"{area.name} bay {slot.bay_number}"
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise _conflict_from(exc) from exc
        return await self._slot_out(org, project_id, slot.id)

    async def _slot_out(
        self, org: uuid.UUID, project_id: uuid.UUID, slot_id: uuid.UUID
    ) -> ParkingSlotOut:
        row = await self.repo.slot_row(org, project_id, slot_id)
        if row is None:
            raise NotFoundError("Parking bay not found.")
        return ParkingSlotOut.model_validate(dict(row._mapping))

    async def update_slot(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        slot_id: uuid.UUID,
        data: ParkingSlotUpdate,
        client: ClientInfo,
    ) -> ParkingSlotOut:
        """Allot a free bay to a unit, free it, or offer it for separate sale. One endpoint."""
        org = await self._project(ctx, project_id)
        slot = await self.repo.get_slot(org, project_id, slot_id)
        if slot is None:
            raise NotFoundError("Parking bay not found.")
        if slot.version != data.version:
            raise ConflictError("This bay was changed by someone else. Reload it and try again.")
        before = await self._slot_out(org, project_id, slot_id)
        label = f"{before.area_name} bay {before.bay_number}"
        values: dict[str, Any]
        if data.status == "allotted":
            if slot.status != "free":
                raise ConflictError(f"Only a free bay can be allotted; this one is {slot.status}.")
            unit = await self.repo.get_unit(org, project_id, data.unit_id) if data.unit_id else None
            if unit is None:
                raise UnprocessableError("Unknown unit.")
            values = {"status": "allotted", "unit_id": unit.id, "sale_price": None}
            action, detail = "Allotted parking", f"{label} to {unit.number}"
        elif data.status == "free":
            values = {"status": "free", "unit_id": None, "sale_price": None}
            action, detail = "Freed parking", label
        else:
            if slot.status == "allotted":
                raise ConflictError("Free the bay before offering it for separate sale.")
            values = {"status": "separate_sale", "unit_id": None, "sale_price": data.sale_price}
            action, detail = "Offered parking for sale", f"{label} at {data.sale_price}"
        try:
            updated = await self.repo.update_slot(slot_id, data.version, values)
        except IntegrityError as exc:
            await self.session.rollback()
            raise _conflict_from(exc) from exc
        if updated is None:
            await self.session.rollback()
            raise ConflictError("This bay was changed by someone else. Reload it and try again.")
        await self._audit(ctx, client, action, detail)
        await self.session.commit()
        return await self._slot_out(org, project_id, slot_id)

    async def update_slot_details(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        slot_id: uuid.UUID,
        data: ParkingSlotDetails,
        client: ClientInfo,
    ) -> ParkingSlotOut:
        """Change what a bay is (car or bike, and its size). Allotted bays keep their vehicle."""
        org = await self._project(ctx, project_id)
        slot = await self.repo.get_slot(org, project_id, slot_id)
        if slot is None:
            raise NotFoundError("Parking bay not found.")
        values = data.model_dump(exclude_unset=True, exclude={"version"})
        if slot.status == "allotted" and values.get("vehicle_type", slot.vehicle_type) != (
            slot.vehicle_type
        ):
            raise ConflictError("Free the bay before changing its vehicle type.")
        updated = await self.repo.update_slot(slot_id, data.version, values)
        if updated is None:
            await self.session.rollback()
            raise ConflictError("This bay was changed by someone else. Reload it and try again.")
        await self._audit(ctx, client, "Edited parking bay", f"bay {slot.bay_number}")
        await self.session.commit()
        return await self._slot_out(org, project_id, slot_id)

    async def delete_slot(
        self, ctx: AuthContext, project_id: uuid.UUID, slot_id: uuid.UUID, client: ClientInfo
    ) -> None:
        """Remove a bay nobody holds. An allotted or for-sale bay is freed first."""
        org = await self._project(ctx, project_id)
        slot = await self.repo.get_slot(org, project_id, slot_id)
        if slot is None:
            raise NotFoundError("Parking bay not found.")
        if slot.status != "free":
            raise ConflictError(
                "Only a free bay can be removed; this one is "
                f"{'allotted to a flat' if slot.status == 'allotted' else 'for separate sale'}."
            )
        try:
            await self.repo.delete_slot(slot)
            await self._audit(ctx, client, "Removed parking bay", f"bay {slot.bay_number}")
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("This bay is in use and cannot be removed.") from exc

    # --- import ------------------------------------------------------------------------------

    async def import_csv(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        *,
        kind: str,
        raw: bytes,
        dry_run: bool,
        client: ClientInfo,
        default_base_rate: Decimal | None = None,
        create_missing: bool = False,
    ) -> ImportReport:
        """Two phases: a dry run reports every problem and writes nothing; a real run is atomic.
        A price sheet (the client's own columns, an Excel or a CSV) is read too; with
        ``create_missing`` its towers and unit types are created when the project lacks them."""
        org = await self._project(ctx, project_id)
        if kind == "units":
            report = await self._plan_units(
                org, project_id, raw, dry_run, default_base_rate, create_missing
            )
        else:
            report = await self._plan_parking(org, project_id, raw, dry_run)
        if report.errors and not dry_run:
            await self.session.rollback()
            raise UnprocessableError(
                "The file has errors, so nothing was imported.",
                details=[
                    {"field": f"row {e.row}", "message": e.message} for e in report.errors[:100]
                ],
            )
        if not dry_run:
            try:
                await self.session.flush()
                await self._audit(
                    ctx,
                    client,
                    f"Imported {kind}",
                    f"{report.created} created, {report.updated} updated, "
                    f"{report.unchanged} unchanged, {len(report.skipped)} skipped",
                )
                await self.session.commit()
            except IntegrityError as exc:
                await self.session.rollback()
                raise _conflict_from(exc) from exc
        return report

    async def _plan_units(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        raw: bytes,
        dry_run: bool,
        default_base_rate: Decimal | None = None,
        create_missing: bool = False,
    ) -> ImportReport:
        sheet = importer.is_price_sheet(raw)
        table = importer.parse_table(
            raw, importer.SHEET_REQUIRED if sheet else importer.UNIT_REQUIRED
        )
        extras: dict[int, importer.SheetExtras] = {}
        said: Counter[str] = Counter()
        if sheet:
            if default_base_rate is None and not any(v.get("basic_rate") for _, v in table):
                raise UnprocessableError(
                    "The file has no basic price. Give the basic price per sq ft for the import."
                )
            converted: list[tuple[int, dict[str, str]]] = []
            for line, cells in table:
                out, sheet_extras = importer.sheet_unit(cells, default_base_rate)
                converted.append((line, out))
                extras[line] = sheet_extras
                said.update(sheet_extras.notes)
            table = converted
        rows, errors = importer.check_rows(table, importer.UnitRow)
        towers: dict[str, Any] = {t.name: t for t in await self.repo.towers(org, project_id)}
        types: dict[str, Any] = {t.name: t for t in await self.repo.unit_types(org, project_id)}
        if sheet:  # a sheet's "A" is the project's "Tower A"
            by_key = {importer.tower_key(name): name for name in towers}
            rows = [
                (line, row)
                if row.tower in towers or importer.tower_key(row.tower) not in by_key
                else (line, row.model_copy(update={"tower": by_key[importer.tower_key(row.tower)]}))
                for line, row in rows
            ]
        if create_missing:
            await self._create_missing(org, project_id, rows, towers, types, said, dry_run)
        existing = await self.repo.units_by_number(org, project_id, [r.number for _, r in rows])
        next_inventory_number = await self.repo.next_inventory_number(org, project_id)
        seen_numbers: dict[str, int] = {}
        seen_places: dict[tuple[str, int, int], int] = {}
        created = updated = unchanged = 0
        skipped: list[ImportIssue] = []
        for line, row in rows:
            tower, utype = towers.get(row.tower), types.get(row.unit_type)
            problem = None
            if tower is None:
                problem = f"tower: unknown tower '{row.tower}'"
            elif utype is None:
                problem = f"unit_type: unknown unit type '{row.unit_type}'"
            elif row.floor > tower.floors:
                problem = f"floor: tower {tower.name} has {tower.floors} floors"
            elif row.number in seen_numbers:
                problem = (
                    f"number: '{row.number}' is repeated (first on row {seen_numbers[row.number]})"
                )
            elif (row.tower, row.floor, row.position) in seen_places:
                problem = "position: another row uses the same tower, floor and position"
            if problem or tower is None or utype is None:
                errors.append(ImportIssue(row=line, message=problem or "invalid row"))
                continue
            seen_numbers[row.number] = line
            seen_places[(row.tower, row.floor, row.position)] = line
            values: dict[str, Any] = {
                "tower_id": tower.id,
                "unit_type_id": utype.id,
                "floor": row.floor,
                "position": row.position,
                "facing": row.facing,
                "view_label": row.view or None,
                "carpet_area": row.carpet_area,
                "saleable_area": row.saleable_area,
                "base_rate": row.base_rate,
                "floor_rise_amount": row.floor_rise_amount,
                "view_charge_amount": row.view_charge_amount,
            }
            unit = existing.get(row.number)
            found = extras.get(line)
            if found is not None:  # what a price sheet says beyond the app's columns
                for key in (
                    "corpus_fund",
                    "maintenance_deposit",
                    "is_mortgaged",
                    "is_corner",
                    "ready_to_move_in",
                    "allocation",
                ):
                    if getattr(found, key) is not None:
                        values[key] = getattr(found, key)
                if found.labels:
                    kept = list(unit.labels or []) if unit is not None else []
                    values["labels"] = list(dict.fromkeys([*kept, *found.labels]))[:20]
            if unit is None:
                created += 1
                if not dry_run:
                    self.session.add(
                        Unit(
                            organization_id=org,
                            project_id=project_id,
                            number=row.number,
                            inventory_number=next_inventory_number,
                            **values,
                        )
                    )
                next_inventory_number += 1
            elif unit.status in FROZEN:
                skipped.append(
                    ImportIssue(
                        row=line, message=f"{row.number} is {unit.status}; imports never change it"
                    )
                )
            elif all(getattr(unit, k) == v for k, v in values.items()):
                unchanged += 1
            else:
                updated += 1
                if not dry_run:
                    for k, v in values.items():
                        setattr(unit, k, v)
                    unit.version += 1
        errors.sort(key=lambda e: e.row)
        notes = [
            ImportIssue(row=0, message=f"{count} flat(s): {message}" if count > 1 else message)
            for message, count in said.items()
        ]
        return ImportReport(
            kind="units", dry_run=dry_run, ok=not errors, created=created, updated=updated,
            unchanged=unchanged, skipped=skipped, errors=errors, notes=notes,
        )  # fmt: skip

    async def _create_missing(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        rows: list[Any],
        towers: dict[str, Any],
        types: dict[str, Any],
        said: Counter[str],
        dry_run: bool,
    ) -> None:
        """Towers (as tall as their highest floor in the file) and unit types the project lacks.
        A dry run only says what it would create."""
        floors: dict[str, int] = {}
        for _, row in rows:
            if row.tower not in towers:
                floors[row.tower] = max(floors.get(row.tower, 0), row.floor, 1)
        for name, height in floors.items():
            said[f"tower '{name}' is created with {height} floors"] += 1
            tower = Tower(organization_id=org, project_id=project_id, name=name, floors=height)
            if not dry_run:
                self.session.add(tower)
            towers[name] = tower
        for name in dict.fromkeys(row.unit_type for _, row in rows if row.unit_type not in types):
            said[f"unit type '{name}' is created"] += 1
            utype = UnitType(organization_id=org, project_id=project_id, name=name)
            if not dry_run:
                self.session.add(utype)
            types[name] = utype
        if not dry_run and (floors or types):
            await self.session.flush()

    async def _plan_parking(
        self, org: uuid.UUID, project_id: uuid.UUID, raw: bytes, dry_run: bool
    ) -> ImportReport:
        rows, errors = importer.check_rows(
            importer.parse_table(raw, importer.PARKING_REQUIRED), importer.ParkingRow
        )
        areas = {a.name: a for a in await self.repo.parking_areas(org, project_id)}
        existing = await self.repo.slots_by_key(org, [a.id for a in areas.values()])
        seen: dict[tuple[str, int], int] = {}
        created = updated = unchanged = 0
        skipped: list[ImportIssue] = []
        for line, row in rows:
            area = areas.get(row.area)
            if area is None:
                errors.append(
                    ImportIssue(row=line, message=f"area: unknown parking area '{row.area}'")
                )
                continue
            if (row.area, row.bay_number) in seen:
                first_row = seen[(row.area, row.bay_number)]
                errors.append(
                    ImportIssue(
                        row=line,
                        message=f"bay_number: repeated (first on row {first_row})",
                    )
                )
                continue
            seen[(row.area, row.bay_number)] = line
            slot = existing.get((area.id, row.bay_number))
            if slot is None:
                created += 1
                if not dry_run:
                    self.session.add(
                        ParkingSlot(
                            organization_id=org,
                            area_id=area.id,
                            bay_number=row.bay_number,
                            status=row.status,
                            sale_price=row.sale_price,
                        )
                    )
            elif slot.status == "allotted":
                skipped.append(
                    ImportIssue(row=line, message="the bay is allotted to a unit; free it first")
                )
            elif slot.status == row.status and slot.sale_price == row.sale_price:
                unchanged += 1
            else:
                updated += 1
                if not dry_run:
                    slot.status, slot.sale_price = row.status, row.sale_price
                    slot.version += 1
        errors.sort(key=lambda e: e.row)
        return ImportReport(
            kind="parking", dry_run=dry_run, ok=not errors, created=created, updated=updated,
            unchanged=unchanged, skipped=skipped, errors=errors,
        )  # fmt: skip


async def sweep_expired_holds(
    session: AsyncSession, *, batch: int = 500, max_batches: int = 200
) -> int:
    """Write the release that expired holds have already earned. For a scheduler, every few minutes.

    Runs outside any organization, so it needs a database role that sees every one (the owner role
    or a superuser), like the other operator commands. Bounded: ``batch * max_batches`` holds.
    """
    repo = InventoryRepository(session)
    total = 0
    for _ in range(max_batches):
        done = await repo.release_expired(limit=batch)
        await session.commit()
        total += done
        if done < batch:
            break
    return total
