"""HTTP only: parameters in, schemas out. The rules live in the service.

Everything is under ``/api/v1/projects/{project_id}`` and scoped to the caller's
organization; another organization's ids return 404. Each endpoint keeps its own schema,
permission and limit.
"""

import csv
import io
import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response, status
from fastapi.responses import JSONResponse, StreamingResponse

from app.api.deps import SessionDep
from app.core.errors import AppError, ErrorResponse
from app.core.pagination import MAX_LIMIT, Page, PageQuery
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    SettingsDep,
    require_any_permission,
    require_module_permission,
)
from app.modules.inventory.generator import StructureGenerator
from app.modules.inventory.importer import MAX_BYTES
from app.modules.inventory.milestones import router as milestones_router
from app.modules.inventory.repository import UnitFilters
from app.modules.inventory.schemas import (
    BulkLabels,
    BulkLabelsResult,
    Facing,
    FloorFacilityOut,
    FloorFacilitySet,
    FloorPlanOut,
    ImportReport,
    LevelLayout,
    ParkingAreaCreate,
    ParkingAreaOut,
    ParkingAreaUpdate,
    ParkingBaysAdd,
    ParkingBaysAdded,
    ParkingOptionOut,
    ParkingPriceCreate,
    ParkingPriceOut,
    ParkingPriceUpdate,
    ParkingSlotCreate,
    ParkingSlotDetails,
    ParkingSlotOut,
    ParkingSlotUpdate,
    SiteLayoutSet,
    StatsOut,
    StructureGenerate,
    StructureGenerated,
    StructureOut,
    TowerCreate,
    TowerOut,
    TowerParkingOut,
    TowerParkingSet,
    TowerUpdate,
    TransitionRequest,
    TransitionResult,
    UnitCreate,
    UnitDetail,
    UnitDetailsUpdate,
    UnitFull,
    UnitGrid,
    UnitStatus,
    UnitTypeCreate,
    UnitTypeOut,
    UnitTypeUpdate,
    UnitUpdate,
)
from app.modules.inventory.service import InventoryService

GRID_MAX_LIMIT = 1000


