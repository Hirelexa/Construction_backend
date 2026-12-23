"""Request and response models for the inventory API.

Money and areas are ``Decimal`` and serialise as JSON strings, so JavaScript never rounds them.
Inputs forbid unknown fields: ``status`` and ``organization_id`` cannot be sent by a client.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, ClassVar, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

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


ParkingLevels = Annotated[int, Field(ge=0, le=10)]
# The basement levels of a package, one per car: B1, B1+B2, B2+B2 ...
PackageCode = Annotated[
    str,
    BeforeValidator(lambda v: v.strip().upper() if isinstance(v, str) else v),
    StringConstraints(max_length=20, pattern=r"^B[0-9]{1,2}(\+B[0-9]{1,2}){0,3}$"),
]


BuildingKind = Literal["tower", "clubhouse", "other"]
StructuralSystem = Literal["rcc", "steel", "other"]
DesignStatus = Literal["draft", "approved"]
Phase = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
LiftConfiguration = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)
]
FloorCount = Annotated[int, Field(ge=0, le=200)]
Height = Annotated[Decimal, Field(gt=0, max_digits=6, decimal_places=2)]


class TowerCreate(Strict):
    name: Name40
    floors: Annotated[int, Field(ge=1, le=200)]
    kind: BuildingKind = "tower"
    parking_levels: ParkingLevels = 0
    sort_order: Annotated[int, Field(ge=0, le=1000)] = 0
    phase: Phase | None = None
    podium_levels: Annotated[int, Field(ge=0, le=20)] = 0
    commercial_floors: FloorCount = 0
    service_floors: Annotated[int, Field(ge=0, le=50)] = 0
    refuge_floors: Annotated[int, Field(ge=0, le=50)] = 0
    floor_height_m: Height | None = None
    building_height_m: Height | None = None
    structural_system: StructuralSystem | None = None
    lift_configuration: LiftConfiguration | None = None
    construction_sequence: Annotated[int, Field(ge=1, le=100)] | None = None
    design_status: DesignStatus = "draft"


class TowerUpdate(Strict):
    nullable_fields: ClassVar[frozenset[str]] = frozenset(
        {
            "phase",
            "floor_height_m",
            "building_height_m",
            "structural_system",
            "lift_configuration",
            "construction_sequence",
        }
    )
    name: Name40 | None = None
    floors: Annotated[int, Field(ge=1, le=200)] | None = None
    parking_levels: ParkingLevels | None = None
    sort_order: Annotated[int, Field(ge=0, le=1000)] | None = None
    phase: Phase | None = None
    podium_levels: Annotated[int, Field(ge=0, le=20)] | None = None
    commercial_floors: FloorCount | None = None
    service_floors: Annotated[int, Field(ge=0, le=50)] | None = None
    refuge_floors: Annotated[int, Field(ge=0, le=50)] | None = None
    floor_height_m: Height | None = None
    building_height_m: Height | None = None
    structural_system: StructuralSystem | None = None
    lift_configuration: LiftConfiguration | None = None
    construction_sequence: Annotated[int, Field(ge=1, le=100)] | None = None
    design_status: DesignStatus | None = None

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
    kind: str
    parking_levels: int
    sort_order: int
    phase: str | None
    podium_levels: int
    commercial_floors: int
    service_floors: int
    refuge_floors: int
    floor_height_m: Decimal | None
    building_height_m: Decimal | None
    structural_system: str | None
    lift_configuration: str | None
    construction_sequence: int | None
    design_status: str
    site_x_m: Decimal | None
    site_y_m: Decimal | None
    site_rotation: int


class TowerPlace(Strict):
    """Where one building stands on the site plan. No coordinates put it back to the automatic
    placement."""

    tower_id: uuid.UUID
    x_m: Annotated[Decimal, Field(ge=-2000, le=2000, max_digits=7, decimal_places=2)] | None = None
    y_m: Annotated[Decimal, Field(ge=-2000, le=2000, max_digits=7, decimal_places=2)] | None = None
    rotation: Literal[0, 90, 180, 270] = 0

    @model_validator(mode="after")
    def _both_or_neither(self) -> Self:
        if (self.x_m is None) != (self.y_m is None):
            raise ValueError("Give both coordinates of a building, or neither")
        return self


Metres = Annotated[Decimal, Field(ge=-2000, le=2000, max_digits=7, decimal_places=2)]


class RoadPlace(Strict):
    """One road of the site plan: a straight band from one point to another, across or down."""

    name: Name60
    x1_m: Metres
    y1_m: Metres
    x2_m: Metres
    y2_m: Metres
    width_m: Annotated[Decimal, Field(ge=2, le=50, max_digits=5, decimal_places=2)] = Decimal(6)

    @model_validator(mode="after")
    def _straight(self) -> Self:
        across, down = self.y1_m == self.y2_m, self.x1_m == self.x2_m
        if across == down:
            raise ValueError("A road runs straight across or straight down, and has a length")
        return self


class SiteRoadOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    name: str
    x1_m: Decimal
    y1_m: Decimal
    x2_m: Decimal
    y2_m: Decimal
    width_m: Decimal


ShapeKind = Literal["boundary", "amenity"]
ShapeCategory = Literal["park", "court", "pool", "play", "parking", "utility", "other"]
Corner = tuple[Metres, Metres]


def _crosses(a: Corner, b: Corner, c: Corner, d: Corner) -> bool:
    """Whether the segment a-b crosses the segment c-d (touching at a shared corner is fine)."""

    def side(p: Corner, q: Corner, r: Corner) -> int:
        cross = (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
        return (cross > 0) - (cross < 0)

    return side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0


class ShapePlace(Strict):
    """A shape drawn on the site plan: the boundary wall, or an amenity with the name it is given
    (\"Basketball court\") and the corners in order, in metres."""

    kind: ShapeKind
    category: ShapeCategory = "other"
    name: Name60
    points: Annotated[list[Corner], Field(min_length=3, max_length=60)]

    @model_validator(mode="after")
    def _a_real_shape(self) -> Self:
        cents = Decimal("0.01")
        self.points = [(x.quantize(cents), y.quantize(cents)) for x, y in self.points]
        pts = self.points
        n = len(pts)
        if any(pts[i] == pts[(i + 1) % n] for i in range(n)):
            raise ValueError("Two corners of a shape are in the same place")
        area = sum(
            pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1] for i in range(n)
        )
        if area == 0:
            raise ValueError("A shape needs an area")
        for i in range(n):
            for j in range(i + 1, n):
                if j == i + 1 or (i == 0 and j == n - 1):
                    continue
                if _crosses(pts[i], pts[(i + 1) % n], pts[j], pts[(j + 1) % n]):
                    raise ValueError("The sides of a shape cross each other")
        return self


class SiteShapeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    kind: str
    category: str
    name: str
    points: list[tuple[Decimal, Decimal]]


class SiteLayoutSet(Strict):
    """The site plan of the project: where its buildings stand and its roads, saved together.

    With no ``roads`` (or ``shapes``) these are left as they are; with a list, it becomes the roads
    (or the boundary and amenities) of the project.
    """

    towers: Annotated[list[TowerPlace], Field(min_length=1, max_length=200)]
    roads: Annotated[list[RoadPlace], Field(max_length=200)] | None = None
    # The wall round the project (at most one) and its amenities; None leaves them as they are.
    shapes: Annotated[list[ShapePlace], Field(max_length=200)] | None = None

    @model_validator(mode="after")
    def _once_each(self) -> Self:
        if self.shapes and sum(s.kind == "boundary" for s in self.shapes) > 1:
            raise ValueError("A project has one boundary")
        ids = [t.tower_id for t in self.towers]
        if len(set(ids)) != len(ids):
            raise ValueError("A building appears more than once")
        return self


class UnitTypeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    name: str
    bedrooms: int | None
    sort_order: int


class LevelLayout(Strict):
    """How one basement level is drawn: the bays fill rows of ``bays_per_row`` in bay-number
    order, with a driveway after every ``driveway_after`` rows (0 for none)."""

    bays_per_row: Annotated[int, Field(ge=1, le=50)]
    driveway_after: Annotated[int, Field(ge=0, le=50)] = 0


class ParkingAreaOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    name: str
    tower_id: uuid.UUID | None
    sort_order: int
    layout: dict[str, LevelLayout]


class ParkingPriceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    code: str
    price: Decimal
    sort_order: int


class ParkingLevelOut(BaseModel):
    """The bays on one basement level of a tower's parking, by status."""

    area_id: uuid.UUID
    tower_id: uuid.UUID | None
    level_code: str
    total: int
    free: int
    allotted: int
    separate_sale: int


FacilityKind = Literal[
    "swimming_pool", "gym", "party_hall", "indoor_games", "coworking", "kids_play", "other"
]
FacilityNotes = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]


class FloorFacilitySet(Strict):
    """What a floor of a clubhouse or other building is."""

    name: Name60
    kind: FacilityKind = "other"
    notes: FacilityNotes | None = None


class FloorFacilityIn(FloorFacilitySet):
    floor: Annotated[int, Field(ge=1, le=100)]


class FloorFacilityOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    tower_id: uuid.UUID
    floor: int
    name: str
    kind: str
    notes: str | None


class StructureOut(BaseModel):
    towers: list[TowerOut]
    unit_types: list[UnitTypeOut]
    parking_areas: list[ParkingAreaOut]
    parking_prices: list[ParkingPriceOut]
    parking_summary: list[ParkingLevelOut]
    floor_facilities: list[FloorFacilityOut] = []
    site_roads: list[SiteRoadOut] = []
    site_shapes: list[SiteShapeOut] = []


class ParkingPriceCreate(Strict):
    code: PackageCode
    price: Money
    sort_order: Annotated[int, Field(ge=0, le=1000)] = 0


class ParkingPriceUpdate(Strict):
    nullable_fields: ClassVar[frozenset[str]] = frozenset()
    price: Money | None = None
    sort_order: Annotated[int, Field(ge=0, le=1000)] | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        _needs_a_change(self, set())
        return self


class CommercialRuleComponentIn(Strict):
    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    calc_type: Literal["flat", "per_sqft", "floor_slab", "facing", "percent"] = "flat"
    condition: dict[str, object] = Field(default_factory=dict)
    rate_or_amount: Money = Decimal(0)
    taxable: bool = True
    sort_order: Annotated[int, Field(ge=0, le=32767)] = 0
    number: Annotated[int, Field(gt=0)] | None = None
    applies_to: Annotated[str | None, StringConstraints(max_length=120)] = None
    effective_from: date | None = None
    tax_applicability: Literal["taxable", "exempt", "under_assessment"] | None = None
    approval_reference: Annotated[str | None, StringConstraints(max_length=80)] = None
    remarks: str | None = None
    status: Literal["draft", "under_review", "approved"] = "draft"


class CommercialRuleComponentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    number: int | None
    code: str
    label: str
    calc_type: str
    condition: dict[str, object]
    rate_or_amount: Decimal
    taxable: bool
    sort_order: int
    applies_to: str | None
    effective_from: date | None
    tax_applicability: str | None
    approval_reference: str | None
    remarks: str | None
    status: str


class CommercialRuleIn(Strict):
    tower_id: uuid.UUID | None = None
    version: Annotated[int, Field(gt=0)] = 1
    effective_from: date = Field(default_factory=date.today)
    is_active: bool = True
    base_rate_per_sqft: Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)] = Decimal(
        0
    )
    gst_percent: Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)] = Decimal(
        "5"
    )
    components: Annotated[list[CommercialRuleComponentIn], Field(max_length=100)] = Field(
        default_factory=list
    )


class CommercialRuleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tower_id: uuid.UUID | None
    version: int
    effective_from: date
    is_active: bool
    base_rate_per_sqft: Decimal
    gst_percent: Decimal
    components: list[CommercialRuleComponentOut] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


# --- generate towers and flats -----------------------------------------------------------------

MAX_GENERATED_TOWERS = 20
MAX_GENERATED_FLATS = 3000
MAX_GENERATED_BAYS = 2000
# A flat number is "<tower>-<floor 2+ digits><position 2 digits>" and must fit the 30 characters of
# units.number: a 24 character tower name leaves room for floor 100 and position 20.
GeneratedTowerName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=24)
]


class FlatSpec(Strict):
    """One flat on a floor: its type, areas and rate."""

    unit_type_id: uuid.UUID
    carpet_area: Area
    saleable_area: Area
    base_rate: Money

    @model_validator(mode="after")
    def _saleable_covers_carpet(self) -> Self:
        if self.saleable_area < self.carpet_area:
            raise ValueError("saleable_area cannot be smaller than carpet_area")
        return self


class FloorGroup(Strict):
    """Floors ``from_floor`` to ``to_floor`` that share one pattern: ``flats`` lists the flat at
    position 1, 2, 3 ... on each of them."""

    from_floor: Annotated[int, Field(ge=1, le=100)]
    to_floor: Annotated[int, Field(ge=1, le=100)]
    flats: Annotated[list[FlatSpec], Field(min_length=1, max_length=20)]

    @model_validator(mode="after")
    def _in_order(self) -> Self:
        if self.to_floor < self.from_floor:
            raise ValueError("to_floor cannot be below from_floor")
        return self


