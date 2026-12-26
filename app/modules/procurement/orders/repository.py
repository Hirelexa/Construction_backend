"""Queries of the orders domain. Every statement filters on organization and project; reads are
bounded; ``lock`` takes row locks (FOR UPDATE) in a stable order (by key, then id)."""

import uuid
from collections.abc import Iterable
from datetime import date
from decimal import Decimal
from typing import Any, TypeVar

from sqlalchemy import and_, case, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.procurement.common.models import ProcurementApproval
from app.modules.procurement.orders.models import (
    OPEN_STATES,
    ProcurementInspection,
    ProcurementInspectionLine,
    ProcurementLot,
    ProcurementLotAllocation,
    ProcurementOrder,
    ProcurementOrderLine,
    ProcurementOrderTerm,
    ProcurementReceipt,
    ProcurementReceiptLine,
    ProcurementReturn,
    ProcurementReturnLine,
    ProcurementStockBalance,
    ProcurementStockDocument,
    ProcurementStockLine,
    ProcurementStockMovement,
    ProcurementStockReservation,
)

T = TypeVar("T")
ZERO = Decimal(0)
MAX_LINES = 500  # a document never holds more lines than this; reads of children are bounded by it
DEAD = ("cancelled", "rejected", "reversed")


async def load[T](
    session: AsyncSession,
    model: type[T],
    org: uuid.UUID,
    project: uuid.UUID,
    id: uuid.UUID,
    *,
    lock: bool = False,
) -> T | None:
    stmt = select(model).where(
        model.id == id,  # type: ignore[attr-defined]
        model.organization_id == org,  # type: ignore[attr-defined]
        model.project_id == project,  # type: ignore[attr-defined]
    )
    return await session.scalar(stmt.with_for_update() if lock else stmt)


# --- orders ---------------------------------------------------------------------------------------


async def order_lines(
    session: AsyncSession, project: uuid.UUID, order_id: uuid.UUID, *, lock: bool = False
) -> list[ProcurementOrderLine]:
    stmt = (
        select(ProcurementOrderLine)
        .where(
            ProcurementOrderLine.project_id == project, ProcurementOrderLine.order_id == order_id
        )
        .order_by(ProcurementOrderLine.line_key)
        .limit(MAX_LINES)
    )
    return list(await session.scalars(stmt.with_for_update() if lock else stmt))


async def order_terms(
    session: AsyncSession, project: uuid.UUID, order_id: uuid.UUID
) -> list[ProcurementOrderTerm]:
    stmt = (
        select(ProcurementOrderTerm)
        .where(
            ProcurementOrderTerm.project_id == project, ProcurementOrderTerm.order_id == order_id
        )
        .order_by(ProcurementOrderTerm.due_on, ProcurementOrderTerm.term_key)
        .limit(MAX_LINES)
    )
    return list(await session.scalars(stmt))


async def live_replacement(
    session: AsyncSession, project: uuid.UUID, previous_id: uuid.UUID, *, lock: bool = False
) -> ProcurementOrder | None:
    stmt = select(ProcurementOrder).where(
        ProcurementOrder.project_id == project,
        ProcurementOrder.previous_id == previous_id,
        ProcurementOrder.status.notin_(("cancelled", "rejected")),
    )
    return await session.scalar(stmt.with_for_update() if lock else stmt)


async def effective_order(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    order_id: uuid.UUID,
    *,
    lock: bool = False,
) -> ProcurementOrder | None:
    """The version of the chain now in force: follow issued replacements of a superseded order
    (bounded by the chain length)."""
    row = await load(session, ProcurementOrder, org, project, order_id, lock=lock)
    for _ in range(100):
        if row is None or row.status != "superseded":
            return row
        nxt = await session.scalar(
            select(ProcurementOrder).where(
                ProcurementOrder.project_id == project,
                ProcurementOrder.previous_id == row.id,
                ProcurementOrder.status.in_(
                    ("issued", "partial", "fulfilled", "closed", "superseded")
                ),
            )
        )
        if nxt is None:
            return None
        row = (
            await load(session, ProcurementOrder, org, project, nxt.id, lock=lock) if lock else nxt
        )
    return None


