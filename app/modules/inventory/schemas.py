"""Request and response models for the inventory API.

Money and areas are ``Decimal`` and serialise as JSON strings, so JavaScript never rounds them.
Inputs forbid unknown fields: ``status`` and ``organization_id`` cannot be sent by a client.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, ClassVar, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Facing = Literal[
    "North", "South", "East", "West", "North-East", "North-West", "South-East", "South-West"
]
UnitStatus = Literal["not_released", "open", "hold", "booked", "registered"]
ParkingStatus = Literal["free", "allotted", "separate_sale"]
Name40 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
Name60 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
Number = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Area = Annotated[Decimal, Field(gt=0, max_digits=10, decimal_places=2)]
Money = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _needs_a_change(model: BaseModel, ignore: set[str]) -> None:
    if not (model.model_fields_set - ignore):
        raise ValueError("Provide at least one field to change")
    for name in model.model_fields_set - ignore:
        if getattr(model, name) is None and name not in model.nullable_fields:  # type: ignore[attr-defined]
            raise ValueError(f"{name} cannot be null")


# --- structure -------------------------------------------------------------------------------


class TowerCreate(Strict):
    name: Name40
    floors: Annotated[int, Field(ge=1, le=200)]
    sort_order: Annotated[int, Field(ge=0, le=1000)] = 0


class TowerUpdate(Strict):
    nullable_fields: ClassVar[frozenset[str]] = frozenset()
    name: Name40 | None = None
    floors: Annotated[int, Field(ge=1, le=200)] | None = None
    sort_order: Annotated[int, Field(ge=0, le=1000)] | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        _needs_a_change(self, set())
        return self


class UnitTypeCreate(Strict):
    name: Name60
    bedrooms: Annotated[int, Field(ge=0, le=20)] | None = None
    sort_order: Annotated[int, Field(ge=0, le=1000)] = 0


class UnitTypeUpdate(Strict):
    nullable_fields: ClassVar[frozenset[str]] = frozenset({"bedrooms"})
    name: Name60 | None = None
    bedrooms: Annotated[int, Field(ge=0, le=20)] | None = None
    sort_order: Annotated[int, Field(ge=0, le=1000)] | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        _needs_a_change(self, set())
        return self


class ParkingAreaCreate(Strict):
    name: Name60
    sort_order: Annotated[int, Field(ge=0, le=1000)] = 0


class ParkingAreaUpdate(Strict):
    nullable_fields: ClassVar[frozenset[str]] = frozenset()
    name: Name60 | None = None
    sort_order: Annotated[int, Field(ge=0, le=1000)] | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        _needs_a_change(self, set())
        return self


class TowerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    name: str
    floors: int
    sort_order: int


class UnitTypeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    name: str
    bedrooms: int | None
    sort_order: int


class ParkingAreaOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    name: str
    sort_order: int


class StructureOut(BaseModel):
    towers: list[TowerOut]
    unit_types: list[UnitTypeOut]
    parking_areas: list[ParkingAreaOut]


# --- generate towers and flats -----------------------------------------------------------------

MAX_GENERATED_TOWERS = 20
MAX_GENERATED_FLATS = 3000
# A flat number is "<tower>-<floor 2+ digits><position 2 digits>" and must fit the 30 characters of
# units.number: a 24 character tower name leaves room for floor 100 and position 20.
GeneratedTowerName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=24)
]


class TowerPlan(Strict):
    """One tower and the flats on each of its floors (every floor has the same number)."""

    name: GeneratedTowerName
    floors: Annotated[int, Field(ge=1, le=100)]
    flats_per_floor: Annotated[int, Field(ge=1, le=20)]
    unit_type_id: uuid.UUID
    carpet_area: Area
    saleable_area: Area
    base_rate: Money

    @model_validator(mode="after")
    def _saleable_covers_carpet(self) -> Self:
        if self.saleable_area < self.carpet_area:
            raise ValueError("saleable_area cannot be smaller than carpet_area")
        return self


class StructureGenerate(Strict):
    towers: Annotated[list[TowerPlan], Field(min_length=1, max_length=MAX_GENERATED_TOWERS)]

    @model_validator(mode="after")
    def _not_too_many_flats(self) -> Self:
        total = sum(t.floors * t.flats_per_floor for t in self.towers)
        if total > MAX_GENERATED_FLATS:
            raise ValueError(
                f"At most {MAX_GENERATED_FLATS} flats can be generated in one request "
                f"(this one would create {total})."
            )
        return self


class StructureGenerated(BaseModel):
    towers: int
    flats: int


# --- units -----------------------------------------------------------------------------------


class UnitCreate(Strict):
    tower_id: uuid.UUID
    unit_type_id: uuid.UUID
    number: Number
    floor: Annotated[int, Field(ge=0, le=200)]
    position: Annotated[int, Field(ge=1, le=100)]
    facing: Facing
    view_label: Name40 | None = None
    carpet_area: Area
    saleable_area: Area
    base_rate: Money
    floor_rise_amount: Money = Decimal(0)
    view_charge_amount: Money = Decimal(0)

    @model_validator(mode="after")
    def _saleable_covers_carpet(self) -> Self:
        if self.saleable_area < self.carpet_area:
            raise ValueError("saleable_area cannot be smaller than carpet_area")
        return self


class UnitUpdate(Strict):
    """A partial edit. ``version`` is the one the client read; a stale one is a 409."""

    nullable_fields: ClassVar[frozenset[str]] = frozenset({"view_label", "additional_price_reason"})
    version: Annotated[int, Field(ge=1)]
    tower_id: uuid.UUID | None = None
    unit_type_id: uuid.UUID | None = None
    number: Number | None = None
    floor: Annotated[int, Field(ge=0, le=200)] | None = None
    position: Annotated[int, Field(ge=1, le=100)] | None = None
    facing: Facing | None = None
    view_label: Name40 | None = None
    carpet_area: Area | None = None
    saleable_area: Area | None = None
    base_rate: Money | None = None
    floor_rise_amount: Money | None = None
    view_charge_amount: Money | None = None
    additional_price_amount: Money | None = None
    additional_price_reason: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None
    ) = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        _needs_a_change(self, {"version"})
        if (
            self.carpet_area is not None
            and self.saleable_area is not None
            and self.saleable_area < self.carpet_area
        ):
            raise ValueError("saleable_area cannot be smaller than carpet_area")
        return self


Label = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40, pattern=r"^[^,]+$")
]
Side = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]


class UnitDetailsUpdate(Strict):
    """Facts and tags of a flat. They do not price it, so a booked flat can have them too. Send
    only what changes; ``null`` clears a dimension, a deposit or the associate."""

    nullable_fields: ClassVar[frozenset[str]] = frozenset(
        {
            "corpus_fund",
            "maintenance_deposit",
            "balcony_area",
            "walls_area",
            "common_area",
            "land_share",
            "allocation",
            "north",
            "south",
            "east",
            "west",
            "associate_id",
        }
    )
    labels: Annotated[list[Label], Field(max_length=20)] | None = None
    is_mortgaged: bool | None = None
    is_corner: bool | None = None
    ready_to_move_in: bool | None = None
    corpus_fund: Money | None = None
    maintenance_deposit: Money | None = None
    # The Agreement of Sale's area statement (sq ft) and undivided land share (sq yds).
    balcony_area: Annotated[Decimal, Field(ge=0, max_digits=10, decimal_places=2)] | None = None
    walls_area: Annotated[Decimal, Field(ge=0, max_digits=10, decimal_places=2)] | None = None
    common_area: Annotated[Decimal, Field(ge=0, max_digits=10, decimal_places=2)] | None = None
    land_share: Annotated[Decimal, Field(ge=0, max_digits=10, decimal_places=2)] | None = None
    allocation: Literal["landowner", "developer"] | None = None  # whose share the flat is
    north: Side | None = None
    south: Side | None = None
    east: Side | None = None
    west: Side | None = None
    associate_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        _needs_a_change(self, set())
        for name in self.model_fields_set:
            if getattr(self, name) is None and name not in self.nullable_fields:
                raise ValueError(f"{name} cannot be null")
        if self.labels is not None and len(set(self.labels)) != len(self.labels):
            raise ValueError("labels must not repeat")
        return self


class BulkLabels(Strict):
    """Add and remove labels on many flats at once."""

    ids: Annotated[list[uuid.UUID], Field(min_length=1, max_length=1000)]
    add: Annotated[list[Label], Field(max_length=20)] = []
    remove: Annotated[list[Label], Field(max_length=20)] = []

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.add and not self.remove:
            raise ValueError("Send labels to add or to remove")
        if set(self.add) & set(self.remove):
            raise ValueError("A label cannot be both added and removed")
        return self


class BulkLabelsResult(BaseModel):
    changed: int


class UnitGrid(BaseModel):
    """What the elevation grid and the list need, and nothing more."""

    id: uuid.UUID
    number: str
    tower_id: uuid.UUID
    unit_type_id: uuid.UUID
    floor: int
    position: int
    facing: str
    status: UnitStatus
    saleable_area: Decimal
    price: Decimal


class UnitFull(UnitGrid):
    tower_name: str
    unit_type_name: str
    bedrooms: int | None  # the BHK of the unit type
    view_label: str | None
    carpet_area: Decimal
    base_rate: Decimal
    floor_rise_amount: Decimal
    view_charge_amount: Decimal
    additional_price_amount: Decimal = Decimal(0)
    additional_price_reason: str | None = None
    version: int
    # Facts and tags kept on the flat.
    labels: list[str]
    is_mortgaged: bool
    is_corner: bool
    ready_to_move_in: bool
    corpus_fund: Decimal | None
    maintenance_deposit: Decimal | None
    balcony_area: Decimal | None = None
    walls_area: Decimal | None = None
    common_area: Decimal | None = None
    land_share: Decimal | None = None
    allocation: str | None = None
    north: str | None
    south: str | None
    east: str | None
    west: str | None
    associate_id: uuid.UUID | None
    associate_name: str | None


class PriceBreakup(BaseModel):
    base: Decimal  # saleable area x base rate
    floor_rise: Decimal
    view_charge: Decimal
    additional_price: Decimal = Decimal(0)
    additional_price_reason: str | None = None
    total: Decimal


class HoldOut(BaseModel):
    id: uuid.UUID
    held_by_label: str
    note: str | None
    expires_at: datetime
    extended: bool


class HistoryOut(BaseModel):
    from_status: str
    to_status: str
    changed_by_label: str
    reason: str | None
    created_at: datetime


class ParkingSlotOut(BaseModel):
    id: uuid.UUID
    area_id: uuid.UUID
    area_name: str
    bay_number: int
    vehicle_type: Literal["car", "bike"]
    floor: int | None
    status: ParkingStatus
    unit_id: uuid.UUID | None
    unit_number: str | None
    sale_price: Decimal | None
    version: int


class UnitDetail(UnitFull):
    price_breakup: PriceBreakup
    parking_slots: list[ParkingSlotOut]
    hold: HoldOut | None
    history: list[HistoryOut] | None = None
    server_time: datetime


class FloorPlanRoom(BaseModel):
    name: str
    kind: str
    sqft: int


class FloorPlanOut(BaseModel):
    """The rooms of one flat, for the frontend to lay out and draw in 2D and 3D."""

    unit_id: uuid.UUID
    unit_number: str
    unit_type_name: str
    # "flat": the parameter file has an entry for this flat; "unit_type": its type's is used.
    source: Literal["flat", "unit_type"]
    carpet_area: Decimal
    total_sqft: int
    rooms: list[FloorPlanRoom]


class StatRow(BaseModel):
    key: str
    label: str
    count: int


class StatsOut(BaseModel):
    group_by: Literal["status", "tower", "unit_type"]
    total: int
    rows: list[StatRow]
    # The saleable area of the filtered flats, in square feet.
    saleable_area: Decimal = Decimal(0)


# --- transitions -----------------------------------------------------------------------------


class TransitionFilters(Strict):
    """The same filters as ``GET /units``: "open everything on floor 5" acts on what was shown."""

    tower_id: list[uuid.UUID] = Field(default_factory=list, max_length=50)
    unit_type_id: list[uuid.UUID] = Field(default_factory=list, max_length=50)
    facing: list[Facing] = Field(default_factory=list, max_length=8)
    status: list[UnitStatus] = Field(default_factory=list, max_length=5)
    floor_min: int | None = None
    floor_max: int | None = None
    price_min: Money | None = None
    price_max: Money | None = None
    q: Annotated[str, StringConstraints(strip_whitespace=True, max_length=30)] | None = None


class TransitionRequest(Strict):
    action: Literal["open", "hold_back", "hold", "release", "extend"]
    unit_ids: list[uuid.UUID] | None = Field(default=None, min_length=1, max_length=1000)
    filters: TransitionFilters | None = None
    note: Note | None = None

    @model_validator(mode="after")
    def _one_way_to_choose(self) -> Self:
        if (self.unit_ids is None) == (self.filters is None):
            raise ValueError("Give either unit_ids or filters, not both and not neither")
        return self


class ChangedUnit(BaseModel):
    id: uuid.UUID
    number: str


class SkippedUnit(BaseModel):
    id: uuid.UUID
    number: str | None
    reason: str


class TransitionResult(BaseModel):
    action: str
    changed: int
    skipped: int
    changed_units: list[ChangedUnit]
    skipped_units: list[SkippedUnit]


# --- parking ---------------------------------------------------------------------------------


class ParkingSlotCreate(Strict):
    area_id: uuid.UUID
    bay_number: Annotated[int, Field(ge=1, le=100000)]
    vehicle_type: Literal["car", "bike"] = "car"
    floor: Annotated[int, Field(ge=0, le=200)] | None = None
    status: Literal["free", "separate_sale"] = "free"
    sale_price: Money | None = None

    @model_validator(mode="after")
    def _price_only_for_sale(self) -> Self:
        if (self.status == "separate_sale") != (self.sale_price is not None):
            raise ValueError("sale_price is required for separate_sale, and only for it")
        return self


class ParkingSlotUpdate(Strict):
    """Allot a free bay (``status: allotted`` and a ``unit_id``), free it, or offer it for sale."""

    version: Annotated[int, Field(ge=1)]
    status: ParkingStatus
    unit_id: uuid.UUID | None = None
    sale_price: Money | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if (self.status == "allotted") != (self.unit_id is not None):
            raise ValueError("unit_id is required for allotted, and only for it")
        if (self.status == "separate_sale") != (self.sale_price is not None):
            raise ValueError("sale_price is required for separate_sale, and only for it")
        return self


# --- import ----------------------------------------------------------------------------------


class ImportIssue(BaseModel):
    row: int
    message: str


class ImportReport(BaseModel):
    kind: Literal["units", "parking"]
    dry_run: bool
    ok: bool
    created: int
    updated: int
    unchanged: int
    skipped: list[ImportIssue]
    errors: list[ImportIssue]
    # What the import worked out or will create, for a person to check (row 0: the whole file).
    notes: list[ImportIssue] = []
