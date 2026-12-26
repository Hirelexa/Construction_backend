"""Domain effects shared by the orders service and the cross-domain interface: the order's
obligation portions, the stock ledger and the invoiceable lots. Nothing here commits.

Obligation portions (``common/obligations.py``): one per order chain line, keyed
``po:{root_order_id}:{line_key}``. For an original order the root is the order itself, so the key is
``po:{order_id}:{line_key}``; a replacement keeps the chain's key, which is how it switches the
remaining balance without counting the line twice. The order sets ``committed`` once on approval
(an amendment replaces it with the new gross less what was already consumed); receipt acceptance
raises ``unbilled`` *within* committed (never extra commitment); the payables domain moves billed
value from committed to consumed through the same key when an invoice posts, after
``allocate_lots`` has refreshed ``unbilled``.
"""

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.procurement.common import obligations
from app.modules.procurement.common.errors import OverAllocationError
from app.modules.procurement.common.money import ZERO, q2
from app.modules.procurement.common.obligations import Portion
from app.modules.procurement.orders import repository as repo
from app.modules.procurement.orders.models import (
    ProcurementLot,
    ProcurementOrder,
    ProcurementOrderLine,
    ProcurementStockBalance,
    ProcurementStockMovement,
    ProcurementStockReservation,
)


def po_key(root_order_id: uuid.UUID, line_key: uuid.UUID) -> str:
    return f"po:{root_order_id}:{line_key}"


def unit_value(line: ProcurementOrderLine) -> Decimal:
    """Gross value of one unit of the line (tax and charges spread evenly)."""
    return line.gross / line.quantity if line.quantity > 0 else ZERO


def unbilled_qty(line: ProcurementOrderLine) -> Decimal:
    return max(ZERO, line.accepted - line.returned_accepted - line.billed)


def portion_of(row: Any) -> Portion:
    """The portion as it stands (every figure), to replace only what this domain owns."""
    return Portion(
        obligation_key=row.obligation_key,
        source_kind=row.source_kind,
        source_id=row.source_id,
        source_version=row.source_version,
        line_key=row.line_key,
        vendor_id=row.vendor_id,
        department_id=row.department_id,
        cost_center_id=row.cost_center_id,
        cost_code_id=row.cost_code_id,
        budget_plan_id=row.budget_plan_id,
        budget_line_key=row.budget_line_key,
        budget_month=row.budget_month,
        timing=row.timing,
        planned=row.planned,
        earmarked=row.earmarked,
        committed=row.committed,
        consumed=row.consumed,
        unbilled=row.unbilled,
        payable=row.payable,
        recorded=row.recorded,
        cleared=row.cleared,
        future_cash=row.future_cash,
        expected_on=row.expected_on,
        due_on=row.due_on,
        cash_id=row.cash_id,
        links=list(row.links or []),
        closed=row.closed,
    )


def line_links(order: ProcurementOrder, line: ProcurementOrderLine) -> list[dict[str, Any]]:
    links: list[dict[str, Any]] = [
        {
            "kind": "order",
            "id": str(order.id),
            "version": order.version,
            "line_key": str(line.line_key),
        },
        {
            "kind": "requisition",
            "id": str(line.requisition_id),
            "version": line.requisition_version,
            "line_key": str(line.requisition_line_key),
        },
    ]
    if line.award_id is not None:
        links.append(
            {
                "kind": "award",
                "id": str(line.award_id),
                "version": line.award_version or 1,
                "line_key": str(line.award_line_key),
            }
        )
    return links


async def put_commitment(
    session: AsyncSession,
    order: ProcurementOrder,
    line: ProcurementOrderLine,
    *,
    committed: Decimal | None,
    event: str,
    actor_id: uuid.UUID | None,
    closed: bool = False,
) -> None:
    """Replace the line portion's commitment (``None`` keeps it) and refresh what follows from it:
    unbilled within committed and the remaining future cash. Consumption and cash figures written by
    payables are kept as they are."""
    key = po_key(order.root_id, line.line_key)
    row = await obligations.get(session, order.project_id, key)
    if row is None:
        p = Portion(
            obligation_key=key,
            source_kind="order",
            source_id=order.id,
            source_version=order.version,
        )
    else:
        p = portion_of(row)
    if committed is not None:
        p.committed = max(ZERO, committed)
    p.source_kind, p.source_id, p.source_version = "order", order.id, order.version
    p.line_key, p.vendor_id = line.line_key, order.vendor_id
    p.department_id, p.cost_center_id, p.cost_code_id = (
        line.department_id,
        line.cost_center_id,
        line.cost_code_id,
    )
    p.budget_plan_id, p.budget_line_key, p.budget_month = (
        line.budget_plan_id,
        line.budget_line_key,
        line.budget_month,
    )
    p.planned = line.gross
    p.unbilled = min(p.committed, q2(unit_value(line) * unbilled_qty(line)))
    p.future_cash = p.committed
    p.expected_on = line.delivery_on
    p.links = line_links(order, line)
    p.closed = closed
    await obligations.put(
        session, order.organization_id, order.project_id, p, event=event, actor_id=actor_id
    )