def _csv(rows: list[list[Any]]) -> Iterator[str]:
    """The export as CSV text. A cell a spreadsheet could read as a formula gets a leading quote."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(EXPORT_HEADER)
    for row in rows:
        writer.writerow(
            [
                "'" + str(c) if isinstance(c, str) and c.startswith(("=", "+", "-", "@")) else c
                for c in row
            ]
        )
    yield buffer.getvalue()


EXPORT_HEADER = [
    "Flat no",
    "Tower",
    "Floor",
    "Type",
    "Facing",
    "Total area (sq ft)",
    "Status",
    "Labels",
    "Mortgaged",
    "Corner",
    "Ready to move in",
    "Corpus fund",
    "Maintenance deposit",
    "North",
    "South",
    "East",
    "West",
    "Associate",
]


class UnsupportedMediaTypeError(AppError):
    status_code = 415
    code = "unsupported_media_type"
    message = "Send the file as text/csv."


class PayloadTooLargeError(AppError):
    status_code = 413
    code = "payload_too_large"
    message = "The file is too large."


router = APIRouter(
    prefix="/projects/{project_id}",
    tags=["inventory"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}
Reader = require_module_permission("crm", "inventory:view")
LevelCode = Annotated[str, Path(pattern=r"^B[0-9]{1,2}$")]
Manager = require_module_permission("crm", "inventory:manage")
Mover = require_any_permission("inventory:open", "inventory:hold", "inventory:manage")


def get_service(session: SessionDep, settings: SettingsDep) -> InventoryService:
    return InventoryService(
        session,
        hold_hours=settings.inventory_hold_hours,
        max_holds=settings.inventory_max_active_holds_per_user,
    )


ServiceDep = Annotated[InventoryService, Depends(get_service)]


def unit_filters(
    tower_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    unit_type_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    facing: Annotated[list[Facing] | None, Query()] = None,
    status: Annotated[list[UnitStatus] | None, Query()] = None,
    floor_min: Annotated[int | None, Query(ge=0, le=200)] = None,
    floor_max: Annotated[int | None, Query(ge=0, le=200)] = None,
    price_min: Annotated[Decimal | None, Query(ge=0)] = None,
    price_max: Annotated[Decimal | None, Query(ge=0)] = None,
    q: Annotated[str | None, Query(max_length=30)] = None,
    floor: Annotated[list[int] | None, Query()] = None,
    area_min: Annotated[Decimal | None, Query(ge=0)] = None,
    area_max: Annotated[Decimal | None, Query(ge=0)] = None,
    label: Annotated[list[str] | None, Query()] = None,
    mortgaged: Annotated[bool | None, Query()] = None,
) -> UnitFilters:
    return UnitFilters(
        tower_id=tuple(tower_id or ()),
        unit_type_id=tuple(unit_type_id or ()),
        facing=tuple(facing or ()),
        status=tuple(status or ()),
        floor_min=floor_min,
        floor_max=floor_max,
        price_min=price_min,
        price_max=price_max,
        q=(q or "").strip() or None,
        floor=tuple(floor or ()),
        area_min=area_min,
        area_max=area_max,
        label=tuple(label or ()),
        mortgaged=mortgaged,
    )


FiltersDep = Annotated[UnitFilters, Depends(unit_filters)]


# --- reads (inventory:view) -------------------------------------------------------------------


@router.get("/structure", response_model=StructureOut, dependencies=[Reader])
async def get_structure(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    response: Response,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Any:
    """Towers, unit types and parking areas in one small response, with an ETag (304 if same)."""
    structure, etag = await service.structure(auth, project_id)
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if if_none_match is not None and etag in {t.strip() for t in if_none_match.split(",")}:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    response.headers.update(headers)
    return structure


@router.get("/units", response_model=Page[UnitFull], dependencies=[Reader])
async def list_units(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    filters: FiltersDep,
    view: Literal["full", "grid"] = "full",
    limit: Annotated[int, Query(ge=1, le=GRID_MAX_LIMIT)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Any:
    """The list, the elevation grid and the price list. ``view=grid`` returns only the compact
    fields the grid needs, and allows up to 1000 units, so one tower is one request."""
    full = view == "full"
    if full and limit > MAX_LIMIT:
        return _too_many(limit)
    rows, total = await service.list_units(
        auth, project_id, filters, full=full, limit=limit, offset=offset
    )
    model = UnitFull if full else UnitGrid
    page = Page[Any](
        items=[model.model_validate(dict(r._mapping)).model_dump(mode="json") for r in rows],
        total=total,
        limit=limit,
        offset=offset,
    )
    return JSONResponse(page.model_dump(mode="json"))


def _too_many(limit: int) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "validation_error",
                "message": f"limit {limit} needs view=grid (the list allows {MAX_LIMIT}).",
                "details": [{"field": "query.limit", "message": f"Use at most {MAX_LIMIT}."}],
                "request_id": None,
            }
        },
    )


@router.get("/units/stats", response_model=StatsOut, dependencies=[Reader])
async def unit_stats(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    filters: FiltersDep,
    group_by: Literal["status", "tower", "unit_type"] = "status",
) -> StatsOut:
    """Counts, from one grouped query. Takes the same filters as the list."""
    return await service.stats(auth, project_id, filters, group_by)


@router.get("/units/export", dependencies=[Reader], response_class=StreamingResponse)
async def export_units(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
    filters: FiltersDep,
) -> StreamingResponse:
    """The inventory list as a CSV: its filters and columns, at most 50,000 flats, audited."""
    rows = await service.export_units(auth, project_id, filters, client)
    return StreamingResponse(
        _csv(rows),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="inventory.csv"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/units/{unit_id}", response_model=UnitDetail, dependencies=[Reader])
async def get_unit(
    project_id: uuid.UUID,
    unit_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    include: Annotated[Literal["history"] | None, Query()] = None,
) -> UnitDetail:
    """Price breakup, parking bays, the live hold and (with ``include=history``) status changes."""
    return await service.unit_detail(auth, project_id, unit_id, history=include == "history")


@router.get(
    "/units/{unit_id}/parking-options",
    response_model=list[ParkingOptionOut],
    dependencies=[Reader],
)
async def get_parking_options(
    project_id: uuid.UUID, unit_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> list[ParkingOptionOut]:
    """The parking packages this flat can be booked with, and which have free bays now."""
    return await service.parking_options(auth, project_id, unit_id)


@router.get("/units/{unit_id}/floor-plan", response_model=FloorPlanOut, dependencies=[Reader])
async def get_floor_plan(
    project_id: uuid.UUID, unit_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> FloorPlanOut:
    """The flat's rooms and their areas, from the floor plan parameter file."""
    return await service.floor_plan(auth, project_id, unit_id)