async def open_receipts_quantity(
    session: AsyncSession, project: uuid.UUID, root_order_id: uuid.UUID, exclude: uuid.UUID | None
) -> dict[uuid.UUID, Decimal]:
    """Quantity on receipts of this chain not yet posted (they will take remaining quantity)."""
    stmt = (
        select(ProcurementReceiptLine.order_line_key, func.sum(ProcurementReceiptLine.delivered))
        .join(ProcurementReceipt, ProcurementReceipt.id == ProcurementReceiptLine.receipt_id)
        .where(
            ProcurementReceipt.project_id == project,
            ProcurementReceipt.root_order_id == root_order_id,
            ProcurementReceipt.status.in_(OPEN_STATES),
        )
        .group_by(ProcurementReceiptLine.order_line_key)
    )
    if exclude is not None:
        stmt = stmt.where(ProcurementReceipt.id != exclude)
    return {k: Decimal(v or 0) for k, v in await session.execute(stmt)}


async def chain_receipts_live(
    session: AsyncSession,
    project: uuid.UUID,
    root_order_id: uuid.UUID,
    order_id: uuid.UUID | None = None,
) -> int:
    stmt = (
        select(func.count())
        .select_from(ProcurementReceipt)
        .where(
            ProcurementReceipt.project_id == project,
            ProcurementReceipt.root_order_id == root_order_id,
            ProcurementReceipt.status.notin_(DEAD),
        )
    )
    if order_id is not None:
        stmt = stmt.where(ProcurementReceipt.order_id == order_id)
    return int(await session.scalar(stmt) or 0)


async def delivery_taken(
    session: AsyncSession,
    project: uuid.UUID,
    vendor_id: uuid.UUID,
    root_order_id: uuid.UUID,
    norm: str,
    exclude: uuid.UUID | None,
) -> bool:
    stmt = select(ProcurementReceipt.id).where(
        ProcurementReceipt.project_id == project,
        ProcurementReceipt.vendor_id == vendor_id,
        ProcurementReceipt.root_order_id == root_order_id,
        ProcurementReceipt.delivery_reference_norm == norm,
        ProcurementReceipt.status.notin_(DEAD),
    )
    if exclude is not None:
        stmt = stmt.where(ProcurementReceipt.id != exclude)
    return (await session.scalar(stmt.limit(1))) is not None


# --- receipts, inspections, returns ---------------------------------------------------------------


async def receipt_lines(
    session: AsyncSession, project: uuid.UUID, receipt_id: uuid.UUID, *, lock: bool = False
) -> list[ProcurementReceiptLine]:
    stmt = (
        select(ProcurementReceiptLine)
        .where(
            ProcurementReceiptLine.project_id == project,
            ProcurementReceiptLine.receipt_id == receipt_id,
        )
        .order_by(ProcurementReceiptLine.line_key)
        .limit(MAX_LINES)
    )
    return list(await session.scalars(stmt.with_for_update() if lock else stmt))


async def receipt_lines_by_id(
    session: AsyncSession, project: uuid.UUID, ids: Iterable[uuid.UUID], *, lock: bool = False
) -> dict[uuid.UUID, ProcurementReceiptLine]:
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    stmt = (
        select(ProcurementReceiptLine)
        .where(ProcurementReceiptLine.project_id == project, ProcurementReceiptLine.id.in_(wanted))
        .order_by(ProcurementReceiptLine.id)
    )
    return {r.id: r for r in await session.scalars(stmt.with_for_update() if lock else stmt)}


async def inspection_lines(
    session: AsyncSession, project: uuid.UUID, inspection_id: uuid.UUID
) -> list[ProcurementInspectionLine]:
    stmt = (
        select(ProcurementInspectionLine)
        .where(
            ProcurementInspectionLine.project_id == project,
            ProcurementInspectionLine.inspection_id == inspection_id,
        )
        .order_by(ProcurementInspectionLine.line_key)
        .limit(MAX_LINES)
    )
    return list(await session.scalars(stmt))


async def open_inspection(
    session: AsyncSession, project: uuid.UUID, receipt_id: uuid.UUID, exclude: uuid.UUID | None
) -> uuid.UUID | None:
    stmt = select(ProcurementInspection.id).where(
        ProcurementInspection.project_id == project,
        ProcurementInspection.receipt_id == receipt_id,
        ProcurementInspection.status.in_(OPEN_STATES),
    )
    if exclude is not None:
        stmt = stmt.where(ProcurementInspection.id != exclude)
    return await session.scalar(stmt.limit(1))