async def refresh_unbilled(
    session: AsyncSession,
    order: ProcurementOrder,
    line: ProcurementOrderLine,
    *,
    event: str,
    actor_id: uuid.UUID | None,
) -> None:
    """Acceptance, return or billing moved: recompute unbilled within the commitment (no-op before
    the order's commitment exists)."""
    key = po_key(order.root_id, line.line_key)
    row = await obligations.get(session, order.project_id, key)
    if row is None:
        return
    p = portion_of(row)
    p.source_kind, p.source_id, p.source_version = "order", order.id, order.version
    p.unbilled = min(p.committed, q2(unit_value(line) * unbilled_qty(line)))
    await obligations.put(
        session, order.organization_id, order.project_id, p, event=event, actor_id=actor_id
    )


def refresh_order_status(order: ProcurementOrder, lines: list[ProcurementOrderLine]) -> None:
    """Child events derive partial / fulfilled for an issued order (no version change)."""
    if order.status not in ("issued", "partial", "fulfilled"):
        return
    if lines and all(ln.delivered - ln.reopened >= ln.quantity for ln in lines):
        order.status = "fulfilled"
    elif any(ln.delivered > 0 for ln in lines):
        order.status = "partial"
    else:
        order.status = "issued"


# --- stock ledger ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Move:
    store_id: uuid.UUID
    item_id: uuid.UUID
    bucket: str  # accepted | quarantine | rejected
    direction: str  # in | out
    quantity: Decimal
    line_key: uuid.UUID  # the source document's line
    leg: str | None = None
    pair: str | None = None  # moves with the same pair tag are linked transfer legs