@router.get("/parking-slots", response_model=Page[ParkingSlotOut], dependencies=[Reader])
async def list_parking_slots(
    project_id: uuid.UUID,
    page: PageQuery,
    service: ServiceDep,
    auth: CurrentAuth,
    area_id: uuid.UUID | None = None,
    slot_status: Annotated[
        Literal["free", "allotted", "separate_sale"] | None, Query(alias="status")
    ] = None,
    unit_id: uuid.UUID | None = None,
    vehicle_type: Annotated[Literal["car", "bike"] | None, Query()] = None,
    floor: Annotated[list[int] | None, Query()] = None,
) -> Page[ParkingSlotOut]:
    items, total = await service.list_slots(
        auth,
        project_id,
        area_id=area_id,
        status=slot_status,
        unit_id=unit_id,
        limit=page.limit,
        offset=page.offset,
        vehicle_type=vehicle_type,
        floors=tuple(floor or ()),
    )
    return Page[ParkingSlotOut](items=items, total=total, limit=page.limit, offset=page.offset)


# --- the only way to change a status (open, hold back, hold, release, extend) -------------------


@router.post(
    "/units/transitions", response_model=TransitionResult, dependencies=[Mover], responses=CONFLICT
)
async def transition_units(
    project_id: uuid.UUID,
    data: TransitionRequest,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> TransitionResult:
    """One unit or many, by ids or by the list's filters, through the same code. A single unit that
    cannot move is a 409; a bulk call reports what changed and what was skipped, and why."""
    return await service.transition(auth, project_id, data, client)


# --- unit data (inventory:manage). Never touches status. ---------------------------------------


@router.post(
    "/units",
    response_model=UnitDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def create_unit(
    project_id: uuid.UUID,
    data: UnitCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> UnitDetail:
    return await service.create_unit(auth, project_id, data, client)


@router.patch(
    "/units/{unit_id}", response_model=UnitDetail, dependencies=[Manager], responses=CONFLICT
)
async def update_unit(
    project_id: uuid.UUID,
    unit_id: uuid.UUID,
    data: UnitUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> UnitDetail:
    """Send the ``version`` you read; a stale one is a 409. Booked units are frozen."""
    return await service.update_unit(auth, project_id, unit_id, data, client)


@router.patch("/units/{unit_id}/details", response_model=UnitDetail, dependencies=[Manager])
async def update_unit_details(
    project_id: uuid.UUID,
    unit_id: uuid.UUID,
    data: UnitDetailsUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> UnitDetail:
    """Labels, mortgaged / corner / ready to move in, deposits, side dimensions and the associate.
    Allowed on a booked flat: none of it prices the flat."""
    return await service.update_details(auth, project_id, unit_id, data, client)


@router.post("/units/bulk-labels", response_model=BulkLabelsResult, dependencies=[Manager])
async def bulk_labels(
    project_id: uuid.UUID,
    data: BulkLabels,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> BulkLabelsResult:
    """Add and remove labels on many flats at once (the list's Bulk actions)."""
    return await service.bulk_labels(auth, project_id, data, client)


@router.delete(
    "/units/{unit_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def delete_unit(
    project_id: uuid.UUID,
    unit_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    await service.delete_unit(auth, project_id, unit_id, client)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- structure ---------------------------------------------------------------------------------


@router.post(
    "/towers", response_model=TowerOut, status_code=201, dependencies=[Manager], responses=CONFLICT
)
async def create_tower(
    project_id: uuid.UUID,
    data: TowerCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> TowerOut:
    return await service.create_tower(auth, project_id, data, client)


@router.put("/towers/layout", response_model=list[TowerOut], dependencies=[Manager])
async def set_site_layout(
    project_id: uuid.UUID,
    data: SiteLayoutSet,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> list[TowerOut]:
    """Where the buildings stand on the site plan, saved together."""
    return await service.set_site_layout(auth, project_id, data, client)


@router.put(
    "/towers/{tower_id}/parking",
    response_model=TowerParkingOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def set_tower_parking(
    project_id: uuid.UUID,
    tower_id: uuid.UUID,
    data: TowerParkingSet,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> TowerParkingOut:
    return await service.set_tower_parking(auth, project_id, tower_id, data, client)


@router.patch(
    "/towers/{tower_id}", response_model=TowerOut, dependencies=[Manager], responses=CONFLICT
)
async def update_tower(
    project_id: uuid.UUID,
    tower_id: uuid.UUID,
    data: TowerUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> TowerOut:
    return await service.update_tower(auth, project_id, tower_id, data, client)


@router.post(
    "/structure/generate",
    response_model=StructureGenerated,
    response_model_exclude_defaults=True,  # parking_bays appears only when bays were created
    status_code=201,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def generate_structure(
    project_id: uuid.UUID,
    data: StructureGenerate,
    session: SessionDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> StructureGenerated:
    """Towers and all their flats (``A-0101``...) in one transaction: all of it or nothing."""
    return await StructureGenerator(session).generate(auth, project_id, data, client)


@router.post(
    "/unit-types",
    response_model=UnitTypeOut,
    status_code=201,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def create_unit_type(
    project_id: uuid.UUID,
    data: UnitTypeCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> UnitTypeOut:
    return await service.create_unit_type(auth, project_id, data, client)


@router.patch(
    "/unit-types/{type_id}", response_model=UnitTypeOut, dependencies=[Manager], responses=CONFLICT
)
async def update_unit_type(
    project_id: uuid.UUID,
    type_id: uuid.UUID,
    data: UnitTypeUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> UnitTypeOut:
    return await service.update_unit_type(auth, project_id, type_id, data, client)


@router.post(
    "/parking-areas",
    response_model=ParkingAreaOut,
    status_code=201,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def create_parking_area(
    project_id: uuid.UUID,
    data: ParkingAreaCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ParkingAreaOut:
    return await service.create_parking_area(auth, project_id, data, client)


@router.patch(
    "/parking-areas/{area_id}",
    response_model=ParkingAreaOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def update_parking_area(
    project_id: uuid.UUID,
    area_id: uuid.UUID,
    data: ParkingAreaUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ParkingAreaOut:
    return await service.update_parking_area(auth, project_id, area_id, data, client)


@router.put(
    "/towers/{tower_id}/floors/{floor}",
    response_model=FloorFacilityOut,
    dependencies=[Manager],
)
async def set_floor_facility(
    project_id: uuid.UUID,
    tower_id: uuid.UUID,
    floor: Annotated[int, Path(ge=1, le=100)],
    data: FloorFacilitySet,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> FloorFacilityOut:
    """Say what a floor of a clubhouse or other building is (swimming pool, gym ...)."""
    return await service.set_floor_facility(auth, project_id, tower_id, floor, data, client)


@router.delete(
    "/towers/{tower_id}/floors/{floor}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Manager],
)
async def clear_floor_facility(
    project_id: uuid.UUID,
    tower_id: uuid.UUID,
    floor: Annotated[int, Path(ge=1, le=100)],
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    await service.clear_floor_facility(auth, project_id, tower_id, floor, client)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put(
    "/parking-areas/{area_id}/levels/{level_code}/layout",
    response_model=ParkingAreaOut,
    dependencies=[Manager],
)
async def set_parking_level_layout(
    project_id: uuid.UUID,
    area_id: uuid.UUID,
    level_code: LevelCode,
    data: LevelLayout,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ParkingAreaOut:
    """How one basement level is drawn: bays per row and where the driveway runs."""
    return await service.set_level_layout(auth, project_id, area_id, level_code, data, client)


@router.post(
    "/parking-areas/{area_id}/levels/{level_code}/bays",
    response_model=ParkingBaysAdded,
    status_code=201,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def add_parking_level_bays(
    project_id: uuid.UUID,
    area_id: uuid.UUID,
    level_code: LevelCode,
    data: ParkingBaysAdd,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ParkingBaysAdded:
    """Add free bays at the end of one basement level."""
    return await service.add_level_bays(auth, project_id, area_id, level_code, data, client)


@router.post(
    "/parking-prices",
    response_model=ParkingPriceOut,
    status_code=201,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def create_parking_price(
    project_id: uuid.UUID,
    data: ParkingPriceCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ParkingPriceOut:
    return await service.create_parking_price(auth, project_id, data, client)


@router.patch(
    "/parking-prices/{option_id}",
    response_model=ParkingPriceOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def update_parking_price(
    project_id: uuid.UUID,
    option_id: uuid.UUID,
    data: ParkingPriceUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ParkingPriceOut:
    return await service.update_parking_price(auth, project_id, option_id, data, client)


@router.delete(
    "/parking-prices/{option_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Manager],
)
async def delete_parking_price(
    project_id: uuid.UUID,
    option_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    await service.delete_parking_price(auth, project_id, option_id, client)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/parking-slots",
    response_model=ParkingSlotOut,
    status_code=201,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def create_parking_slot(
    project_id: uuid.UUID,
    data: ParkingSlotCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ParkingSlotOut:
    return await service.create_slot(auth, project_id, data, client)


@router.patch(
    "/parking-slots/{slot_id}",
    response_model=ParkingSlotOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def update_parking_slot(
    project_id: uuid.UUID,
    slot_id: uuid.UUID,
    data: ParkingSlotUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ParkingSlotOut:
    """Allot (``status: allotted`` and a ``unit_id``), free, or offer a bay for sale."""
    return await service.update_slot(auth, project_id, slot_id, data, client)


@router.patch(
    "/parking-slots/{slot_id}/details",
    response_model=ParkingSlotOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def update_parking_slot_details(
    project_id: uuid.UUID,
    slot_id: uuid.UUID,
    data: ParkingSlotDetails,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ParkingSlotOut:
    """Change a bay's vehicle (car or bike) and size."""
    return await service.update_slot_details(auth, project_id, slot_id, data, client)


@router.delete(
    "/parking-slots/{slot_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def delete_parking_slot(
    project_id: uuid.UUID,
    slot_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    """Remove a free bay. Allotted or separate-sale bays must be freed first."""
    await service.delete_slot(auth, project_id, slot_id, client)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- import ------------------------------------------------------------------------------------


@router.post("/inventory/import", response_model=ImportReport, dependencies=[Manager])
async def import_inventory(
    project_id: uuid.UUID,
    request: Request,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
    kind: Literal["units", "parking"] = "units",
    dry_run: bool = True,
    default_base_rate: Annotated[Decimal | None, Query(ge=0, le=10_000_000)] = None,
    create_missing: bool = False,
) -> ImportReport:
    """Send a CSV or an Excel (.xlsx) file as the request body. ``dry_run=true`` (the default)
    checks every row and writes nothing; ``dry_run=false`` imports all of it or none of it.
    A price sheet (the client's own columns, per sq ft) is read too: ``default_base_rate`` is
    the basic price per sq ft where its column is empty, and ``create_missing`` creates the
    towers and unit types the project does not have yet."""
    if (request.headers.get("content-type") or "").split(";")[0].strip().lower() not in {
        "text/csv",
        "application/csv",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }:
        raise UnsupportedMediaTypeError
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BYTES:
        raise PayloadTooLargeError
    body = bytearray()
    async for chunk in request.stream():  # streamed, and stopped as soon as it is too big
        body.extend(chunk)
        if len(body) > MAX_BYTES:
            raise PayloadTooLargeError
    return await service.import_csv(
        auth,
        project_id,
        kind=kind,
        raw=bytes(body),
        dry_run=dry_run,
        client=client,
        default_base_rate=default_base_rate,
        create_missing=create_missing,
    )


# Construction milestones: their own module, served under the same project path.
router.include_router(milestones_router)


@router.get("/price-configs", dependencies=[Reader])
async def list_price_configs(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> list[dict[str, object]]:
    """List project/tower price configurations and components (E6 / S15)."""
    from sqlalchemy import text

    configs = (
        await service.session.execute(
            text(
                "SELECT id, tower_id, version, effective_from, is_active, "
                "base_rate_per_sqft, gst_percent "
                "FROM price_configurations "
                "WHERE organization_id = :oid AND project_id = :pid "
                "ORDER BY version DESC, created_at DESC"
            ),
            {"oid": auth.organization.id, "pid": project_id},
        )
    ).all()
    out: list[dict[str, object]] = []
    for c in configs:
        comps = (
            await service.session.execute(
                text(
                    "SELECT id, code, label, calc_type, condition, "
                    "rate_or_amount, taxable, sort_order "
                    "FROM price_components WHERE config_id = :cid ORDER BY sort_order, code"
                ),
                {"cid": c[0]},
            )
        ).all()
        out.append(
            {
                "id": str(c[0]),
                "tower_id": str(c[1]) if c[1] else None,
                "version": c[2],
                "effective_from": c[3].isoformat(),
                "is_active": c[4],
                "base_rate_per_sqft": str(c[5]),
                "gst_percent": str(c[6]),
                "components": [
                    {
                        "id": str(cp[0]),
                        "code": cp[1],
                        "label": cp[2],
                        "calc_type": cp[3],
                        "condition": cp[4],
                        "rate_or_amount": str(cp[5]),
                        "taxable": cp[6],
                        "sort_order": cp[7],
                    }
                    for cp in comps
                ],
            }
        )
    return out


@router.post("/price-configs", status_code=status.HTTP_201_CREATED, dependencies=[Manager])
async def create_price_config(
    project_id: uuid.UUID,
    body: dict[str, Any],
    service: ServiceDep,
    auth: CurrentAuth,
) -> dict[str, object]:
    """Create a new versioned project/tower price configuration (E6 / S15)."""
    import json

    from sqlalchemy import text

    cfg_id = uuid.uuid4()
    base_rate = Decimal(str(body.get("base_rate_per_sqft") or 6500))
    gst = Decimal(str(body.get("gst_percent") or 5))
    await service.session.execute(
        text(
            "INSERT INTO price_configurations "
            "(id, organization_id, project_id, tower_id, version, base_rate_per_sqft, gst_percent) "
            "VALUES (:id, :oid, :pid, :tid, :ver, :br, :gst)"
        ),
        {
            "id": cfg_id,
            "oid": auth.organization.id,
            "pid": project_id,
            "tid": body.get("tower_id"),
            "ver": int(body.get("version") or 1),
            "br": base_rate,
            "gst": gst,
        },
    )
    for idx, comp in enumerate(body.get("components") or []):
        await service.session.execute(
            text(
                "INSERT INTO price_components "
                "(id, config_id, code, label, calc_type, condition, "
                "rate_or_amount, taxable, sort_order) "
                "VALUES (:id, :cid, :code, :label, :ct, CAST(:cond AS jsonb), :amt, :tax, :so)"
            ),
            {
                "id": uuid.uuid4(),
                "cid": cfg_id,
                "code": str(comp.get("code") or f"C{idx + 1}")[:40],
                "label": str(comp.get("label") or "Charge")[:120],
                "ct": str(comp.get("calc_type") or "flat")[:30],
                "cond": json.dumps(comp.get("condition") or {}),
                "amt": Decimal(str(comp.get("rate_or_amount") or 0)),
                "tax": bool(comp.get("taxable", True)),
                "so": idx,
            },
        )
    await service.session.commit()
    return {"id": str(cfg_id), "base_rate_per_sqft": str(base_rate), "gst_percent": str(gst)}