async def inspections_of_receipt(
    session: AsyncSession, project: uuid.UUID, receipt_id: uuid.UUID
) -> int:
    return int(
        await session.scalar(
            select(func.count())
            .select_from(ProcurementInspection)
            .where(
                ProcurementInspection.project_id == project,
                ProcurementInspection.receipt_id == receipt_id,
                ProcurementInspection.status.notin_(DEAD),
            )
        )
        or 0
    )


async def return_lines(
    session: AsyncSession, project: uuid.UUID, return_id: uuid.UUID
) -> list[ProcurementReturnLine]:
    stmt = (
        select(ProcurementReturnLine)
        .where(
            ProcurementReturnLine.project_id == project,
            ProcurementReturnLine.return_id == return_id,
        )
        .order_by(ProcurementReturnLine.line_key)
        .limit(MAX_LINES)
    )
    return list(await session.scalars(stmt))


async def pending_returns(
    session: AsyncSession,
    project: uuid.UUID,
    receipt_line_ids: Iterable[uuid.UUID],
    exclude: uuid.UUID | None,
) -> dict[tuple[uuid.UUID, str], Decimal]:
    """Quantity on returns not yet posted, per (receipt line, bucket)."""
    ids = sorted(set(receipt_line_ids))
    if not ids:
        return {}
    stmt = (
        select(
            ProcurementReturnLine.receipt_line_id,
            ProcurementReturnLine.from_bucket,
            func.sum(ProcurementReturnLine.quantity),
        )
        .join(ProcurementReturn, ProcurementReturn.id == ProcurementReturnLine.return_id)
        .where(
            ProcurementReturn.project_id == project,
            ProcurementReturn.status.in_(OPEN_STATES),
            ProcurementReturnLine.receipt_line_id.in_(ids),
        )
        .group_by(ProcurementReturnLine.receipt_line_id, ProcurementReturnLine.from_bucket)
    )
    if exclude is not None:
        stmt = stmt.where(ProcurementReturn.id != exclude)
    return {(rl, b): Decimal(q or 0) for rl, b, q in await session.execute(stmt)}


async def returns_of_receipt(
    session: AsyncSession, project: uuid.UUID, receipt_id: uuid.UUID
) -> int:
    return int(
        await session.scalar(
            select(func.count())
            .select_from(ProcurementReturnLine)
            .join(ProcurementReturn, ProcurementReturn.id == ProcurementReturnLine.return_id)
            .where(
                ProcurementReturn.project_id == project,
                ProcurementReturnLine.receipt_id == receipt_id,
                ProcurementReturn.status.notin_(DEAD),
            )
        )
        or 0
    )


async def stock_lines(
    session: AsyncSession, project: uuid.UUID, document_id: uuid.UUID
) -> list[ProcurementStockLine]:
    stmt = (
        select(ProcurementStockLine)
        .where(
            ProcurementStockLine.project_id == project,
            ProcurementStockLine.document_id == document_id,
        )
        .order_by(ProcurementStockLine.line_key)
        .limit(MAX_LINES)
    )
    return list(await session.scalars(stmt))


# --- lots and allocations -------------------------------------------------------------------------


async def lots_of_line(
    session: AsyncSession,
    project: uuid.UUID,
    root_order_id: uuid.UUID,
    line_key: uuid.UUID,
    *,
    lock: bool = False,
) -> list[ProcurementLot]:
    stmt = (
        select(ProcurementLot)
        .where(
            ProcurementLot.project_id == project,
            ProcurementLot.root_order_id == root_order_id,
            ProcurementLot.line_key == line_key,
            ProcurementLot.status == "active",
        )
        .order_by(ProcurementLot.accepted_on, ProcurementLot.created_at, ProcurementLot.id)
        .limit(MAX_LINES)
    )
    return list(await session.scalars(stmt.with_for_update() if lock else stmt))


async def lots_of_source(
    session: AsyncSession, project: uuid.UUID, source_id: uuid.UUID, *, lock: bool = False
) -> list[ProcurementLot]:
    stmt = (
        select(ProcurementLot)
        .where(ProcurementLot.project_id == project, ProcurementLot.source_id == source_id)
        .order_by(ProcurementLot.id)
        .limit(MAX_LINES)
    )
    return list(await session.scalars(stmt.with_for_update() if lock else stmt))


