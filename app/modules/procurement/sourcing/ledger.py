"""Quantity reservations against approved sources and the requisition earmark.

* A requisition line's approved quantity is held by RFQ invitations and direct order lines; an
  award line's quantity by order lines. Each consumer line holds one reservation row; reserving
  again replaces its quantity. The source line's ``reserved`` column is changed only under the
  source document's and the line's row locks, in that order, and never exceeds the line.
* An approved requisition earmarks each line (obligation ``pr:{id}:{line_key}``). An approved order
  converts part of it into commitment (``convert``), a cancelled order line gives it back
  (``restore``), and closing or cancelling the requisition releases what is left. Figures are
  replaced at source, never added across stages.

Nothing here commits; callers run inside a keyed write or the approval applier.
"""

import uuid
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.procurement.common import obligations
from app.modules.procurement.common.base import Rc5Base
from app.modules.procurement.common.errors import (
    HiddenError,
    InvalidTransitionError,
    OverAllocationError,
)
from app.modules.procurement.common.money import ZERO, q2, q3
from app.modules.procurement.sourcing import repository as repo
from app.modules.procurement.sourcing.models import (
    ProcurementAward,
    ProcurementAwardLine,
    ProcurementRequisition,
    ProcurementRequisitionLine,
    ProcurementRfq,
    ProcurementSourceReservation,
)

OPEN_PR = repo.OPEN_PR


def pr_key(requisition_id: uuid.UUID, line_key: uuid.UUID) -> str:
    return f"pr:{requisition_id}:{line_key}"


async def _source_line(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    kind: str,
    source_id: uuid.UUID,
    line_key: uuid.UUID,
) -> tuple[
    ProcurementRequisition | ProcurementAward,
    ProcurementRequisitionLine | ProcurementAwardLine,
    bool,
]:
    """Lock the source document, then its line (stable order). The flag: may it be drawn on more."""
    doc: ProcurementRequisition | ProcurementAward | None
    line: ProcurementRequisitionLine | ProcurementAwardLine | None
    if kind == "requisition":
        doc = await repo.one(
            session, ProcurementRequisition, organization_id, project_id, source_id, lock=True
        )
        line = await repo.requisition_line(session, source_id, line_key, lock=True)
        open_ = doc is not None and doc.status in OPEN_PR
    elif kind == "award":
        doc = await repo.one(
            session, ProcurementAward, organization_id, project_id, source_id, lock=True
        )
        line = await repo.award_line(session, source_id, line_key, lock=True)
        open_ = doc is not None and doc.status == "approved"
    else:
        raise InvalidTransitionError("Unknown source kind.")
    if doc is None or line is None:
        raise HiddenError
    return doc, line, open_


async def reserve(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    *,
    kind: str,
    source_id: uuid.UUID,
    line_key: uuid.UUID,
    quantity: Decimal,
    consumer_kind: str,
    consumer_id: uuid.UUID,
    consumer_line_key: uuid.UUID,
) -> None:
    """Hold ``quantity`` of a source line for one consumer line (replacing what it held before).
    Refuses to hold more than the line has left (409 over_allocated)."""
    quantity = q3(Decimal(quantity))
    if quantity < 0:
        raise OverAllocationError("A reservation cannot be negative.")
    if quantity == 0:
        await release(
            session,
            organization_id,
            project_id,
            consumer_kind=consumer_kind,
            consumer_id=consumer_id,
            consumer_line_key=consumer_line_key,
            only_source=(kind, source_id, line_key),
        )
        return
    doc, line, open_ = await _source_line(
        session, organization_id, project_id, kind, source_id, line_key
    )
    held = await repo.reservation(
        session,
        project_id,
        source_kind=kind,
        source_id=source_id,
        line_key=line_key,
        consumer_kind=consumer_kind,
        consumer_id=consumer_id,
        consumer_line_key=consumer_line_key,
    )
    current = Decimal(line.reserved)
    before = held.quantity if held is not None else ZERO
    total = current - before + quantity
    if quantity > before and not open_:
        raise InvalidTransitionError("Only an approved, open source can be drawn on.")
    if total > Decimal(line.quantity):
        raise OverAllocationError(
            "The quantity exceeds what remains of the approved source line.",
            details=[
                {
                    "line_key": str(line_key),
                    "remaining": str(Decimal(line.quantity) - current + before),
                }
            ],
        )
    if held is None:
        session.add(
            ProcurementSourceReservation(
                organization_id=organization_id,
                project_id=project_id,
                source_kind=kind,
                source_id=source_id,
                line_key=line_key,
                consumer_kind=consumer_kind,
                consumer_id=consumer_id,
                consumer_line_key=consumer_line_key,
                quantity=quantity,
            )
        )
    else:
        held.quantity = quantity
    line.reserved = total
    await session.flush()
    if isinstance(doc, ProcurementRequisition):
        await derive_requisition_status(session, doc)


