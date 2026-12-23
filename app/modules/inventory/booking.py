"""The inventory module's public interface for the sales flow (bookings and quotes).

Other modules never reach into inventory's models or repository. They call these functions, which
keep the rules in one place: a unit's status changes only through a conditional UPDATE (``WHERE
status = :from``), every change writes an append-only history row, a hold that has expired counts
as released, and a unit that is booked or registered has a frozen price. Nothing here commits: the
caller's transaction decides, so a booking either happens completely or not at all.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.inventory.models import ParkingArea, ParkingPriceOption, ParkingSlot, Unit
from app.modules.inventory.repository import EFFECTIVE_STATUS, InventoryRepository

CENT = Decimal("0.01")


@dataclass(frozen=True)
class UnitPrice:
    """A unit's price split the way a quote and a booking record it."""

    unit_id: uuid.UUID
    number: str
    status: str
    base_price: Decimal  # saleable area x base rate
    floor_rise_amount: Decimal
    view_charge_amount: Decimal
    additional_price_amount: Decimal = Decimal(0)
    additional_price_reason: str | None = None


@dataclass(frozen=True)
class ParkingQuote:
    slot_ids: tuple[uuid.UUID, ...]
    amount: Decimal  # the bays offered for separate sale; free bays come with the flat


async def unit_price(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, unit_id: uuid.UUID
) -> UnitPrice | None:
    """The unit's current price and effective status (an expired hold reads as open)."""
    row = (
        await session.execute(
            select(
                Unit.id,
                Unit.number,
                EFFECTIVE_STATUS.label("status"),
                func.round(Unit.saleable_area * Unit.base_rate, 2).label("base"),
                Unit.floor_rise_amount,
                Unit.view_charge_amount,
                Unit.additional_price_amount,
                Unit.additional_price_reason,
            ).where(Unit.id == unit_id, Unit.organization_id == org, Unit.project_id == project)
        )
    ).first()
    if row is None:
        return None
    return UnitPrice(
        row.id,
        row.number,
        row.status,
        row.base,
        row.floor_rise_amount,
        row.view_charge_amount,
        row.additional_price_amount,
        row.additional_price_reason,
    )


async def _slots(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    slot_ids: tuple[uuid.UUID, ...],
    lock: bool,
) -> list[Any]:
    statement = (
        select(ParkingSlot.id, ParkingSlot.status, ParkingSlot.sale_price, ParkingSlot.level_code)
        .join(
            ParkingArea,
            (ParkingArea.id == ParkingSlot.area_id)
            & (ParkingArea.organization_id == ParkingSlot.organization_id),
        )
        .where(
            ParkingSlot.organization_id == org,
            ParkingArea.project_id == project,
            ParkingSlot.id.in_(slot_ids),
        )
        .order_by(ParkingSlot.id)
    )
    if lock:
        statement = statement.with_for_update(of=ParkingSlot)
    rows = list((await session.execute(statement)).all())
    if len(rows) != len(slot_ids):
        raise UnprocessableError("A parking bay does not exist in this project.")
    for row in rows:
        if row.status not in ("free", "separate_sale"):
            raise ConflictError("A parking bay is already allotted.")
    return rows


@dataclass(frozen=True)
class ParkingPackage:
    """A priced parking package: ``code`` is ``B1``, ``B1+B2`` ..., one level per car."""

    code: str
    price: Decimal
    cars: int


async def parking_package(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, option_id: uuid.UUID
) -> ParkingPackage | None:
    """The package and its price as they are now, or None when the project does not sell it."""
    option = await session.scalar(
        select(ParkingPriceOption).where(
            ParkingPriceOption.id == option_id,
            ParkingPriceOption.organization_id == org,
            ParkingPriceOption.project_id == project,
        )
    )
    if option is None:
        return None
    return ParkingPackage(option.code, option.price, len(option.code.split("+")))


async def _parking_area_ids(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, unit_id: uuid.UUID
) -> list[uuid.UUID]:
    """The parking areas a flat's package comes from: its tower's own, or, when the tower has
    none, the project's shared basements (areas that belong to no tower)."""
    tower_id = await session.scalar(
        select(Unit.tower_id).where(
            Unit.id == unit_id, Unit.organization_id == org, Unit.project_id == project
        )
    )
    if tower_id is None:
        raise NotFoundError("Unit not found.")
    base = select(ParkingArea.id).where(
        ParkingArea.organization_id == org, ParkingArea.project_id == project
    )
    own = list((await session.scalars(base.where(ParkingArea.tower_id == tower_id))).all())
    if own:
        return own
    return list((await session.scalars(base.where(ParkingArea.tower_id.is_(None)))).all())