async def lots_of_receipt_line(
    session: AsyncSession,
    project: uuid.UUID,
    receipt_id: uuid.UUID,
    receipt_line_key: uuid.UUID,
    *,
    lock: bool = False,
) -> list[ProcurementLot]:
    stmt = (
        select(ProcurementLot)
        .where(
            ProcurementLot.project_id == project,
            ProcurementLot.receipt_id == receipt_id,
            ProcurementLot.receipt_line_key == receipt_line_key,
            ProcurementLot.status == "active",
        )
        .order_by(ProcurementLot.accepted_on, ProcurementLot.created_at, ProcurementLot.id)
        .limit(MAX_LINES)
    )
    return list(await session.scalars(stmt.with_for_update() if lock else stmt))


async def invoice_allocations(
    session: AsyncSession,
    project: uuid.UUID,
    invoice_id: uuid.UUID,
    *,
    root_order_id: uuid.UUID | None = None,
    line_key: uuid.UUID | None = None,
) -> list[ProcurementLotAllocation]:
    """The invoice's active (not yet released) allocations, oldest first."""
    released = select(ProcurementLotAllocation.releases_id).where(
        ProcurementLotAllocation.project_id == project,
        ProcurementLotAllocation.invoice_id == invoice_id,
        ProcurementLotAllocation.releases_id.is_not(None),
    )
    stmt = select(ProcurementLotAllocation).where(
        ProcurementLotAllocation.project_id == project,
        ProcurementLotAllocation.invoice_id == invoice_id,
        ProcurementLotAllocation.quantity > 0,
        ProcurementLotAllocation.id.notin_(released),
    )
    if root_order_id is not None:
        stmt = stmt.where(ProcurementLotAllocation.root_order_id == root_order_id)
    if line_key is not None:
        stmt = stmt.where(ProcurementLotAllocation.line_key == line_key)
    stmt = stmt.order_by(ProcurementLotAllocation.created_at, ProcurementLotAllocation.id).limit(
        MAX_LINES * 4
    )
    return list(await session.scalars(stmt))


async def lots_by_id(
    session: AsyncSession, project: uuid.UUID, ids: Iterable[uuid.UUID], *, lock: bool = False
) -> dict[uuid.UUID, ProcurementLot]:
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    stmt = (
        select(ProcurementLot)
        .where(ProcurementLot.project_id == project, ProcurementLot.id.in_(wanted))
        .order_by(ProcurementLot.id)
    )
    return {r.id: r for r in await session.scalars(stmt.with_for_update() if lock else stmt)}


# --- stock ledger ---------------------------------------------------------------------------------


async def lock_balances(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    pairs: Iterable[tuple[uuid.UUID, uuid.UUID]],
) -> dict[tuple[uuid.UUID, uuid.UUID], ProcurementStockBalance]:
    """Create missing balance rows, then lock every (store, item) pair in one stable order so two
    documents touching the same stores can never deadlock."""
    wanted = sorted(set(pairs), key=lambda p: (str(p[0]), str(p[1])))
    if not wanted:
        return {}
    await session.execute(
        insert(ProcurementStockBalance)
        .values(
            [
                {"organization_id": org, "project_id": project, "store_id": s, "item_id": i}
                for s, i in wanted
            ]
        )
        .on_conflict_do_nothing(constraint="uq_procurement_stock_balances_pair")
    )
    rows = await session.scalars(
        select(ProcurementStockBalance)
        .where(
            ProcurementStockBalance.project_id == project,
            tuple_(ProcurementStockBalance.store_id, ProcurementStockBalance.item_id).in_(wanted),
        )
        .order_by(ProcurementStockBalance.store_id, ProcurementStockBalance.item_id)
        .with_for_update()
    )
    return {(r.store_id, r.item_id): r for r in rows}


async def current_balances(
    session: AsyncSession, project: uuid.UUID, pairs: Iterable[tuple[uuid.UUID, uuid.UUID]]
) -> dict[tuple[uuid.UUID, uuid.UUID], ProcurementStockBalance]:
    wanted = sorted(set(pairs), key=lambda p: (str(p[0]), str(p[1])))
    if not wanted:
        return {}
    rows = await session.scalars(
        select(ProcurementStockBalance).where(
            ProcurementStockBalance.project_id == project,
            tuple_(ProcurementStockBalance.store_id, ProcurementStockBalance.item_id).in_(wanted),
        )
    )
    return {(r.store_id, r.item_id): r for r in rows}