class TowerPlan(Strict):
    """One building to generate.

    A tower of flats comes in one of two shapes: every floor the same (``flats_per_floor`` with one
    ``unit_type_id`` and its areas and rate), or a mix of flat types (``floor_groups``, which must
    cover floors 1 to ``floors`` once each). A clubhouse or other building has neither, and no
    parking: it is only a building with floors."""

    name: GeneratedTowerName
    floors: Annotated[int, Field(ge=1, le=100)]
    kind: BuildingKind = "tower"
    flats_per_floor: Annotated[int, Field(ge=1, le=20)] | None = None
    # Basement levels B1 .. Bn, each with this many car bays, created with the tower.
    parking_levels: ParkingLevels = 0
    bays_per_level: Annotated[int, Field(ge=0, le=500)] = 0
    unit_type_id: uuid.UUID | None = None
    carpet_area: Area | None = None
    saleable_area: Area | None = None
    base_rate: Money | None = None
    floor_groups: Annotated[list[FloorGroup], Field(min_length=1, max_length=100)] | None = None
    # What each floor of a clubhouse or other building is (floors left out stay unnamed).
    facilities: Annotated[list[FloorFacilityIn], Field(max_length=100)] = []

    @model_validator(mode="after")
    def _one_shape(self) -> Self:
        uniform = [
            self.flats_per_floor,
            self.unit_type_id,
            self.carpet_area,
            self.saleable_area,
            self.base_rate,
        ]
        if self.kind == "tower" and self.facilities:
            raise ValueError("Floor names are for a clubhouse or other building, not a tower")
        if self.facilities:
            floors = [f.floor for f in self.facilities]
            if len(set(floors)) != len(floors) or max(floors) > self.floors:
                raise ValueError(f"Name each floor once, from 1 to {self.floors}")
        if self.kind != "tower":
            if self.floor_groups or any(v is not None for v in uniform):
                raise ValueError(f"A {self.kind} has no flats: give only its name and floors")
            if self.parking_levels or self.bays_per_level:
                raise ValueError(f"A {self.kind} has no parking of its own")
            return self
        if self.floor_groups is not None:
            if any(v is not None for v in uniform):
                raise ValueError(
                    "Give floor_groups or flats_per_floor with its flat type, not both"
                )
            self._check_groups(self.floor_groups)
        elif any(v is None for v in uniform):
            raise ValueError(
                "Give flats_per_floor, unit_type_id, carpet_area, saleable_area and base_rate, "
                "or floor_groups"
            )
        elif self.saleable_area < self.carpet_area:  # type: ignore[operator]
            raise ValueError("saleable_area cannot be smaller than carpet_area")
        return self

    def _check_groups(self, groups: list[FloorGroup]) -> None:
        expected = 1
        for g in sorted(groups, key=lambda g: g.from_floor):
            if g.from_floor != expected:
                raise ValueError(
                    f"Every floor from 1 to {self.floors} must be in exactly one floor group "
                    f"(problem at floor {expected})"
                )
            expected = g.to_floor + 1
        if expected != self.floors + 1:
            raise ValueError(
                f"Every floor from 1 to {self.floors} must be in exactly one floor group"
            )

    def flats_on(self, floor: int) -> list[FlatSpec]:
        """The flats on one floor, position 1 first; none for a building without flats."""
        if self.floor_groups is not None:
            for g in self.floor_groups:
                if g.from_floor <= floor <= g.to_floor:
                    return g.flats
            return []
        if self.flats_per_floor is None:
            return []
        one = FlatSpec(
            unit_type_id=self.unit_type_id,
            carpet_area=self.carpet_area,
            saleable_area=self.saleable_area,
            base_rate=self.base_rate,
        )
        return [one] * self.flats_per_floor

    @property
    def flat_count(self) -> int:
        return sum(len(self.flats_on(f)) for f in range(1, self.floors + 1))

    @model_validator(mode="after")
    def _bays_need_levels(self) -> Self:
        if self.bays_per_level and not self.parking_levels:
            raise ValueError("Give the number of parking levels to create bays on them")
        if self.parking_levels * self.bays_per_level > MAX_GENERATED_BAYS:
            raise ValueError(f"At most {MAX_GENERATED_BAYS} bays can be created for one tower")
        return self


class GenerationBatchSpec(Strict):
    scope_label: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
    ]
    source_baseline: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)
    ]
    configuration_version: Annotated[str | None, StringConstraints(max_length=40)] = None
    baseline_version: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)
    ] = "V1.0"


class StructureGenerate(Strict):
    towers: Annotated[list[TowerPlan], Field(min_length=1, max_length=MAX_GENERATED_TOWERS)]
    batch: GenerationBatchSpec | None = None

    @model_validator(mode="after")
    def _not_too_many_flats(self) -> Self:
        total = sum(t.flat_count for t in self.towers)
        if total > MAX_GENERATED_FLATS:
            raise ValueError(
                f"At most {MAX_GENERATED_FLATS} flats can be generated in one request "
                f"(this one would create {total})."
            )
        return self


class TowerParkingSet(Strict):
    """The parking a tower should have: the number of car bays on each basement level, B1 first.

    Applied as "at least this much": it adds the missing levels and bays and never removes any."""

    levels: Annotated[list[Annotated[int, Field(ge=0, le=500)]], Field(min_length=1, max_length=10)]

    @model_validator(mode="after")
    def _not_too_many(self) -> Self:
        if sum(self.levels) > MAX_GENERATED_BAYS:
            raise ValueError(f"At most {MAX_GENERATED_BAYS} bays can be set up for one tower")
        return self


class TowerParkingOut(BaseModel):
    tower: TowerOut
    bays_added: int


