"""Unit inventory tables. Design reference: schema/inventory.sql (migrations are the truth).

Every table carries ``organization_id`` and every parent link is a composite foreign key
``(parent_id, organization_id)``, so a row can never point at another organization's parent even if
code passes the wrong id. Row level security backs the repository filters.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

UNIT_STATUSES = ("not_released", "open", "hold", "booked", "registered")
FACINGS = ("North", "South", "East", "West", "North-East", "North-West", "South-East", "South-West")
PARKING_STATUSES = ("free", "allotted", "separate_sale")
RELEASE_REASONS = ("released", "expired", "converted", "replaced")
_FACING_SQL = ", ".join(f"'{f}'" for f in FACINGS)
_STATUS_SQL = ", ".join(f"'{s}'" for s in UNIT_STATUSES)


def _org(*, index: bool = True) -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=index, nullable=False
    )


class Tower(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "towers"
    __table_args__ = (
        CheckConstraint("floors > 0", name="floors"),
        CheckConstraint("parking_levels BETWEEN 0 AND 10", name="parking_levels"),
        CheckConstraint("kind IN ('tower', 'clubhouse', 'other')", name="kind"),
        CheckConstraint("structural_system IN ('rcc', 'steel', 'other')", name="structural_system"),
        CheckConstraint("design_status IN ('draft', 'approved')", name="design_status"),
        CheckConstraint(
            "podium_levels BETWEEN 0 AND 20 AND commercial_floors BETWEEN 0 AND 200"
            " AND service_floors BETWEEN 0 AND 50 AND refuge_floors BETWEEN 0 AND 50",
            name="design_floors",
        ),
        CheckConstraint("floor_height_m > 0 AND building_height_m > 0", name="design_heights"),
        CheckConstraint(
            "(site_x_m IS NULL) = (site_y_m IS NULL) AND "
            "(site_x_m IS NULL OR (site_x_m BETWEEN -2000 AND 2000 "
            "AND site_y_m BETWEEN -2000 AND 2000))",
            name="site_position",
        ),
        CheckConstraint("site_rotation IN (0, 90, 180, 270)", name="site_rotation"),
        UniqueConstraint("project_id", "name", name="uq_towers_project_id_name"),
        UniqueConstraint("id", "organization_id", name="uq_towers_id_organization_id"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_towers_project_id_projects",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(40))
    floors: Mapped[int] = mapped_column(SmallInteger)
    # What the building is: a tower of flats, a clubhouse, or something else (no flats to sell).
    kind: Mapped[str] = mapped_column(String(20), server_default="tower", default="tower")
    # The basement levels B1 .. Bn under the tower (0 when it has no parking of its own).
    parking_levels: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)
    sort_order: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)
    # The design of the building, set on the Project management > Area & Building page.
    phase: Mapped[str | None] = mapped_column(String(40))
    podium_levels: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)
    commercial_floors: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)
    service_floors: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)
    refuge_floors: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)
    floor_height_m: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    building_height_m: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    structural_system: Mapped[str | None] = mapped_column(String(20))
    lift_configuration: Mapped[str | None] = mapped_column(String(80))
    construction_sequence: Mapped[int | None] = mapped_column(SmallInteger)
    design_status: Mapped[str] = mapped_column(String(20), server_default="draft", default="draft")
    # Where the building stands on the site plan, in metres from the middle of the site, and which
    # way it is turned. Both coordinates or neither: with none, the 3D view places it itself.
    site_x_m: Mapped[Decimal | None] = mapped_column(Numeric(7, 2))
    site_y_m: Mapped[Decimal | None] = mapped_column(Numeric(7, 2))
    site_rotation: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)


class UnitType(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Data, not code: adding 4 BHK or Duplex needs no deploy."""

    __tablename__ = "unit_types"
    __table_args__ = (
        UniqueConstraint("project_id", "name", name="uq_unit_types_project_id_name"),
        UniqueConstraint("id", "organization_id", name="uq_unit_types_id_organization_id"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_unit_types_project_id_projects",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(60))
    bedrooms: Mapped[int | None] = mapped_column(SmallInteger)
    sort_order: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)


class Unit(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One flat. Price = saleable_area * base_rate + floor_rise_amount + view_charge_amount (the
    server computes it). ``status`` changes only through the transition code, never by an edit."""

    __tablename__ = "units"
    __table_args__ = (
        CheckConstraint("position > 0", name="position"),
        CheckConstraint(f"facing IN ({_FACING_SQL})", name="facing"),
        CheckConstraint("carpet_area > 0", name="carpet_area"),
        CheckConstraint("base_rate >= 0", name="base_rate"),
        CheckConstraint("floor_rise_amount >= 0", name="floor_rise_amount"),
        CheckConstraint("view_charge_amount >= 0", name="view_charge_amount"),
        CheckConstraint("additional_price_amount >= 0", name="additional_price_amount"),
        CheckConstraint(f"status IN ({_STATUS_SQL})", name="status"),
        CheckConstraint("saleable_area >= carpet_area", name="saleable_covers_carpet"),
        CheckConstraint("corpus_fund IS NULL OR corpus_fund >= 0", name="corpus_fund"),
        CheckConstraint(
            "maintenance_deposit IS NULL OR maintenance_deposit >= 0", name="maintenance_deposit"
        ),
        CheckConstraint("cardinality(labels) <= 20", name="labels"),
        CheckConstraint("balcony_area >= 0", name="balcony_area"),
        CheckConstraint("walls_area >= 0", name="walls_area"),
        CheckConstraint("common_area >= 0", name="common_area"),
        CheckConstraint("land_share >= 0", name="land_share"),
        CheckConstraint("allocation IN ('landowner', 'developer', 'other')", name="allocation"),
        UniqueConstraint("project_id", "number", name="uq_units_project_id_number"),
        UniqueConstraint(
            "project_id", "inventory_number", name="uq_units_project_id_inventory_number"
        ),
        UniqueConstraint("tower_id", "floor", "position", name="uq_units_tower_id_floor_position"),
        UniqueConstraint("id", "organization_id", name="uq_units_id_organization_id"),
        # Lets a booking prove that its unit is in the same project as the booking.
        UniqueConstraint("id", "project_id", "organization_id", name="uq_units_id_project"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_units_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["tower_id", "organization_id"],
            ["towers.id", "towers.organization_id"],
            name="fk_units_tower_id_towers",
        ),
        ForeignKeyConstraint(
            ["unit_type_id", "organization_id"],
            ["unit_types.id", "unit_types.organization_id"],
            name="fk_units_unit_type_id_unit_types",
        ),
        ForeignKeyConstraint(
            ["generation_batch_id", "organization_id"],
            ["inventory_batches.id", "inventory_batches.organization_id"],
            name="fk_units_generation_batch_id_inventory_batches",
            ondelete="SET NULL (generation_batch_id)",
        ),
        ForeignKeyConstraint(
            ["ownership_allocation_id", "organization_id"],
            ["ownership_allocations.id", "ownership_allocations.organization_id"],
            name="fk_units_ownership_allocation_id_ownership_allocations",
        ),
        Index("ix_units_project_status", "project_id", "status"),
        Index("ix_units_project_type", "project_id", "unit_type_id"),
        Index("ix_units_project_allocation", "project_id", "allocation"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    tower_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    unit_type_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    number: Mapped[str] = mapped_column(String(30))
    floor: Mapped[int] = mapped_column(SmallInteger)
    position: Mapped[int] = mapped_column(SmallInteger)
    facing: Mapped[str] = mapped_column(String(20))
    view_label: Mapped[str | None] = mapped_column(String(40))
    carpet_area: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    saleable_area: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    base_rate: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    floor_rise_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal(0)
    )
    view_charge_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal(0)
    )
    additional_price_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal(0)
    )
    additional_price_reason: Mapped[str | None] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(
        String(20), server_default="not_released", default="not_released"
    )
    status_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    version: Mapped[int] = mapped_column(server_default="1", default=1)
    # Facts and tags kept on a flat. They can be set on a booked flat too: they do not price it.
    labels: Mapped[list[str]] = mapped_column(
        ARRAY(Text), server_default=text("'{}'"), default=list
    )
    is_mortgaged: Mapped[bool] = mapped_column(Boolean, server_default="false", default=False)
    is_corner: Mapped[bool] = mapped_column(Boolean, server_default="false", default=False)
    ready_to_move_in: Mapped[bool] = mapped_column(Boolean, server_default="false", default=False)
    corpus_fund: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    maintenance_deposit: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    # The area statement of the Agreement of Sale (sq ft), and the undivided land share (sq yds).
    balcony_area: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    walls_area: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    common_area: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    land_share: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    inventory_number: Mapped[int] = mapped_column(Integer)
    plan_reference: Mapped[str | None] = mapped_column(String(60))
    generation_batch_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    ownership_allocation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # Whose share the flat is under the development agreement: the landowners' or the developer's.
    allocation: Mapped[str | None] = mapped_column(String(12))
    north: Mapped[str | None] = mapped_column(String(60))
    south: Mapped[str | None] = mapped_column(String(60))
    east: Mapped[str | None] = mapped_column(String(60))
    west: Mapped[str | None] = mapped_column(String(60))
    associate_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    blocked_reason: Mapped[str | None] = mapped_column(Text)
    hold_ttl_hours: Mapped[int] = mapped_column(Integer, server_default="48", default=48)


class UnitStatusHistory(UUIDPrimaryKeyMixin, Base):
    """Append-only (a trigger refuses UPDATE and DELETE): who changed a unit's status, when, why."""

    __tablename__ = "unit_status_history"
    __table_args__ = (
        ForeignKeyConstraint(
            ["unit_id", "organization_id"],
            ["units.id", "units.organization_id"],
            ondelete="RESTRICT",
            name="fk_unit_status_history_unit_id_units",
        ),
        Index("ix_unit_status_history_unit", "unit_id", text("created_at DESC")),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    unit_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    from_status: Mapped[str] = mapped_column(String(20))
    to_status: Mapped[str] = mapped_column(String(20))
    changed_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    changed_by_label: Mapped[str] = mapped_column(String(150))  # 'system' for the expiry sweep
    reason: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )


class UnitHold(UUIDPrimaryKeyMixin, Base):
    """Keeps other sales staff off a unit while one person works the deal.

    One active hold per unit, enforced by a partial unique index. A hold counts as expired once
    ``expires_at`` has passed, even before the sweep writes ``released_at``.
    """

    __tablename__ = "unit_holds"
    __table_args__ = (
        CheckConstraint(
            "release_reason IN ('released', 'expired', 'converted', 'replaced')",
            name="release_reason",
        ),
        CheckConstraint("(released_at IS NULL) = (release_reason IS NULL)", name="release_pair"),
        ForeignKeyConstraint(
            ["unit_id", "organization_id"],
            ["units.id", "units.organization_id"],
            ondelete="CASCADE",
            name="fk_unit_holds_unit_id_units",
        ),
        # Left unlinked until leads existed (migration 0010).
        ForeignKeyConstraint(
            ["lead_id", "organization_id"],
            ["leads.id", "leads.organization_id"],
            name="fk_unit_holds_lead_id_leads",
        ),
        Index(
            "uq_unit_holds_one_active",
            "unit_id",
            unique=True,
            postgresql_where=text("released_at IS NULL"),
        ),
        Index(
            "ix_unit_holds_active_expiry",
            "expires_at",
            postgresql_where=text("released_at IS NULL"),
        ),
        Index(
            "ix_unit_holds_held_by_active", "held_by", postgresql_where=text("released_at IS NULL")
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    unit_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    held_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    held_by_label: Mapped[str] = mapped_column(String(150))
    lead_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)  # FK added when leads exist
    note: Mapped[str | None] = mapped_column(String(300))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    extended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    release_reason: Mapped[str | None] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )


class BuildingFloor(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """What one floor of a clubhouse or other building is: "Swimming pool", "Gym" ..."""

    __tablename__ = "building_floors"
    __table_args__ = (
        CheckConstraint("floor > 0", name="floor"),
        CheckConstraint(
            "kind IN ('swimming_pool', 'gym', 'party_hall', 'indoor_games', 'coworking', "
            "'kids_play', 'other')",
            name="kind",
        ),
        UniqueConstraint("tower_id", "floor", name="uq_building_floors_tower_id_floor"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_building_floors_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["tower_id", "organization_id"],
            ["towers.id", "towers.organization_id"],
            ondelete="CASCADE",
            name="fk_building_floors_tower_id_towers",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    tower_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    floor: Mapped[int] = mapped_column(SmallInteger)
    name: Mapped[str] = mapped_column(String(60))
    kind: Mapped[str] = mapped_column(String(20), server_default="other", default="other")
    notes: Mapped[str | None] = mapped_column(String(200))


class SiteRoad(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A road on the site plan: a straight band between two points (across or down the plan, never
    slanted), with a width and a name such as "Project entrance & internal road"."""

    __tablename__ = "site_roads"
    __table_args__ = (
        CheckConstraint(
            "x1_m BETWEEN -2000 AND 2000 AND y1_m BETWEEN -2000 AND 2000 "
            "AND x2_m BETWEEN -2000 AND 2000 AND y2_m BETWEEN -2000 AND 2000",
            name="range",
        ),
        CheckConstraint("(x1_m = x2_m) <> (y1_m = y2_m)", name="straight"),
        CheckConstraint("width_m BETWEEN 2 AND 50", name="width"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_site_roads_project_id_projects",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(60))
    x1_m: Mapped[Decimal] = mapped_column(Numeric(7, 2))
    y1_m: Mapped[Decimal] = mapped_column(Numeric(7, 2))
    x2_m: Mapped[Decimal] = mapped_column(Numeric(7, 2))
    y2_m: Mapped[Decimal] = mapped_column(Numeric(7, 2))
    width_m: Mapped[Decimal] = mapped_column(Numeric(5, 2), server_default="6", default=6)


SHAPE_CATEGORIES = ("park", "court", "pool", "play", "parking", "utility", "other")


class SiteShape(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A drawn shape on the site plan, in metres from the middle of the site: the wall round the
    project (``boundary``, at most one) or an amenity such as a park or a basketball court. The
    corners are kept in order as a list of [x, y] pairs."""

    __tablename__ = "site_shapes"
    __table_args__ = (
        CheckConstraint("kind IN ('boundary', 'amenity')", name="kind"),
        CheckConstraint(
            "category IN ('park', 'court', 'pool', 'play', 'parking', 'utility', 'other')",
            name="category",
        ),
        Index(
            "uq_site_shapes_boundary",
            "project_id",
            unique=True,
            postgresql_where=text("kind = 'boundary'"),
        ),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_site_shapes_project_id_projects",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(String(10))
    category: Mapped[str] = mapped_column(String(10), server_default="other", default="other")
    name: Mapped[str] = mapped_column(String(60))
    points: Mapped[list[list[str]]] = mapped_column(JSONB)


class ParkingArea(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "parking_areas"
    __table_args__ = (
        UniqueConstraint("project_id", "name", name="uq_parking_areas_project_id_name"),
        UniqueConstraint("id", "organization_id", name="uq_parking_areas_id_organization_id"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_parking_areas_project_id_projects",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(60))
    # The tower this parking was set up with, when it was (a shared basement has none).
    tower_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    sort_order: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)
    # How each level is drawn, by level code: {"B1": {"bays_per_row": 10, "driveway_after": 1}}.
    layout: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )


class ParkingPriceOption(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A parking package a flat can be sold with, priced as a whole: ``B1``, ``B1+B2``, ``B2+B2``.

    ``code`` names the basement level of each car, in order, joined by ``+``."""

    __tablename__ = "parking_price_options"
    __table_args__ = (
        UniqueConstraint("project_id", "code", name="uq_parking_price_options_project_id_code"),
        CheckConstraint("price >= 0", name="price"),
        CheckConstraint("code ~ '^B[0-9]{1,2}(\\+B[0-9]{1,2}){0,3}$'", name="code"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_parking_price_options_project_id_projects",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    code: Mapped[str] = mapped_column(String(20))
    price: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    sort_order: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)


class ParkingSlot(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """``allotted`` links to exactly one unit; ``free`` and ``separate_sale`` have no unit."""

    __tablename__ = "parking_slots"
    __table_args__ = (
        CheckConstraint("bay_number > 0", name="bay_number"),
        CheckConstraint("status IN ('free', 'allotted', 'separate_sale')", name="status"),
        CheckConstraint("sale_price >= 0", name="sale_price"),
        CheckConstraint(
            "(status = 'allotted' AND unit_id IS NOT NULL)"
            " OR (status IN ('free', 'separate_sale') AND unit_id IS NULL)",
            name="status_link",
        ),
        CheckConstraint("status = 'separate_sale' OR sale_price IS NULL", name="price"),
        CheckConstraint("vehicle_type IN ('car', 'bike')", name="vehicle_type"),
        UniqueConstraint("area_id", "bay_number", name="uq_parking_slots_area_id_bay_number"),
        UniqueConstraint("id", "organization_id", name="uq_parking_slots_id_organization_id"),
        ForeignKeyConstraint(
            ["area_id", "organization_id"],
            ["parking_areas.id", "parking_areas.organization_id"],
            ondelete="CASCADE",
            name="fk_parking_slots_area_id_parking_areas",
        ),
        ForeignKeyConstraint(
            ["unit_id", "organization_id"],
            ["units.id", "units.organization_id"],
            ondelete="RESTRICT",
            name="fk_parking_slots_unit_id_units",
        ),
        Index("ix_parking_slots_unit_id", "unit_id", postgresql_where=text("unit_id IS NOT NULL")),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    area_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    bay_number: Mapped[int]
    status: Mapped[str] = mapped_column(String(20), server_default="free", default="free")
    unit_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    sale_price: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    version: Mapped[int] = mapped_column(server_default="1", default=1)
    vehicle_type: Mapped[str] = mapped_column(String(10), server_default="car", default="car")
    # The level the bay is on (0 is the ground), when it is known.
    floor: Mapped[int | None] = mapped_column(SmallInteger)
    level_code: Mapped[str] = mapped_column(String(20), server_default="B1", default="B1")
    size_label: Mapped[str | None] = mapped_column(String(30))
    standard_price: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal("0")
    )


class PriceConfiguration(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "price_configurations"
    __table_args__ = (Index("ix_price_configurations_project", "project_id"),)

    organization_id: Mapped[uuid.UUID] = _org(index=False)
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    tower_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    effective_from: Mapped[date] = mapped_column(Date, server_default=func.current_date())
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    base_rate_per_sqft: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), server_default="0", default=Decimal("0")
    )
    gst_percent: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), server_default="5.00", default=Decimal("5.00")
    )


class PriceComponent(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "price_components"
    __table_args__ = (
        Index("ix_price_components_config", "config_id"),
        UniqueConstraint("config_id", "number", name="uq_price_components_config_number"),
        CheckConstraint(
            "tax_applicability IS NULL OR tax_applicability IN "
            "('taxable', 'exempt', 'under_assessment')",
            name="tax_applicability",
        ),
        CheckConstraint(
            "status IN ('draft', 'under_review', 'approved')",
            name="status",
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    config_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("price_configurations.id", ondelete="CASCADE"), nullable=False
    )
    number: Mapped[int | None] = mapped_column(Integer)
    applies_to: Mapped[str | None] = mapped_column(String(120))
    effective_from: Mapped[date | None] = mapped_column(Date)
    tax_applicability: Mapped[str | None] = mapped_column(String(30))
    approval_reference: Mapped[str | None] = mapped_column(String(80))
    remarks: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="draft", server_default="draft")
    code: Mapped[str] = mapped_column(String(40), nullable=False)
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    calc_type: Mapped[str] = mapped_column(String(30), server_default="flat", default="flat")
    condition: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )
    rate_or_amount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal("0")
    )
    taxable: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    sort_order: Mapped[int] = mapped_column(Integer, server_default="0", default=0)


MILESTONE_STATUSES = ("yet_to_start", "in_progress", "completed")
MILESTONE_TRIGGER_TYPES = (
    "booking",
    "date",
    "tower_construction",
    "unit_construction",
    "registration_handover",
)
MILESTONE_APPROVAL_STATUSES = ("pending", "submitted", "approved", "rejected")


class ConstructionMilestone(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One step of a tower's construction, in order. Supports Baseline / Revised Forecast / Actual
    dates and Verification Approval workflow (S19 & S20)."""

    __tablename__ = "construction_milestones"
    __table_args__ = (
        CheckConstraint("seq > 0", name="seq"),
        CheckConstraint("char_length(name) BETWEEN 1 AND 120", name="name"),
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in MILESTONE_STATUSES) + ")", name="status"
        ),
        CheckConstraint("(status = 'completed') = (completed_at IS NOT NULL)", name="completed"),
        UniqueConstraint(
            "id", "organization_id", name="uq_construction_milestones_id_organization_id"
        ),
        CheckConstraint(
            "trigger_type IN (" + ", ".join(f"'{t}'" for t in MILESTONE_TRIGGER_TYPES) + ")",
            name="trigger_type",
        ),
        CheckConstraint(
            "approval_status IN (" + ", ".join(f"'{a}'" for a in MILESTONE_APPROVAL_STATUSES) + ")",
            name="approval_status",
        ),
        UniqueConstraint("tower_id", "seq", name="uq_construction_milestones_tower_id_seq"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_construction_milestones_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["tower_id", "organization_id"],
            ["towers.id", "towers.organization_id"],
            ondelete="CASCADE",
            name="fk_construction_milestones_tower_id_towers",
        ),
        Index(
            "ix_construction_milestones_approval_queue",
            "project_id",
            "approval_status",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    tower_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    template_item_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    seq: Mapped[int] = mapped_column(SmallInteger)
    code: Mapped[str | None] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(String(120))
    trigger_type: Mapped[str] = mapped_column(
        String(30), server_default="tower_construction", default="tower_construction"
    )
    status: Mapped[str] = mapped_column(
        String(15), server_default="yet_to_start", default="yet_to_start"
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    baseline_date: Mapped[date | None] = mapped_column(Date)
    revised_forecast_date: Mapped[date | None] = mapped_column(Date)
    actual_approved_date: Mapped[date | None] = mapped_column(Date)
    approval_status: Mapped[str] = mapped_column(
        String(20), server_default="pending", default="pending"
    )
    submitted_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rejection_reason: Mapped[str | None] = mapped_column(String(500))
    evidence_doc_ids: Mapped[list[str]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb"), default=list
    )