def _signed(bucket: str) -> Any:
    return func.coalesce(
        func.sum(
            case(
                (
                    ProcurementStockMovement.bucket == bucket,
                    case(
                        (
                            ProcurementStockMovement.direction == "in",
                            ProcurementStockMovement.quantity,
                        ),
                        else_=-ProcurementStockMovement.quantity,
                    ),
                ),
                else_=0,
            )
        ),
        0,
    )


async def bucket_as_of(
    session: AsyncSession,
    project: uuid.UUID,
    store_id: uuid.UUID,
    item_id: uuid.UUID,
    bucket: str,
    on: date,
) -> Decimal:
    value = await session.scalar(
        select(_signed(bucket)).where(
            ProcurementStockMovement.project_id == project,
            ProcurementStockMovement.store_id == store_id,
            ProcurementStockMovement.item_id == item_id,
            ProcurementStockMovement.moved_on <= on,
        )
    )
    return Decimal(value or 0)


async def has_movements(
    session: AsyncSession, project: uuid.UUID, store_id: uuid.UUID, item_id: uuid.UUID
) -> bool:
    found = await session.scalar(
        select(ProcurementStockMovement.id)
        .where(
            ProcurementStockMovement.project_id == project,
            ProcurementStockMovement.store_id == store_id,
            ProcurementStockMovement.item_id == item_id,
        )
        .limit(1)
    )
    return found is not None


async def site_net_issued(
    session: AsyncSession, project: uuid.UUID, store_id: uuid.UUID, item_id: uuid.UUID
) -> Decimal:
    """Issued to site from this store less what came back (net of reversals): the most a site
    return may bring back."""
    signed = case(
        (ProcurementStockMovement.direction == "out", ProcurementStockMovement.quantity),
        else_=-ProcurementStockMovement.quantity,
    )
    value = await session.scalar(
        select(func.coalesce(func.sum(signed), 0))
        .join(
            ProcurementStockDocument,
            ProcurementStockDocument.id == ProcurementStockMovement.source_id,
        )
        .where(
            ProcurementStockMovement.project_id == project,
            ProcurementStockMovement.source_kind == "stock",
            ProcurementStockMovement.store_id == store_id,
            ProcurementStockMovement.item_id == item_id,
            ProcurementStockDocument.kind.in_(("issue", "site_return")),
        )
    )
    return Decimal(value or 0)


async def movements_of(
    session: AsyncSession, project: uuid.UUID, source_kind: str, source_id: uuid.UUID
) -> list[ProcurementStockMovement]:
    stmt = (
        select(ProcurementStockMovement)
        .where(
            ProcurementStockMovement.project_id == project,
            ProcurementStockMovement.source_kind == source_kind,
            ProcurementStockMovement.source_id == source_id,
            ProcurementStockMovement.entry == "post",
        )
        .order_by(ProcurementStockMovement.id)
        .limit(MAX_LINES * 4)
    )
    return list(await session.scalars(stmt))


async def reservations_of(
    session: AsyncSession,
    project: uuid.UUID,
    source_kind: str,
    source_id: uuid.UUID,
    *,
    lock: bool = False,
) -> list[ProcurementStockReservation]:
    stmt = (
        select(ProcurementStockReservation)
        .where(
            ProcurementStockReservation.project_id == project,
            ProcurementStockReservation.source_kind == source_kind,
            ProcurementStockReservation.source_id == source_id,
            ProcurementStockReservation.released_on.is_(None),
        )
        .order_by(
            ProcurementStockReservation.store_id,
            ProcurementStockReservation.item_id,
            ProcurementStockReservation.id,
        )
        .limit(MAX_LINES)
    )
    return list(await session.scalars(stmt.with_for_update() if lock else stmt))