class TowerBaysFromFlats(Strict):
    """How many bays a tower should have for its flats: some come with a flat, some are for sale.

    ``bays_per_flat`` bays are included for every flat, plus ``extra_percent`` of that many again
    for sale to people with more vehicles. Only the shortfall is created; nothing is removed."""

    bays_per_flat: Annotated[int, Field(ge=1, le=4)] = 1
    extra_percent: Annotated[int, Field(ge=0, le=200)] = 50
    # How many basement levels to spread the bays over; the tower's own count when left out.
    levels: Annotated[int, Field(ge=1, le=10)] | None = None
    # What each for-sale bay costs. Left out, the bays are for sale with the price still to set.
    extra_price: Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)] | None = None
    preview: bool = False


class TowerBaysPlan(BaseModel):
    tower: TowerOut
    flats: int
    levels: int
    included_wanted: int
    extra_wanted: int
    included_have: int
    extra_have: int
    included_added: int
    extra_added: int
    # Levels with no single-level price in the project's parking price list (for example "B2"):
    # the first bay on such a level is charged nothing until the price is set.
    unpriced_levels: list[str]
    applied: bool


class StructureGenerated(BaseModel):
    towers: int
    flats: int
    parking_bays: int = 0
    batch_id: uuid.UUID | None = None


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
    plan_reference: Annotated[str | None, StringConstraints(max_length=60)] = None
    allocation: Literal["landowner", "developer", "other"] | None = None
    ownership_allocation_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _saleable_covers_carpet(self) -> Self:
        if self.saleable_area < self.carpet_area:
            raise ValueError("saleable_area cannot be smaller than carpet_area")
        return self


class UnitUpdate(Strict):
    """A partial edit. ``version`` is the one the client read; a stale one is a 409."""

    nullable_fields: ClassVar[frozenset[str]] = frozenset(
        {
            "view_label",
            "additional_price_reason",
            "plan_reference",
            "allocation",
            "ownership_allocation_id",
        }
    )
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
    plan_reference: Annotated[str, StringConstraints(max_length=60)] | None = None
    allocation: Literal["landowner", "developer", "other"] | None = None
    ownership_allocation_id: uuid.UUID | None = None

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
    allocation: Literal["landowner", "developer", "other"] | None = None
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
    allocation: str | None = None
    is_mortgaged: bool = False
    inventory_number: int = 0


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
    plan_reference: str | None = None
    ownership_allocation_id: uuid.UUID | None = None
    baseline_version: str | None = None
    parking_label: str | None = None
    construction_status: Literal["not_started", "in_progress", "complete"] = "not_started"
    mortgage_state: Literal["clear", "mortgaged", "release_pending"] = "clear"
    sales_state: Literal["available", "blocked", "booked", "reserved"] = "blocked"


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
    level_code: str
    size_label: str | None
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
    group_by: Literal["status", "tower", "unit_type", "allocation"]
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


class ParkingLevelNeed(BaseModel):
    level: str
    needed: int
    free: int


class ParkingOptionOut(BaseModel):
    """One parking package a flat can be booked with, and whether the bays are there now."""

    id: uuid.UUID
    code: str
    price: Decimal
    available: bool
    needs: list[ParkingLevelNeed]
    reason: str | None


class UnitBayOut(BaseModel):
    """A bay a flat can be booked with: one that comes with the flat, or one offered for sale."""

    id: uuid.UUID
    bay_number: int
    level_code: str
    floor: int | None
    vehicle_type: Literal["car", "bike"]
    for_sale: bool
    charge: Decimal


class ParkingBaysAdd(Strict):
    """New free bays at the end of one basement level."""

    count: Annotated[int, Field(ge=1, le=200)]
    vehicle_type: Literal["car", "bike"] = "car"


class ParkingBaysAdded(BaseModel):
    added: int


class ParkingSlotDetails(Strict):
    """What a bay is: its vehicle and its size. Allotting and pricing go through the other route."""

    nullable_fields: ClassVar[frozenset[str]] = frozenset({"size_label"})
    version: Annotated[int, Field(ge=1)]
    vehicle_type: Literal["car", "bike"] | None = None
    size_label: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30)] | None
    ) = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        _needs_a_change(self, {"version"})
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