async def free_bays_by_level(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, unit_id: uuid.UUID
) -> dict[str, int]:
    """The free bays a flat's package can use, by basement level (B1, B2 ...). Reads only."""
    areas = await _parking_area_ids(session, org, project, unit_id)
    if not areas:
        return {}
    rows = await session.execute(
        select(ParkingSlot.level_code, func.count())
        .where(
            ParkingSlot.organization_id == org,
            ParkingSlot.area_id.in_(areas),
            ParkingSlot.status == "free",
        )
        .group_by(ParkingSlot.level_code)
    )
    return {level: int(count) for level, count in rows.all()}


def package_needs(code: str) -> dict[str, int]:
    """The bays a package takes on each level: ``B1+B2`` is one on B1 and one on B2."""
    needs: dict[str, int] = {}
    for level in code.split("+"):
        needs[level] = needs.get(level, 0) + 1
    return dict(sorted(needs.items()))


def package_shortage(level: str, needed: int, free: int) -> str:
    return (
        f"Not enough free parking on {level}: the package needs {needed}, "
        f"{free} {'is' if free == 1 else 'are'} free."
    )


async def check_package(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, unit_id: uuid.UUID, code: str
) -> None:
    """Refuse a package the flat's parking cannot supply now. Reads only, so a booking can be
    turned down before anything is written; ``allot_package`` still decides when it is made."""
    free = await free_bays_by_level(session, org, project, unit_id)
    for level, needed in package_needs(code).items():
        if free.get(level, 0) < needed:
            raise ConflictError(package_shortage(level, needed, free.get(level, 0)))


async def allot_package(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    unit_id: uuid.UUID,
    code: str,
) -> list[uuid.UUID]:
    """Allot the bays of a package (``B1``, ``B1+B2``, ``B2+B2`` ...) to the unit: the lowest
    numbered free bay on each level it names. Refuses the whole package if any level is short, so
    a booking never gets half of what it was sold. Returns the allotted bay ids."""
    needs = package_needs(code)
    areas = await _parking_area_ids(session, org, project, unit_id)
    chosen: list[uuid.UUID] = []
    for level in needs:  # in level order, so two bookings cannot lock each other
        found = list(
            (
                await session.scalars(
                    select(ParkingSlot.id)
                    .where(
                        ParkingSlot.organization_id == org,
                        ParkingSlot.area_id.in_(areas),
                        ParkingSlot.level_code == level,
                        ParkingSlot.status == "free",
                    )
                    .order_by(ParkingSlot.bay_number, ParkingSlot.id)
                    .limit(needs[level])
                    .with_for_update(of=ParkingSlot, skip_locked=True)
                )
            ).all()
        )
        if len(found) < needs[level]:
            raise ConflictError(package_shortage(level, needs[level], len(found)))
        chosen += found
    result = await session.execute(
        update(ParkingSlot)
        .where(
            ParkingSlot.id.in_(chosen),
            ParkingSlot.organization_id == org,
            ParkingSlot.status == "free",
        )
        .values(
            status="allotted", unit_id=unit_id, sale_price=None, version=ParkingSlot.version + 1
        )
    )
    if int(result.rowcount or 0) != len(chosen):  # type: ignore[attr-defined]
        raise ConflictError("A parking bay was taken by someone else.")
    return chosen


MAX_LISTED_BAYS = 1000


async def _bays_charge(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, rows: list[Any]
) -> Decimal:
    """What picked bays cost. A bay that comes with the flat is charged the project's common price
    for its level (the price list entry ``B1``, ``B2``...); a bay offered for sale is charged its
    own price. A level with no price listed charges nothing."""
    common = await common_bay_prices(session, org, project)
    return sum((bay_charge(r, common) for r in rows), Decimal(0))


async def common_bay_prices(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID
) -> dict[str, Decimal]:
    """The price of the first bay on each level: the single-level entries of the price list."""
    priced = await session.execute(
        select(ParkingPriceOption.code, ParkingPriceOption.price).where(
            ParkingPriceOption.organization_id == org,
            ParkingPriceOption.project_id == project,
            ~ParkingPriceOption.code.contains("+"),
        )
    )
    return {code: price for code, price in priced.all()}


def bay_charge(row: Any, common: dict[str, Decimal]) -> Decimal:
    """A bay for sale costs its own price; any other bay costs the common price of its level."""
    if row.status == "separate_sale":
        return Decimal(row.sale_price or 0)
    return common.get(row.level_code, Decimal(0))


@dataclass(frozen=True)
class AvailableBay:
    id: uuid.UUID
    bay_number: int
    level_code: str
    floor: int | None
    vehicle_type: str
    for_sale: bool
    charge: Decimal