async def balance_page(
    session: AsyncSession,
    project: uuid.UUID,
    as_of: date,
    *,
    store_id: uuid.UUID | None,
    item_id: uuid.UUID | None,
    after: tuple[uuid.UUID, uuid.UUID] | None,
    limit: int,
) -> list[tuple[uuid.UUID, uuid.UUID, Decimal, Decimal, Decimal]]:
    """(store, item, accepted, quarantine, rejected) as of the day, in (store, item) order."""
    M = ProcurementStockMovement
    stmt = select(
        M.store_id, M.item_id, _signed("accepted"), _signed("quarantine"), _signed("rejected")
    ).where(M.project_id == project, M.moved_on <= as_of)
    if store_id is not None:
        stmt = stmt.where(M.store_id == store_id)
    if item_id is not None:
        stmt = stmt.where(M.item_id == item_id)
    if after is not None:
        s, i = after
        stmt = stmt.where(or_(M.store_id > s, and_(M.store_id == s, M.item_id > i)))
    stmt = stmt.group_by(M.store_id, M.item_id).order_by(M.store_id, M.item_id).limit(limit + 1)
    return [
        (s, i, Decimal(a or 0), Decimal(q or 0), Decimal(r or 0))
        for s, i, a, q, r in await session.execute(stmt)
    ]


async def reserved_as_of(
    session: AsyncSession, project: uuid.UUID, as_of: date, pairs: list[tuple[uuid.UUID, uuid.UUID]]
) -> dict[tuple[uuid.UUID, uuid.UUID], Decimal]:
    if not pairs:
        return {}
    R = ProcurementStockReservation
    rows = await session.execute(
        select(R.store_id, R.item_id, func.sum(R.quantity))
        .where(
            R.project_id == project,
            tuple_(R.store_id, R.item_id).in_(pairs),
            R.reserved_on <= as_of,
            or_(R.released_on.is_(None), R.released_on > as_of),
        )
        .group_by(R.store_id, R.item_id)
    )
    return {(s, i): Decimal(q or 0) for s, i, q in rows}


async def movement_page(
    session: AsyncSession,
    project: uuid.UUID,
    start: date,
    end: date,
    *,
    store_id: uuid.UUID | None,
    item_id: uuid.UUID | None,
    after: tuple[date, uuid.UUID] | None,
    limit: int,
) -> list[ProcurementStockMovement]:
    M = ProcurementStockMovement
    stmt = select(M).where(M.project_id == project, M.moved_on >= start, M.moved_on <= end)
    if store_id is not None:
        stmt = stmt.where(M.store_id == store_id)
    if item_id is not None:
        stmt = stmt.where(M.item_id == item_id)
    if after is not None:
        v, i = after
        stmt = stmt.where(or_(M.moved_on < v, and_(M.moved_on == v, M.id < i)))
    stmt = stmt.order_by(M.moved_on.desc(), M.id.desc()).limit(limit + 1)
    return list(await session.scalars(stmt))


async def source_versions(
    session: AsyncSession, project: uuid.UUID, kind: str, ids: list[uuid.UUID]
) -> dict[uuid.UUID, int]:
    model: Any = {
        "receipt": ProcurementReceipt,
        "inspection": ProcurementInspection,
        "return": ProcurementReturn,
        "stock": ProcurementStockDocument,
    }[kind]
    if not ids:
        return {}
    rows = await session.execute(
        select(model.id, model.version).where(model.project_id == project, model.id.in_(ids))
    )
    return {i: v for i, v in rows}


# --- approvals ------------------------------------------------------------------------------------


async def pending_followup(
    session: AsyncSession, project: uuid.UUID, subject_id: uuid.UUID
) -> ProcurementApproval | None:
    return await session.scalar(
        select(ProcurementApproval).where(
            ProcurementApproval.project_id == project,
            ProcurementApproval.subject_id == subject_id,
            ProcurementApproval.state == "pending",
            ProcurementApproval.purpose != "approve",
        )
    )


async def decided_followup(
    session: AsyncSession, project: uuid.UUID, subject_id: uuid.UUID, purpose: str
) -> ProcurementApproval | None:
    return await session.scalar(
        select(ProcurementApproval)
        .where(
            ProcurementApproval.project_id == project,
            ProcurementApproval.subject_id == subject_id,
            ProcurementApproval.purpose == purpose,
            ProcurementApproval.state == "approved",
        )
        .order_by(ProcurementApproval.decided_at.desc().nulls_last(), ProcurementApproval.id.desc())
        .limit(1)
    )