async def release(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    *,
    consumer_kind: str,
    consumer_id: uuid.UUID,
    consumer_line_key: uuid.UUID | None = None,
    only_source: tuple[str, uuid.UUID, uuid.UUID] | None = None,
) -> None:
    """Give back everything a consumer (or one of its lines) holds. Idempotent."""
    rows = await repo.reservations_of_consumer(
        session, project_id, consumer_kind, consumer_id, consumer_line_key
    )
    touched: dict[uuid.UUID, ProcurementRequisition] = {}
    for r in rows:
        if only_source is not None and (r.source_kind, r.source_id, r.line_key) != only_source:
            continue
        doc, line, _ = await _source_line(
            session, organization_id, project_id, r.source_kind, r.source_id, r.line_key
        )
        line.reserved = max(ZERO, Decimal(line.reserved) - Decimal(r.quantity))
        if isinstance(doc, ProcurementRequisition):
            touched[doc.id] = doc
        await session.delete(r)
    await session.flush()
    for doc in touched.values():
        await derive_requisition_status(session, doc)


async def derive_requisition_status(session: AsyncSession, doc: ProcurementRequisition) -> None:
    """approved / partial / fulfilled follow what is held; the version does not move (no new
    content), so references bound to the requisition stay valid."""
    if doc.status not in OPEN_PR:
        return
    lines = await repo.requisition_lines(session, doc.id)
    reserved = sum((Decimal(x.reserved) for x in lines), ZERO)
    if lines and all(Decimal(x.reserved) >= Decimal(x.quantity) for x in lines):
        status = "fulfilled"
    elif reserved > 0:
        status = "partial"
    else:
        status = "approved"
    if status != doc.status:
        doc.status = status
        await index_requisition(session, doc, lines)


async def index_requisition(
    session: AsyncSession, doc: ProcurementRequisition, lines: list[ProcurementRequisitionLine]
) -> None:
    open_earmark = ZERO
    if doc.status in OPEN_PR:
        open_earmark = sum((Decimal(x.amount) - Decimal(x.converted) for x in lines), ZERO)
    await Rc5Base(session).index(
        None,
        kind="requisition",
        id=doc.id,
        organization_id=doc.organization_id,
        project_id=doc.project_id,
        reference=doc.reference,
        label=doc.justification[:200],
        status=doc.status,
        version=doc.version,
        event_on=doc.requested_on,
        due_on=min((x.needed_on for x in lines), default=None),
        item_ids=[x.item_id for x in lines],
        store_ids=[x.store_id for x in lines if x.store_id],
        department_ids=[x.department_id for x in lines],
        amount=Decimal(doc.estimated_total),
        open_amount=open_earmark,
        search=[doc.reference, doc.justification],
        created_by=doc.created_by,
        submitted_by=doc.submitted_by,
        approval_id=doc.approval_id,
        previous_id=doc.previous_id,
    )


# --- the earmark ----------------------------------------------------------------------------------


def _portion(
    doc: ProcurementRequisition,
    line: ProcurementRequisitionLine,
    earmarked: Decimal,
    *,
    closed: bool = False,
) -> obligations.Portion:
    return obligations.Portion(
        obligation_key=pr_key(doc.id, line.line_key),
        source_kind="requisition",
        source_id=doc.id,
        source_version=doc.version,
        line_key=line.line_key,
        department_id=line.department_id,
        cost_center_id=line.cost_center_id,
        cost_code_id=line.cost_code_id,
        budget_plan_id=line.budget_plan_id,
        budget_line_key=line.budget_line_key,
        budget_month=line.budget_month,
        planned=Decimal(line.amount),
        earmarked=max(ZERO, earmarked),
        expected_on=line.needed_on,
        links=[{"kind": "requisition", "id": str(doc.id), "line_key": str(line.line_key)}],
        closed=closed,
    )