async def available_bays(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, unit_id: uuid.UUID
) -> list[AvailableBay]:
    """The bays a flat can be booked with, in its own tower: free ones (which come with a flat)
    and those offered for sale, each with what it would cost. Reads only."""
    areas = await _parking_area_ids(session, org, project, unit_id)
    if not areas:
        return []
    rows = (
        await session.execute(
            select(
                ParkingSlot.id,
                ParkingSlot.bay_number,
                ParkingSlot.level_code,
                ParkingSlot.floor,
                ParkingSlot.vehicle_type,
                ParkingSlot.status,
                ParkingSlot.sale_price,
            )
            .where(
                ParkingSlot.organization_id == org,
                ParkingSlot.area_id.in_(areas),
                ParkingSlot.status.in_(("free", "separate_sale")),
                ParkingSlot.vehicle_type == "car",
            )
            .order_by(ParkingSlot.level_code, ParkingSlot.bay_number)
            .limit(MAX_LISTED_BAYS)
        )
    ).all()
    common = await common_bay_prices(session, org, project)
    return [
        AvailableBay(
            id=r.id,
            bay_number=r.bay_number,
            level_code=r.level_code,
            floor=r.floor,
            vehicle_type=r.vehicle_type,
            for_sale=r.status == "separate_sale",
            charge=bay_charge(r, common),
        )
        for r in rows
    ]


async def parking_quote(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, slot_ids: list[uuid.UUID]
) -> ParkingQuote:
    """What these bays add to a price. Reads only: a quote reserves nothing."""
    ids = tuple(dict.fromkeys(slot_ids))
    if not ids:
        return ParkingQuote((), Decimal(0))
    rows = await _slots(session, org, project, ids, lock=False)
    return ParkingQuote(ids, await _bays_charge(session, org, project, rows))


async def book_unit(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    unit_id: uuid.UUID,
    actor_id: uuid.UUID,
    actor_label: str,
    may_take_others_hold: bool,
    reason: str,
) -> UnitPrice:
    """Move the unit to ``booked`` (``open`` or ``hold`` to ``booked``) and return its price.

    A hold held by someone else can be converted only by a manager. Zero rows moved is a 409, so two
    people booking one unit at once cannot both succeed. The hold, if any, is released as
    ``converted``.
    """
    repo = InventoryRepository(session)
    await repo.release_expired(org=org, project=project, unit_ids=[unit_id])
    hold = (await repo.active_holds_of([unit_id])).get(unit_id)
    if hold is not None and hold.held_by != actor_id and not may_take_others_hold:
        raise ConflictError("The unit is on hold for someone else.")
    from_status = "hold" if hold is not None else "open"
    moved = await repo.move_units(org, project, [unit_id], from_status, "booked")
    if not moved:
        known = await repo.statuses(org, project, [unit_id])
        if unit_id not in known:
            raise NotFoundError("Unit not found.")
        raise ConflictError("The unit is not available for booking.")
    if hold is not None:
        await repo.release_holds([unit_id], "converted")
    await repo.add_history(
        [
            {
                "organization_id": org,
                "unit_id": unit_id,
                "from_status": from_status,
                "to_status": "booked",
                "changed_by": actor_id,
                "changed_by_label": actor_label,
                "reason": reason,
            }
        ]
    )
    price = await unit_price(session, org, project, unit_id)
    assert price is not None  # noqa: S101 - the unit was just moved
    return price


async def allot_parking(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    unit_id: uuid.UUID,
    slot_ids: list[uuid.UUID],
) -> Decimal:
    """Allot free or for-sale bays to the unit and return the amount they add to the price."""
    ids = tuple(dict.fromkeys(slot_ids))
    if not ids:
        return Decimal(0)
    rows = await _slots(session, org, project, ids, lock=True)
    amount = await _bays_charge(session, org, project, rows)
    result = await session.execute(
        update(ParkingSlot)
        .where(
            ParkingSlot.id.in_(ids),
            ParkingSlot.organization_id == org,
            ParkingSlot.status.in_(("free", "separate_sale")),
        )
        .values(
            status="allotted",
            unit_id=unit_id,
            sale_price=None,
            version=ParkingSlot.version + 1,
        )
    )
    if int(result.rowcount or 0) != len(ids):  # type: ignore[attr-defined]
        raise ConflictError("A parking bay was taken by someone else.")
    return amount


@dataclass(frozen=True)
class HoldInfo:
    unit_id: uuid.UUID
    held_by: uuid.UUID | None
    expires_at: datetime


async def live_hold(session: AsyncSession, unit_id: uuid.UUID) -> HoldInfo | None:
    """The unit's hold if it is still live. Reads only: an expired hold is simply not returned."""
    hold = await InventoryRepository(session).active_hold(unit_id)
    return None if hold is None else HoldInfo(unit_id, hold.held_by, hold.expires_at)


