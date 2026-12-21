"""Generate towers and all their flats in one go, for a project that has none yet.

One request is one transaction: either every tower and flat is created, or nothing is. The writes go
through the same repository and the same conflict messages as adding a tower or a flat by hand.
Every flat starts ``not_released`` (the database default for a new unit) with no floor rise or view
charge, and takes its areas and rate from its tower's entry. Facing is required by the unit table
and is not part of the request, so generated flats start as ``North``; edit a flat to change it.
"""

import uuid
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.inventory.models import BuildingFloor, ParkingArea, ParkingSlot, Tower
from app.modules.inventory.planning_models import InventoryBatch
from app.modules.inventory.repository import InventoryRepository
from app.modules.inventory.schemas import StructureGenerate, StructureGenerated
from app.modules.inventory.service import _conflict_from, parking_area_name

DEFAULT_FACING = "North"


def flat_number(tower: str, floor: int, position: int) -> str:
    """Tower A, floor 1, position 1 is ``A-0101``; floor 10, position 4 is ``A-1004``."""
    return f"{tower}-{floor:02d}{position:02d}"


class StructureGenerator:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = InventoryRepository(session)

    async def generate(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        data: StructureGenerate,
        client: ClientInfo,
    ) -> StructureGenerated:
        org = ctx.organization.id
        if not await self.repo.project_exists(org, project_id):
            raise NotFoundError("Project not found.")
        await self._check_request(org, project_id, data)

        towers: list[Tower] = []
        areas: list[ParkingArea] = []
        bays: list[ParkingSlot] = []
        rows: list[dict[str, Any]] = []
        floors: list[BuildingFloor] = []
        batch_id = uuid.uuid4() if data.batch else None
        inventory_number = await self.repo.next_inventory_number(org, project_id)
        for plan in data.towers:
            tower = Tower(
                id=uuid.uuid4(),
                organization_id=org,
                project_id=project_id,
                name=plan.name,
                floors=plan.floors,
                kind=plan.kind,
                parking_levels=plan.parking_levels,
            )
            towers.append(tower)
            floors.extend(
                BuildingFloor(
                    organization_id=org,
                    project_id=project_id,
                    tower_id=tower.id,
                    floor=f.floor,
                    name=f.name,
                    kind=f.kind,
                    notes=f.notes or None,
                )
                for f in plan.facilities
            )
            if plan.parking_levels:
                area = ParkingArea(
                    id=uuid.uuid4(),
                    organization_id=org,
                    project_id=project_id,
                    tower_id=tower.id,
                    name=parking_area_name(plan.name),
                )
                areas.append(area)
                bay = 0
                for level in range(1, plan.parking_levels + 1):
                    for _ in range(plan.bays_per_level):
                        bay += 1
                        bays.append(
                            ParkingSlot(
                                organization_id=org,
                                area_id=area.id,
                                bay_number=bay,
                                vehicle_type="car",
                                level_code=f"B{level}",
                                floor=-level,
                            )
                        )
            for floor in range(1, plan.floors + 1):
                for position, flat in enumerate(plan.flats_on(floor), start=1):
                    rows.append(
                        {
                            "id": uuid.uuid4(),
                            "organization_id": org,
                            "project_id": project_id,
                            "tower_id": tower.id,
                            "unit_type_id": flat.unit_type_id,
                            "number": flat_number(plan.name, floor, position),
                            "floor": floor,
                            "position": position,
                            "facing": DEFAULT_FACING,
                            "carpet_area": flat.carpet_area,
                            "saleable_area": flat.saleable_area,
                            "base_rate": flat.base_rate,
                            "floor_rise_amount": Decimal(0),
                            "view_charge_amount": Decimal(0),
                            "status": "not_released",
                            "inventory_number": inventory_number,
                            "generation_batch_id": batch_id,
                        }
                    )
                    inventory_number += 1
        batch: InventoryBatch | None = None
        if data.batch:
            batch_number = await self.session.scalar(
                select(func.max(InventoryBatch.number)).where(
                    InventoryBatch.organization_id == org,
                    InventoryBatch.project_id == project_id,
                )
            )
            batch = InventoryBatch(
                id=cast(uuid.UUID, batch_id),
                organization_id=org,
                project_id=project_id,
                number=(batch_number or 0) + 1,
                scope_label=data.batch.scope_label,
                tower_ids=[tower.id for tower in towers],
                floor_from=1,
                floor_to=max((tower.floors for tower in towers), default=0) or None,
                source_baseline=data.batch.source_baseline,
                configuration_version=data.batch.configuration_version,
                baseline_version=data.batch.baseline_version,
                unit_count=len(rows),
                status="draft",
            )
        try:
            if batch:
                await self.repo.add_all([batch])
            await self.repo.add_all(towers)
            await self.repo.add_all(areas)
            await self.repo.add_all(floors)
            await self.repo.add_all(bays)
            await self.repo.add_units(rows)
            await record_audit(
                self.session,
                ctx,
                client,
                category="Inventory",
                action="Generated towers and flats",
                detail=_describe(data, len(rows)),
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise _conflict_from(exc) from exc
        return StructureGenerated(
            towers=len(towers),
            flats=len(rows),
            parking_bays=len(bays),
            batch_id=batch_id,
        )

    async def _check_request(
        self, org: uuid.UUID, project_id: uuid.UUID, data: StructureGenerate
    ) -> None:
        names: set[str] = set()
        for plan in data.towers:
            if plan.name in names:
                raise ConflictError(f"Tower {plan.name} appears more than once in this request.")
            names.add(plan.name)
        for existing in await self.repo.towers(org, project_id):
            if existing.name in names:
                raise ConflictError(f"Tower {existing.name} already exists in this project.")

        type_ids = dict.fromkeys(
            flat.unit_type_id
            for plan in data.towers
            for floor in range(1, plan.floors + 1)
            for flat in plan.flats_on(floor)
        )
        for type_id in type_ids:
            if await self.repo.get_unit_type(org, project_id, type_id) is None:
                raise UnprocessableError(
                    "Unknown unit type: it is not a unit type of this project."
                )

        numbers = [
            flat_number(plan.name, floor, position)
            for plan in data.towers
            for floor in range(1, plan.floors + 1)
            for position in range(1, len(plan.flats_on(floor)) + 1)
        ]
        taken = await self.repo.units_by_number(org, project_id, numbers)
        if taken:
            first = min(taken)
            raise ConflictError(f"A flat numbered {first} already exists in this project.")


def _describe(data: StructureGenerate, flats: int) -> str:
    towers = ", ".join(
        f"{t.name} ({t.floors} x {t.flats_per_floor})"
        if t.flats_per_floor
        else f"{t.name} ({t.kind}, {t.floors} floors, {t.flat_count} flats)"
        for t in data.towers
    )
    return f"{len(data.towers)} towers, {flats} flats: {towers}"
