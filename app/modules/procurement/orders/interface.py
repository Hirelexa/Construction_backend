"""What other procurement domains may import from orders (typed facts and the lot allocation
ledger). Every function is scoped by organization and project and never commits.

Payables (C) uses it like this when an invoice posts: ``order_facts`` (effective version of the
chain, per line the ordered / accepted / returned / billed / remaining position and the line's
``obligation_key``), ``invoiceable_lots`` for the match, then ``allocate_lots`` under lock (which
refreshes the portion's ``unbilled``); C then replaces ``committed``/``consumed`` of
``obligation_key`` itself. ``release_allocations`` on invoice reversal or cancellation.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.procurement.common.errors import OverAllocationError
from app.modules.procurement.common.money import ZERO
from app.modules.procurement.orders import effects
from app.modules.procurement.orders import repository as repo
from app.modules.procurement.orders.models import (
    ProcurementLotAllocation,
    ProcurementOrder,
    ProcurementOrderLine,
)

INVOICEABLE = ("issued", "partial", "fulfilled", "closed")


@dataclass
class OrderLineFacts:
    line_key: uuid.UUID
    item_id: uuid.UUID
    nature: str
    quantity: Decimal
    rate: Decimal
    discount: Decimal
    tax_rate: Decimal
    gross: Decimal
    ordered: Decimal
    received: Decimal  # delivered on posted receipts (damaged included)
    accepted: Decimal
    rejected: Decimal  # rejected at inspection plus damaged at the gate
    returned: Decimal  # returned to the supplier from the accepted bucket
    billed: Decimal
    remaining: Decimal  # still deliverable
    dims: dict[str, Any]
    store_id: uuid.UUID | None
    # additions beyond the brief (defaults keep the positional contract)
    obligation_key: str = ""
    unit: str = ""
    tax_code: str | None = None
    freight: Decimal = ZERO
    other: Decimal = ZERO
    requisition_id: uuid.UUID | None = None
    requisition_line_key: uuid.UUID | None = None


@dataclass
class OrderFacts:
    id: uuid.UUID
    version: int
    vendor_id: uuid.UUID
    status: str
    reference: str
    gross: Decimal
    lines: list[OrderLineFacts]
    terms: list[dict[str, Any]]
    root_id: uuid.UUID | None = None
    department_ids: list[uuid.UUID] = field(default_factory=list)
    ordered_on: date | None = None


@dataclass
class Lot:
    lot_id: uuid.UUID
    order_id: uuid.UUID
    line_key: uuid.UUID
    receipt_id: uuid.UUID
    inspection_id: uuid.UUID | None
    accepted_on: date
    accepted: Decimal
    returned: Decimal
    billed: Decimal
    available: Decimal


def dims_of(line: ProcurementOrderLine) -> dict[str, Any]:
    out: dict[str, Any] = {
        "department_id": line.department_id,
        "cost_code_id": line.cost_code_id,
        "cost_center_id": line.cost_center_id,
        "budget_plan_id": line.budget_plan_id,
        "budget_line_key": line.budget_line_key,
        "budget_month": line.budget_month.strftime("%Y-%m"),
    }
    if line.wbs_id is not None:
        out["wbs_id"] = line.wbs_id
    if line.boq_line_id is not None:
        out["boq_line_id"] = line.boq_line_id
    return out


def line_facts(order: ProcurementOrder, ln: ProcurementOrderLine) -> OrderLineFacts:
    return OrderLineFacts(
        line_key=ln.line_key,
        item_id=ln.item_id,
        nature=ln.nature,
        quantity=ln.quantity,
        rate=ln.rate,
        discount=ln.discount,
        tax_rate=ln.tax_rate,
        gross=ln.gross,
        ordered=ln.quantity,
        received=ln.delivered,
        accepted=ln.accepted,
        rejected=ln.rejected + ln.damaged,
        returned=ln.returned_accepted,
        billed=ln.billed,
        remaining=max(ZERO, ln.quantity + ln.reopened - ln.delivered),
        dims=dims_of(ln),
        store_id=ln.store_id,
        obligation_key=effects.po_key(order.root_id, ln.line_key),
        unit=ln.unit,
        tax_code=ln.tax_code,
        freight=ln.freight,
        other=ln.other,
        requisition_id=ln.requisition_id,
        requisition_line_key=ln.requisition_line_key,
    )


async def order_facts(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    order_id: uuid.UUID,
    *,
    lock: bool = False,
) -> OrderFacts | None:
    """The version of the order chain now in force (a superseded id resolves to its issued
    replacement); only issued, partial, fulfilled or closed orders."""
    order = await repo.effective_order(session, org, project, order_id, lock=lock)
    if order is None or order.status not in INVOICEABLE:
        return None
    lines = await repo.order_lines(session, project, order.id, lock=lock)
    terms = await repo.order_terms(session, project, order.id)
    return OrderFacts(
        id=order.id,
        version=order.version,
        vendor_id=order.vendor_id,
        status=order.status,
        reference=order.reference,
        gross=order.gross,
        lines=[line_facts(order, ln) for ln in lines],
        terms=[
            {"term_key": t.term_key, "kind": t.kind, "amount": t.amount, "due_on": t.due_on}
            for t in terms
        ],
        root_id=order.root_id,
        department_ids=list(order.department_ids or []),
        ordered_on=order.ordered_on,
    )


async def _root(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, order_id: uuid.UUID
) -> ProcurementOrder | None:
    return await repo.load(session, ProcurementOrder, org, project, order_id)


def _lot(lot: Any) -> Lot:
    return Lot(
        lot_id=lot.id,
        order_id=lot.order_id,
        line_key=lot.line_key,
        receipt_id=lot.receipt_id,
        inspection_id=lot.inspection_id,
        accepted_on=lot.accepted_on,
        accepted=lot.accepted,
        returned=lot.returned,
        billed=lot.billed,
        available=effects.lot_available(lot),
    )


async def invoiceable_lots(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    order_id: uuid.UUID,
    line_key: uuid.UUID,
) -> list[Lot]:
    """Accepted lots of the order chain line, oldest first (rejected stock is never a lot)."""
    order = await _root(session, org, project, order_id)
    if order is None:
        return []
    return [_lot(x) for x in await repo.lots_of_line(session, project, order.root_id, line_key)]


async def allocate_lots(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    *,
    invoice_id: uuid.UUID,
    invoice_version: int,
    order_id: uuid.UUID,
    line_key: uuid.UUID,
    quantity: Decimal,
) -> list[tuple[uuid.UUID, Decimal]]:
    """Allocate ``quantity`` to the line's lots oldest first, under row locks in a stable order,
    appending to the ledger. Refuses over-billing. Idempotent per invoice version and line: the same
    version gets its existing allocation back; a new version releases the old one first."""
    if quantity <= 0:
        raise OverAllocationError("The quantity to bill must be positive.")
    base = await _root(session, org, project, order_id)
    if base is None:
        raise OverAllocationError("The order is not available for billing.")
    effective = await repo.effective_order(session, org, project, base.id, lock=True)
    if effective is None or effective.status not in INVOICEABLE:
        raise OverAllocationError("The order is not available for billing.")
    root = effective.root_id
    existing = await repo.invoice_allocations(
        session, project, invoice_id, root_order_id=root, line_key=line_key
    )
    if existing:
        if (
            all(a.invoice_version == invoice_version for a in existing)
            and sum((a.quantity for a in existing), ZERO) == quantity
        ):
            return [(a.lot_id, a.quantity) for a in existing]
        await _release(session, org, project, existing)
    lots = await repo.lots_of_line(session, project, root, line_key, lock=True)
    if sum((effects.lot_available(x) for x in lots), ZERO) < quantity:
        raise OverAllocationError("More than the accepted, unreturned and unbilled quantity.")
    lines = {
        ln.line_key: ln for ln in await repo.order_lines(session, project, effective.id, lock=True)
    }
    line = lines.get(line_key)
    if line is None:
        raise OverAllocationError("The order line is not in the order's current version.")
    left, out = quantity, []
    for lot in lots:
        if left <= 0:
            break
        take = min(left, effects.lot_available(lot))
        if take <= 0:
            continue
        lot.billed += take
        session.add(
            ProcurementLotAllocation(
                organization_id=org,
                project_id=project,
                lot_id=lot.id,
                invoice_id=invoice_id,
                invoice_version=invoice_version,
                root_order_id=root,
                line_key=line_key,
                quantity=take,
            )
        )
        out.append((lot.id, take))
        left -= take
    line.billed += quantity
    await session.flush()
    await effects.refresh_unbilled(
        session, effective, line, event="invoice_allocated", actor_id=None
    )
    return out


async def _release(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    allocations: list[ProcurementLotAllocation],
) -> None:
    lots = await repo.lots_by_id(session, project, [a.lot_id for a in allocations], lock=True)
    per_line: dict[tuple[uuid.UUID, uuid.UUID], Decimal] = {}
    for a in sorted(allocations, key=lambda x: x.id):
        lot = lots[a.lot_id]
        lot.billed = max(ZERO, lot.billed - a.quantity)
        session.add(
            ProcurementLotAllocation(
                organization_id=org,
                project_id=project,
                lot_id=a.lot_id,
                invoice_id=a.invoice_id,
                invoice_version=a.invoice_version,
                root_order_id=a.root_order_id,
                line_key=a.line_key,
                quantity=-a.quantity,
                releases_id=a.id,
            )
        )
        k = (a.root_order_id, a.line_key)
        per_line[k] = per_line.get(k, ZERO) + a.quantity
    await session.flush()
    for (root, lk), q in sorted(per_line.items(), key=lambda x: (str(x[0][0]), str(x[0][1]))):
        order = await repo.effective_order(session, org, project, root, lock=True)
        if order is None:
            continue
        line = next(
            (
                ln
                for ln in await repo.order_lines(session, project, order.id, lock=True)
                if ln.line_key == lk
            ),
            None,
        )
        if line is None:
            continue
        line.billed = max(ZERO, line.billed - q)
        await session.flush()
        await effects.refresh_unbilled(
            session, order, line, event="invoice_released", actor_id=None
        )


async def release_allocations(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, *, invoice_id: uuid.UUID
) -> None:
    """Undo every active allocation of the invoice (reversal or cancellation): appended releases,
    lots and order lines billable again. Idempotent."""
    existing = await repo.invoice_allocations(session, project, invoice_id)
    if existing:
        await _release(session, org, project, existing)


async def advance_terms(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, order_id: uuid.UUID
) -> list[dict[str, Any]]:
    """Advance and milestone terms of the order version in force. ``approved_advance_ids`` is left
    empty here: advances are owned (and their approval known) by payables."""
    order = await repo.effective_order(session, org, project, order_id)
    if order is None or order.status not in ("approved", *INVOICEABLE):
        return []
    return [
        {
            "term_key": t.term_key,
            "kind": t.kind,
            "amount": t.amount,
            "due_on": t.due_on,
            "approved_advance_ids": [],
        }
        for t in await repo.order_terms(session, project, order.id)
        if t.kind in ("advance", "milestone")
    ]


__all__ = [
    "Lot",
    "OrderFacts",
    "OrderLineFacts",
    "advance_terms",
    "allocate_lots",
    "invoiceable_lots",
    "order_facts",
    "release_allocations",
]
