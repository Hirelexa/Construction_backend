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
from app.modules.inventory.models import ParkingArea, ParkingSlot, Unit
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
        select(ParkingSlot.id, ParkingSlot.status, ParkingSlot.sale_price)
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


async def parking_quote(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, slot_ids: list[uuid.UUID]
) -> ParkingQuote:
    """What these bays add to a price. Reads only: a quote reserves nothing."""
    ids = tuple(dict.fromkeys(slot_ids))
    if not ids:
        return ParkingQuote((), Decimal(0))
    rows = await _slots(session, org, project, ids, lock=False)
    return ParkingQuote(ids, sum((r.sale_price or Decimal(0) for r in rows), Decimal(0)))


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
    amount = sum((r.sale_price or Decimal(0) for r in rows), Decimal(0))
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
    "HoldInfo",
    "ParkingQuote",
    "UnitPrice",
    "allot_parking",
    "book_unit",
    "hold_unit",
    "live_hold",
    "parking_quote",
    "register_unit",
    "release_hold",
    "release_unit",
    "unit_price",
]
