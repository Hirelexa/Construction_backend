# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""What other procurement domains may use from sourcing: typed readers of approved masters and
sources, and the atomic quantity and earmark functions. Everything is scoped by organization and
project; nothing here commits (the caller's keyed write or approval applier does)."""

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.procurement.sourcing import ledger
from app.modules.procurement.sourcing import repository as repo
from app.modules.procurement.sourcing import support as sup
from app.modules.procurement.sourcing.models import (
    ProcurementAward,
    ProcurementBeneficiary,
    ProcurementItem,
    ProcurementReference,
    ProcurementRequisition,
    ProcurementRequisitionLine,
    ProcurementStore,
    ProcurementVendor,
)
from app.modules.procurement.sourcing.svc_beneficiary import masked


@dataclass(frozen=True)
class VendorFacts:
    id: uuid.UUID
    version: int
    status: str
    code: str
    legal_name: str
    payment_days: int
    active: bool
    party_id: uuid.UUID | None = (
        None  # the organization-wide identity (invoice numbers are unique per party)
    )


@dataclass(frozen=True)
class BeneficiaryFacts:
    id: uuid.UUID
    vendor_id: uuid.UUID
    version: int
    status: str
    label_masked: str
    verified: bool


@dataclass(frozen=True)
class ItemFacts:
    id: uuid.UUID
    version: int
    code: str
    name: str
    nature: Literal["material", "service"]
    base_uom: str
    tax_code_id: uuid.UUID | None
    qc_required: bool
    active: bool
    reorder_level: Decimal | None = None  # None for services (they hold no stock)


@dataclass(frozen=True)
class StoreFacts:
    id: uuid.UUID
    version: int
    code: str
    name: str
    active: bool
    custodian_id: uuid.UUID


@dataclass(frozen=True)
class PolicyFacts:
    id: uuid.UUID
    version: int
    quote_minimum: int
    require_qc: bool
    allow_direct: bool
    allow_non_po: bool
    price_tolerance: Decimal
    quantity_tolerance: Decimal
    min_approval: Decimal
    reminder_days: int


@dataclass(frozen=True)
class SourceLine:
    kind: Literal["requisition", "award"]
    id: uuid.UUID
    version: int
    line_key: uuid.UUID
    item_id: uuid.UUID
    vendor_id: uuid.UUID | None
    quantity: Decimal
    remaining: Decimal
    rate: Decimal | None
    needed_on: date
    store_id: uuid.UUID | None
    dims: dict[str, Any] = field(default_factory=dict)
    requisition_id: uuid.UUID | None = None
    requisition_line_key: uuid.UUID | None = None


# --- masters --------------------------------------------------------------------------------------


async def vendor_facts(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    vendor_id: uuid.UUID,
    *,
    lock: bool = False,
) -> VendorFacts | None:
    """A supplier linked to this project (``vendor_id`` is the project's supplier record)."""
    row = await repo.one(session, ProcurementVendor, org, project, vendor_id, lock=lock)
    if row is None:
        return None
    return VendorFacts(
        id=row.id,
        version=row.version,
        status=row.status,
        code=row.code,
        legal_name=row.legal_name,
        payment_days=row.payment_days,
        active=row.status == "active",
        party_id=row.party_id,
    )


async def approved_beneficiary(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    vendor_id: uuid.UUID,
    beneficiary_id: uuid.UUID,
    *,
    lock: bool = False,
) -> BeneficiaryFacts | None:
    """Only the supplier's currently approved, unsuspended beneficiary (never bank data)."""
    vendor = await repo.one(session, ProcurementVendor, org, project, vendor_id, lock=lock)
    if vendor is None or vendor.beneficiary_id != beneficiary_id:
        return None
    row = await repo.one(session, ProcurementBeneficiary, org, project, beneficiary_id, lock=lock)
    if row is None or row.vendor_id != vendor_id or row.status != "approved" or not row.verified:
        return None
    return BeneficiaryFacts(
        id=row.id,
        vendor_id=row.vendor_id,
        version=row.version,
        status=row.status,
        label_masked=f"{row.bank_name} {masked(row)}",
        verified=row.verified,
    )


async def item_facts(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, ids: list[uuid.UUID] | set[uuid.UUID]
) -> dict[uuid.UUID, ItemFacts]:
    rows = await repo.many(session, ProcurementItem, org, project, ids)
    return {
        r.id: ItemFacts(
            id=r.id,
            version=r.version,
            code=r.code,
            name=r.name,
            nature=r.nature,  # type: ignore[arg-type]
            base_uom=r.unit,
            tax_code_id=r.tax_code_id,
            qc_required=r.inspection_required,
            active=r.status == "active",
            reorder_level=None if r.nature == "service" else r.reorder_level,
        )
        for r in rows.values()
    }


async def store_facts(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, ids: list[uuid.UUID] | set[uuid.UUID]
) -> dict[uuid.UUID, StoreFacts]:
    rows = await repo.many(session, ProcurementStore, org, project, ids)
    return {
        r.id: StoreFacts(
            id=r.id,
            version=r.version,
            code=r.code,
            name=r.name,
            active=r.status == "active",
            custodian_id=r.custodian_id,
        )
        for r in rows.values()
    }


async def effective_policy(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, on: date
) -> PolicyFacts | None:
    """The active policy in effect on ``on``; None when none is (or the governing one is suspended)."""
    row = await repo.effective_policy(session, org, project, on)
    if row is None or row.status != "active":
        return None
    return PolicyFacts(
        id=row.id,
        version=row.version,
        quote_minimum=row.quote_minimum,
        require_qc=row.require_qc,
        allow_direct=row.allow_direct,
        allow_non_po=row.allow_non_po,
        price_tolerance=Decimal(row.price_tolerance),
        quantity_tolerance=Decimal(row.quantity_tolerance),
        min_approval=Decimal(row.min_approval),
        reminder_days=row.reminder_days,
    )


async def tax_rate(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, tax_code_id: uuid.UUID, on: date
) -> Decimal | None:
    """The configured rate of a tax code as it stood on ``on``; None when unknown or inactive then
    (the caller blocks; it never assumes a rate)."""
    ref = await repo.one(session, ProcurementReference, org, project, tax_code_id)
    if ref is None or ref.kind != "tax_code":
        return None
    ver = await repo.reference_version_on(session, project, ref.id, on)
    if ver is None or not ver.active or ver.rate is None:
        return None
    return Decimal(ver.rate)


# --- approved sources -----------------------------------------------------------------------------


def _dims(line: ProcurementRequisitionLine) -> dict[str, Any]:
    """The line's dimensions in the contract's ``Rc5Dim`` form."""
    return {
        "department_id": str(line.department_id),
        "cost_code_id": str(line.cost_code_id),
        "cost_center_id": str(line.cost_center_id),
        "budget_plan_id": str(line.budget_plan_id),
        "budget_line_key": str(line.budget_line_key),
        "budget_month": sup.month_text(line.budget_month),
        "wbs_id": None if line.wbs_id is None else str(line.wbs_id),
        "boq_line_id": None if line.boq_line_id is None else str(line.boq_line_id),
    }


async def requisition_lines(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, requisition_id: uuid.UUID
) -> list[SourceLine]:
    """An approved requisition's lines; remaining = approved quantity less what RFQs and direct
    orders hold. Empty when the requisition is not approved and open."""
    doc = await repo.one(session, ProcurementRequisition, org, project, requisition_id)
    if doc is None or doc.status not in repo.OPEN_PR:
        return []
    return [
        SourceLine(
            kind="requisition",
            id=doc.id,
            version=doc.version,
            line_key=x.line_key,
            item_id=x.item_id,
            vendor_id=None,
            quantity=Decimal(x.quantity),
            remaining=Decimal(x.quantity) - Decimal(x.reserved),
            rate=Decimal(x.estimated_rate),
            needed_on=x.needed_on,
            store_id=x.store_id,
            dims=_dims(x),
            requisition_id=doc.id,
            requisition_line_key=x.line_key,
        )
        for x in await repo.requisition_lines(session, doc.id)
    ]


async def award_lines(
    session: AsyncSession, org: uuid.UUID, project: uuid.UUID, award_id: uuid.UUID
) -> list[SourceLine]:
    """An approved award's shares; remaining = awarded less what orders already hold."""
    doc = await repo.one(session, ProcurementAward, org, project, award_id)
    if doc is None or doc.status != "approved":
        return []
    out: list[SourceLine] = []
    needs: dict[tuple[uuid.UUID, uuid.UUID], ProcurementRequisitionLine | None] = {}
    for x in await repo.award_lines(session, doc.id):
        k = (x.requisition_id, x.requisition_line_key)
        if k not in needs:
            needs[k] = await repo.requisition_line(
                session, x.requisition_id, x.requisition_line_key
            )
        need = needs[k]
        out.append(
            SourceLine(
                kind="award",
                id=doc.id,
                version=doc.version,
                line_key=x.line_key,
                item_id=x.item_id,
                vendor_id=x.vendor_id,
                quantity=Decimal(x.quantity),
                remaining=Decimal(x.quantity) - Decimal(x.reserved),
                rate=Decimal(x.unit_rate),
                needed_on=need.needed_on if need is not None else x.delivery_on,
                store_id=need.store_id if need is not None else None,
                dims=_dims(need) if need is not None else {},
                requisition_id=x.requisition_id,
                requisition_line_key=x.requisition_line_key,
            )
        )
    return out


async def reserve_source(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    *,
    kind: str,
    source_id: uuid.UUID,
    line_key: uuid.UUID,
    quantity: Decimal,
    consumer_kind: str,
    consumer_id: uuid.UUID,
    consumer_line_key: uuid.UUID,
) -> None:
    """Hold ``quantity`` of an approved requisition or award line for one consumer line, under row
    locks; re-reserving the same consumer line replaces its quantity; over-reservation is refused
    (409 over_allocated). ``consumer_kind`` is ``order`` for B."""
    await ledger.reserve(
        session,
        org,
        project,
        kind=kind,
        source_id=source_id,
        line_key=line_key,
        quantity=quantity,
        consumer_kind=consumer_kind,
        consumer_id=consumer_id,
        consumer_line_key=consumer_line_key,
    )


async def release_source(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    *,
    consumer_kind: str,
    consumer_id: uuid.UUID,
    consumer_line_key: uuid.UUID | None = None,
) -> None:
    await ledger.release(
        session,
        org,
        project,
        consumer_kind=consumer_kind,
        consumer_id=consumer_id,
        consumer_line_key=consumer_line_key,
    )


async def convert_earmark(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    *,
    requisition_id: uuid.UUID,
    line_key: uuid.UUID,
    quantity: Decimal,
    order_id: uuid.UUID,
    actor_id: uuid.UUID | None,
) -> Decimal:
    """At order approval: reduce the requisition line's earmark (``pr:{id}:{line_key}``) pro rata
    for ``quantity`` and return the amount converted (the order then commits its own amount)."""
    return await ledger.convert(
        session,
        org,
        project,
        requisition_id=requisition_id,
        line_key=line_key,
        quantity=quantity,
        order_id=order_id,
        actor_id=actor_id,
    )


async def restore_earmark(
    session: AsyncSession,
    org: uuid.UUID,
    project: uuid.UUID,
    *,
    requisition_id: uuid.UUID,
    line_key: uuid.UUID,
    quantity: Decimal,
    order_id: uuid.UUID,
    actor_id: uuid.UUID | None,
) -> Decimal:
    """An approved order line cancelled before receipt: give its converted earmark back to the
    requisition line (nothing when the requisition is closed or cancelled). Returns the amount."""
    return await ledger.convert(
        session,
        org,
        project,
        requisition_id=requisition_id,
        line_key=line_key,
        quantity=quantity,
        order_id=order_id,
        actor_id=actor_id,
        restore=True,
    )


__all__ = [
    "BeneficiaryFacts",
    "ItemFacts",
    "PolicyFacts",
    "SourceLine",
    "StoreFacts",
    "VendorFacts",
    "approved_beneficiary",
    "award_lines",
    "convert_earmark",
    "effective_policy",
    "item_facts",
    "release_source",
    "requisition_lines",
    "reserve_source",
    "restore_earmark",
    "store_facts",
    "tax_rate",
]