async def hold_unit(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    unit_id: uuid.UUID,
    actor_id: uuid.UUID,
    actor_label: str,
    hours: int,
    max_holds: int,
    note: str,
) -> HoldInfo:
    """Hold an open unit for ``actor_id``, the same rules as the inventory ``hold`` action: the unit
    must be open and the person must be under the hold limit. A unit the person already holds is
    returned as it is (saving a draft twice holds nothing twice)."""
    repo = InventoryRepository(session)
    await repo.release_expired(org=org, project=project, unit_ids=[unit_id])
    mine = (await repo.active_holds_of([unit_id])).get(unit_id)
    if mine is not None:
        if mine.held_by != actor_id:
            raise ConflictError("The unit is on hold for someone else.")
        return HoldInfo(unit_id, mine.held_by, mine.expires_at)
    if await repo.count_active_holds(actor_id) >= max_holds:
        raise ConflictError(f"Hold limit reached ({max_holds} active holds).")
    moved = await repo.move_units(org, project, [unit_id], "open", "hold")
    if not moved:
        known = await repo.statuses(org, project, [unit_id])
        if unit_id not in known:
            raise NotFoundError("Unit not found.")
        raise ConflictError("The unit is not open for booking.")
    expires = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=hours)
    await repo.add_holds(
        [
            {
                "organization_id": org,
                "unit_id": unit_id,
                "held_by": actor_id,
                "held_by_label": actor_label,
                "note": note,
                "expires_at": expires,
            }
        ]
    )
    await repo.add_history(
        [
            {
                "organization_id": org,
                "unit_id": unit_id,
                "from_status": "open",
                "to_status": "hold",
                "changed_by": actor_id,
                "changed_by_label": actor_label,
                "reason": note,
            }
        ]
    )
    return HoldInfo(unit_id, actor_id, expires)


async def release_hold(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    unit_id: uuid.UUID,
    actor_id: uuid.UUID,
    actor_label: str,
    note: str,
) -> bool:
    """Give back a hold that ``actor_id`` holds. False when there is nothing of theirs to release
    (it expired, was converted, or belongs to someone else)."""
    repo = InventoryRepository(session)
    await repo.release_expired(org=org, project=project, unit_ids=[unit_id])
    hold = (await repo.active_holds_of([unit_id])).get(unit_id)
    if hold is None or hold.held_by != actor_id:
        return False
    moved = await repo.move_units(org, project, [unit_id], "hold", "open")
    if not moved:
        return False
    await repo.release_holds([unit_id], "released")
    await repo.add_history(
        [
            {
                "organization_id": org,
                "unit_id": unit_id,
                "from_status": "hold",
                "to_status": "open",
                "changed_by": actor_id,
                "changed_by_label": actor_label,
                "reason": note,
            }
        ]
    )
    return True


async def register_unit(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    unit_id: uuid.UUID,
    actor_id: uuid.UUID,
    actor_label: str,
) -> None:
    """``booked`` to ``registered``, with its history row."""
    repo = InventoryRepository(session)
    if not await repo.move_units(org, project, [unit_id], "booked", "registered"):
        raise ConflictError("The unit is not booked.")
    await repo.add_history(
        [
            {
                "organization_id": org,
                "unit_id": unit_id,
                "from_status": "booked",
                "to_status": "registered",
                "changed_by": actor_id,
                "changed_by_label": actor_label,
                "reason": "Booking registered",
            }
        ]
    )


async def release_unit(
    session: AsyncSession,
    *,
    org: uuid.UUID,
    project: uuid.UUID,
    unit_id: uuid.UUID,
    actor_id: uuid.UUID,
    actor_label: str,
    reason: str,
) -> None:
    """A cancelled booking: the unit goes back to ``open`` (with its history row) and its parking
    bays are freed."""
    repo = InventoryRepository(session)
    if not await repo.move_units(org, project, [unit_id], "booked", "open"):
        raise ConflictError("The unit is not booked.")
    await repo.add_history(
        [
            {
                "organization_id": org,
                "unit_id": unit_id,
                "from_status": "booked",
                "to_status": "open",
                "changed_by": actor_id,
                "changed_by_label": actor_label,
                "reason": reason,
            }
        ]
    )
    await repo.clear_slots_of([unit_id])


__all__ = [
    "AvailableBay",
    "HoldInfo",
    "ParkingPackage",
    "ParkingQuote",
    "UnitPrice",
    "allot_package",
    "allot_parking",
    "available_bays",
    "book_unit",
    "check_package",
    "free_bays_by_level",
    "hold_unit",
    "live_hold",
    "parking_package",
    "parking_quote",
    "register_unit",
    "release_hold",
    "release_unit",
    "unit_price",
]