class Ledger:
    """Posts balanced, idempotent movements for one source document under locks taken in one stable
    (store, item) order, refusing any negative bucket (now or as of the movement's day)."""

    def __init__(
        self,
        session: AsyncSession,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        actor_id: uuid.UUID | None,
    ) -> None:
        self.session = session
        self.org = organization_id
        self.project = project_id
        self.actor = actor_id
        self.balances: dict[tuple[uuid.UUID, uuid.UUID], ProcurementStockBalance] = {}

    async def lock(self, pairs: list[tuple[uuid.UUID, uuid.UUID]]) -> None:
        """Callers lock every pair a document touches once, up front (stable order inside)."""
        missing = [p for p in pairs if p not in self.balances]
        if missing:
            self.balances.update(
                await repo.lock_balances(self.session, self.org, self.project, missing)
            )

    def _bal(self, store_id: uuid.UUID, item_id: uuid.UUID) -> ProcurementStockBalance:
        return self.balances[(store_id, item_id)]

    async def post(
        self,
        moves: list[Move],
        *,
        on: date,
        source_kind: str,
        source_id: uuid.UUID,
        source_version: int,
    ) -> list[ProcurementStockMovement]:
        await self.lock([(m.store_id, m.item_id) for m in moves])
        pairs: dict[str, uuid.UUID] = {}
        out: list[ProcurementStockMovement] = []
        # outs first so a document can never borrow from its own incoming quantity
        for mv in sorted(
            moves, key=lambda x: (x.direction != "out", str(x.store_id), str(x.item_id))
        ):
            if mv.quantity <= 0:
                continue
            bal = self._bal(mv.store_id, mv.item_id)
            if mv.direction == "out":
                await self._check_out(bal, mv.bucket, mv.quantity, on)
            setattr(
                bal,
                mv.bucket,
                getattr(bal, mv.bucket) + (mv.quantity if mv.direction == "in" else -mv.quantity),
            )
            pair_id = pairs.setdefault(mv.pair, uuid.uuid4()) if mv.pair else None
            row = ProcurementStockMovement(
                organization_id=self.org,
                project_id=self.project,
                store_id=mv.store_id,
                item_id=mv.item_id,
                moved_on=on,
                bucket=mv.bucket,
                direction=mv.direction,
                quantity=mv.quantity,
                source_kind=source_kind,
                source_id=source_id,
                source_version=source_version,
                source_line_key=mv.line_key,
                entry="post",
                leg=mv.leg,
                pair_id=pair_id,
                actor_id=self.actor,
            )
            self.session.add(row)
            out.append(row)
        await self.session.flush()
        return out

    async def reverse(
        self, originals: list[ProcurementStockMovement], *, on: date, source_version: int
    ) -> list[ProcurementStockMovement]:
        """Compensate each original movement once (an opposite row linked by ``reverses_id``)."""
        await self.lock([(m.store_id, m.item_id) for m in originals])
        out: list[ProcurementStockMovement] = []
        pairs: dict[uuid.UUID, uuid.UUID] = {}
        for mv in sorted(
            originals, key=lambda x: (x.direction != "in", str(x.store_id), str(x.item_id))
        ):
            direction = "out" if mv.direction == "in" else "in"
            bal = self._bal(mv.store_id, mv.item_id)
            if direction == "out":
                await self._check_out(bal, mv.bucket, mv.quantity, on)
            setattr(
                bal,
                mv.bucket,
                getattr(bal, mv.bucket) + (mv.quantity if direction == "in" else -mv.quantity),
            )
            row = ProcurementStockMovement(
                organization_id=self.org,
                project_id=self.project,
                store_id=mv.store_id,
                item_id=mv.item_id,
                moved_on=on,
                bucket=mv.bucket,
                direction=direction,
                quantity=mv.quantity,
                source_kind=mv.source_kind,
                source_id=mv.source_id,
                source_version=source_version,
                source_line_key=mv.source_line_key,
                entry="reverse",
                leg=mv.leg,
                pair_id=pairs.setdefault(mv.pair_id, uuid.uuid4()) if mv.pair_id else None,
                reverses_id=mv.id,
                actor_id=self.actor,
            )
            self.session.add(row)
            out.append(row)
        await self.session.flush()
        return out

    async def _check_out(
        self, bal: ProcurementStockBalance, bucket: str, quantity: Decimal, on: date
    ) -> None:
        free = getattr(bal, bucket) - (bal.reserved if bucket == "accepted" else ZERO)
        if free < quantity:
            raise OverAllocationError(
                "Not enough stock in that bucket: balances cannot go negative."
            )
        as_of = await repo.bucket_as_of(
            self.session, self.project, bal.store_id, bal.item_id, bucket, on
        )
        if as_of < quantity:
            raise OverAllocationError(f"Not enough stock in that bucket on {on.isoformat()}.")

    # --- the reserved bucket ----------------------------------------------------------------------

    async def reserve(
        self,
        *,
        store_id: uuid.UUID,
        item_id: uuid.UUID,
        quantity: Decimal,
        source_kind: str,
        source_id: uuid.UUID,
        line_key: uuid.UUID,
        on: date,
    ) -> None:
        await self.lock([(store_id, item_id)])
        bal = self._bal(store_id, item_id)
        if bal.accepted - bal.reserved < quantity:
            raise OverAllocationError("Not enough available stock to hold for this document.")
        bal.reserved += quantity
        self.session.add(
            ProcurementStockReservation(
                organization_id=self.org,
                project_id=self.project,
                store_id=store_id,
                item_id=item_id,
                quantity=quantity,
                source_kind=source_kind,
                source_id=source_id,
                source_line_key=line_key,
                reserved_on=on,
            )
        )
        await self.session.flush()

    async def release(
        self, *, source_kind: str, source_id: uuid.UUID, on: date, reason: str
    ) -> None:
        held = await repo.reservations_of(
            self.session, self.project, source_kind, source_id, lock=True
        )
        if not held:
            return
        await self.lock([(r.store_id, r.item_id) for r in held])
        for r in held:
            bal = self._bal(r.store_id, r.item_id)
            bal.reserved = max(ZERO, bal.reserved - r.quantity)
            r.released_on, r.release_reason = on, reason
        await self.session.flush()


# --- lots -----------------------------------------------------------------------------------------


def lot_available(lot: ProcurementLot) -> Decimal:
    return max(ZERO, lot.accepted - lot.returned - lot.billed)


def new_lot(
    order: ProcurementOrder,
    line_key: uuid.UUID,
    *,
    receipt_id: uuid.UUID,
    receipt_line_key: uuid.UUID,
    inspection_id: uuid.UUID | None,
    accepted_on: date,
    quantity: Decimal,
) -> ProcurementLot:
    return ProcurementLot(
        organization_id=order.organization_id,
        project_id=order.project_id,
        root_order_id=order.root_id,
        order_id=order.id,
        line_key=line_key,
        receipt_id=receipt_id,
        receipt_line_key=receipt_line_key,
        inspection_id=inspection_id,
        source_id=inspection_id or receipt_id,
        accepted_on=accepted_on,
        accepted=quantity,
    )