async def earmark(
    session: AsyncSession,
    doc: ProcurementRequisition,
    lines: list[ProcurementRequisitionLine],
    actor_id: uuid.UUID | None,
) -> None:
    for line in lines:
        await obligations.put(
            session,
            doc.organization_id,
            doc.project_id,
            _portion(doc, line, Decimal(line.amount) - Decimal(line.converted)),
            event="requisition.approved",
            actor_id=actor_id,
        )


async def release_earmark(
    session: AsyncSession,
    doc: ProcurementRequisition,
    lines: list[ProcurementRequisitionLine],
    actor_id: uuid.UUID | None,
    event: str,
) -> None:
    """Close the unconverted rest of every line; converted amounts stay with their orders."""
    for line in lines:
        current = await obligations.get(session, doc.project_id, pr_key(doc.id, line.line_key))
        if current is None:
            continue
        await obligations.put(
            session,
            doc.organization_id,
            doc.project_id,
            _portion(doc, line, ZERO, closed=True),
            event=event,
            actor_id=actor_id,
        )


async def convert(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    *,
    requisition_id: uuid.UUID,
    line_key: uuid.UUID,
    quantity: Decimal,
    order_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    restore: bool = False,
) -> Decimal:
    """Move the earmark of ``quantity`` of a requisition line into (or, ``restore``, back from) an
    order's commitment, pro rata to the line's estimated amount. Returns the amount moved."""
    doc = await repo.one(
        session, ProcurementRequisition, organization_id, project_id, requisition_id, lock=True
    )
    if doc is None:
        raise HiddenError
    line = await repo.requisition_line(session, requisition_id, line_key, lock=True)
    if line is None:
        raise HiddenError
    quantity = q3(Decimal(quantity))
    if quantity < 0:
        raise OverAllocationError("A quantity cannot be negative.")
    amount = Decimal(line.amount)
    portion = (
        q2(amount * min(quantity, Decimal(line.quantity)) / Decimal(line.quantity))
        if line.quantity
        else ZERO
    )
    converted = Decimal(line.converted)
    if restore:
        if doc.status not in OPEN_PR:  # closed or cancelled: nothing is earmarked any more
            return ZERO
        moved = min(portion, converted)
        line.converted = converted - moved
    else:
        if doc.status not in OPEN_PR:
            raise InvalidTransitionError("The requisition is no longer open.")
        moved = min(portion, amount - converted)
        line.converted = converted + moved
    await session.flush()
    p = _portion(doc, line, amount - Decimal(line.converted))
    p.links = [
        *p.links,
        {"kind": "order", "id": str(order_id), "amount": str(moved), "restore": restore},
    ]
    await obligations.put(
        session,
        organization_id,
        project_id,
        p,
        event="earmark.restored" if restore else "earmark.converted",
        actor_id=actor_id,
    )
    return moved


# --- RFQ holdings ---------------------------------------------------------------------------------


async def sync_rfq(session: AsyncSession, rfq: ProcurementRfq) -> None:
    """What an RFQ holds of each requisition line: the invited quantity while the tender is open
    or closed without an approved award; once an award is approved, only what live awards hold
    (the unawarded rest returns to the requisition); nothing once it is cancelled or rejected."""
    org, project = rfq.organization_id, rfq.project_id
    if rfq.status in ("cancelled", "rejected"):
        await release(session, org, project, consumer_kind="rfq", consumer_id=rfq.id)
        return
    lines = await repo.rfq_lines(session, rfq.id)
    awarded: dict[uuid.UUID, Decimal] | None = None
    if rfq.status == "closed" and await repo.has_approved_award(session, project, rfq.id):
        awarded, _ = await repo.awarded_by_invitation(session, project, rfq.id, None)
    for line in lines:
        qty = Decimal(line.quantity) if awarded is None else awarded.get(line.line_key, ZERO)
        await reserve(
            session,
            org,
            project,
            kind="requisition",
            source_id=line.requisition_id,
            line_key=line.requisition_line_key,
            quantity=qty,
            consumer_kind="rfq",
            consumer_id=rfq.id,
            consumer_line_key=line.line_key,
        )
