# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Sourcing queries only: every one is filtered by organization and project (masters by
organization), bounded, and locks rows ``FOR UPDATE`` only when asked to, always in a stable order."""

import uuid
from collections.abc import Iterable, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, TypeVar

from sqlalchemy import and_, delete, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.procurement.common.models import ProcurementObligation
from app.modules.procurement.sourcing.models import (
    ProcurementAward,
    ProcurementAwardLine,
    ProcurementBeneficiary,
    ProcurementItem,
    ProcurementPolicy,
    ProcurementQuote,
    ProcurementQuoteLine,
    ProcurementReference,
    ProcurementReferenceVersion,
    ProcurementRequisition,
    ProcurementRequisitionLine,
    ProcurementRfq,
    ProcurementRfqLine,
    ProcurementRfqSupplier,
    ProcurementSourceReservation,
    ProcurementStore,
    ProcurementVendor,
    ProcurementVendorParty,
)

T = TypeVar("T")
MAX_LINES = 500  # a document never has more lines than this; reads are bounded by it
LIVE_AWARD = ("draft", "submitted", "returned", "approved")
OPEN_PR = ("approved", "partial", "fulfilled")
OPEN_TENDER = ("draft", "submitted", "returned", "approved", "issued")


async def one[T](
    session: AsyncSession,
    model: type[T],
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    id: uuid.UUID,
    *,
    lock: bool = False,
) -> T | None:
    """A project document by id, in this tenant and project only."""
    m: Any = model
    stmt = select(model).where(
        m.id == id, m.organization_id == organization_id, m.project_id == project_id
    )
    return await session.scalar(stmt.with_for_update() if lock else stmt)


async def many[T](
    session: AsyncSession,
    model: type[T],
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    ids: Iterable[uuid.UUID],
    *,
    lock: bool = False,
) -> dict[uuid.UUID, T]:
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    m: Any = model
    stmt = (
        select(model)
        .where(m.id.in_(wanted), m.organization_id == organization_id, m.project_id == project_id)
        .order_by(m.id)
    )
    rows = await session.scalars(stmt.with_for_update() if lock else stmt)
    return {r.id: r for r in rows}  # type: ignore[attr-defined]


async def advisory(session: AsyncSession, key: str) -> None:
    """A transaction-scoped lock on a business identity (released at commit or rollback)."""
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 5))"), {"k": key})


# --- policy ---------------------------------------------------------------------------------------


async def effective_policy(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    on: date,
    statuses: Sequence[str] = ("active", "suspended"),
) -> ProcurementPolicy | None:
    """The policy that took effect last on or before ``on`` (a suspended one still governs: it
    stops approvals rather than reviving an older policy)."""
    return await session.scalar(
        select(ProcurementPolicy)
        .where(
            ProcurementPolicy.organization_id == organization_id,
            ProcurementPolicy.project_id == project_id,
            ProcurementPolicy.status.in_(statuses),
            ProcurementPolicy.effective_on <= on,
        )
        .order_by(ProcurementPolicy.effective_on.desc(), ProcurementPolicy.id.desc())
        .limit(1)
    )


async def active_policy_on_day(
    session: AsyncSession, project_id: uuid.UUID, on: date, *, lock: bool = True
) -> list[ProcurementPolicy]:
    stmt = (
        select(ProcurementPolicy)
        .where(
            ProcurementPolicy.project_id == project_id,
            ProcurementPolicy.status == "active",
            ProcurementPolicy.effective_on == on,
        )
        .order_by(ProcurementPolicy.id)
        .limit(10)
    )
    return list(await session.scalars(stmt.with_for_update() if lock else stmt))


# --- vendors --------------------------------------------------------------------------------------


async def party_by_code(
    session: AsyncSession, organization_id: uuid.UUID, code_key: str
) -> ProcurementVendorParty | None:
    return await session.scalar(
        select(ProcurementVendorParty).where(
            ProcurementVendorParty.organization_id == organization_id,
            ProcurementVendorParty.code_key == code_key,
        )
    )


async def party_by_registration(
    session: AsyncSession, organization_id: uuid.UUID, registration_key: str | None
) -> ProcurementVendorParty | None:
    if not registration_key:
        return None
    return await session.scalar(
        select(ProcurementVendorParty).where(
            ProcurementVendorParty.organization_id == organization_id,
            ProcurementVendorParty.registration_key == registration_key,
        )
    )


async def party(
    session: AsyncSession, organization_id: uuid.UUID, party_id: uuid.UUID, *, lock: bool = False
) -> ProcurementVendorParty | None:
    stmt = select(ProcurementVendorParty).where(
        ProcurementVendorParty.organization_id == organization_id,
        ProcurementVendorParty.id == party_id,
    )
    return await session.scalar(stmt.with_for_update() if lock else stmt)


async def link_of_party(
    session: AsyncSession, project_id: uuid.UUID, party_id: uuid.UUID
) -> ProcurementVendor | None:
    return await session.scalar(
        select(ProcurementVendor).where(
            ProcurementVendor.project_id == project_id, ProcurementVendor.party_id == party_id
        )
    )


async def approved_beneficiary_of(
    session: AsyncSession, project_id: uuid.UUID, vendor_id: uuid.UUID, *, lock: bool = False
) -> ProcurementBeneficiary | None:
    stmt = select(ProcurementBeneficiary).where(
        ProcurementBeneficiary.project_id == project_id,
        ProcurementBeneficiary.vendor_id == vendor_id,
        ProcurementBeneficiary.status == "approved",
    )
    return await session.scalar(stmt.with_for_update() if lock else stmt)


async def approved_beneficiaries_of(
    session: AsyncSession, project_id: uuid.UUID, vendor_id: uuid.UUID
) -> list[ProcurementBeneficiary]:
    return list(
        await session.scalars(
            select(ProcurementBeneficiary)
            .where(
                ProcurementBeneficiary.project_id == project_id,
                ProcurementBeneficiary.vendor_id == vendor_id,
                ProcurementBeneficiary.status == "approved",
            )
            .order_by(ProcurementBeneficiary.id)
            .limit(10)
            .with_for_update()
        )
    )


async def open_beneficiary_of(
    session: AsyncSession, project_id: uuid.UUID, vendor_id: uuid.UUID
) -> ProcurementBeneficiary | None:
    return await session.scalar(
        select(ProcurementBeneficiary).where(
            ProcurementBeneficiary.project_id == project_id,
            ProcurementBeneficiary.vendor_id == vendor_id,
            ProcurementBeneficiary.status.in_(("draft", "submitted", "returned")),
        )
    )


async def shared_account(
    session: AsyncSession,
    organization_id: uuid.UUID,
    fingerprint: str,
    vendor_id: uuid.UUID,
) -> bool:
    """Whether another supplier's approved beneficiary has the same account (keyed fingerprint)."""
    found = await session.scalar(
        select(ProcurementBeneficiary.id)
        .where(
            ProcurementBeneficiary.organization_id == organization_id,
            ProcurementBeneficiary.account_fingerprint == fingerprint,
            ProcurementBeneficiary.vendor_id != vendor_id,
            ProcurementBeneficiary.status == "approved",
        )
        .limit(1)
    )
    return found is not None


# --- reference data -------------------------------------------------------------------------------


async def reference_by_code(
    session: AsyncSession, project_id: uuid.UUID, kind: str, code_key: str
) -> ProcurementReference | None:
    return await session.scalar(
        select(ProcurementReference).where(
            ProcurementReference.project_id == project_id,
            ProcurementReference.kind == kind,
            ProcurementReference.code_key == code_key,
        )
    )


async def reference_version_on(
    session: AsyncSession, project_id: uuid.UUID, reference_id: uuid.UUID, on: date
) -> ProcurementReferenceVersion | None:
    """The newest version effective on ``on`` (history is never rewritten)."""
    return await session.scalar(
        select(ProcurementReferenceVersion)
        .where(
            ProcurementReferenceVersion.project_id == project_id,
            ProcurementReferenceVersion.reference_id == reference_id,
            ProcurementReferenceVersion.effective_from <= on,
        )
        .order_by(
            ProcurementReferenceVersion.effective_from.desc(),
            ProcurementReferenceVersion.version.desc(),
        )
        .limit(1)
    )


async def reference_in_use(
    session: AsyncSession, project_id: uuid.UUID, reference_id: uuid.UUID
) -> bool:
    """An item that is not withdrawn still uses this category, unit or tax code."""
    found = await session.scalar(
        select(ProcurementItem.id)
        .where(
            ProcurementItem.project_id == project_id,
            ProcurementItem.status.in_(
                ("draft", "submitted", "returned", "approved", "active", "suspended")
            ),
            or_(
                ProcurementItem.category_id == reference_id,
                ProcurementItem.unit_id == reference_id,
                ProcurementItem.tax_code_id == reference_id,
            ),
        )
        .limit(1)
    )
    return found is not None


async def reference_page(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    kind: str | None,
    after: tuple[Any, uuid.UUID] | None,
    limit: int,
) -> list[ProcurementReference]:
    stmt = select(ProcurementReference).where(
        ProcurementReference.organization_id == organization_id,
        ProcurementReference.project_id == project_id,
    )
    if kind is not None:
        stmt = stmt.where(ProcurementReference.kind == kind)
    if after is not None:
        v, i = after
        stmt = stmt.where(
            or_(
                ProcurementReference.created_at < v,
                and_(ProcurementReference.created_at == v, ProcurementReference.id < i),
            )
        )
    stmt = stmt.order_by(ProcurementReference.created_at.desc(), ProcurementReference.id.desc())
    return list(await session.scalars(stmt.limit(limit + 1)))


# --- items and stores -----------------------------------------------------------------------------


async def code_taken(
    session: AsyncSession,
    model: type[ProcurementItem] | type[ProcurementStore],
    project_id: uuid.UUID,
    code_key: str,
    except_id: uuid.UUID | None,
) -> bool:
    stmt = select(model.id).where(model.project_id == project_id, model.code_key == code_key)
    if except_id is not None:
        stmt = stmt.where(model.id != except_id)
    return await session.scalar(stmt.limit(1)) is not None


async def open_demand_uses(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    item_id: uuid.UUID | None = None,
    store_id: uuid.UUID | None = None,
) -> bool:
    """A requisition still in flight or holding approved quantity needs this item or store."""
    stmt = (
        select(ProcurementRequisitionLine.id)
        .join(
            ProcurementRequisition,
            ProcurementRequisition.id == ProcurementRequisitionLine.requisition_id,
        )
        .where(
            ProcurementRequisitionLine.project_id == project_id,
            ProcurementRequisition.status.in_(("submitted", *OPEN_PR)),
        )
    )
    if item_id is not None:
        stmt = stmt.where(ProcurementRequisitionLine.item_id == item_id)
    if store_id is not None:
        stmt = stmt.where(ProcurementRequisitionLine.store_id == store_id)
    return await session.scalar(stmt.limit(1)) is not None


async def active_user_account(
    session: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID
) -> uuid.UUID | None:
    found: uuid.UUID | None = await session.scalar(
        text(
            "SELECT account_id FROM users WHERE id = :u AND organization_id = :o AND status = 'active'"
        ),
        {"u": user_id, "o": organization_id},
    )
    return found


# --- lines ----------------------------------------------------------------------------------------


async def requisition_lines(
    session: AsyncSession, requisition_id: uuid.UUID, *, lock: bool = False
) -> list[ProcurementRequisitionLine]:
    stmt = (
        select(ProcurementRequisitionLine)
        .where(ProcurementRequisitionLine.requisition_id == requisition_id)
        .order_by(ProcurementRequisitionLine.line_key)
        .limit(MAX_LINES)
    )
    rows = list(await session.scalars(stmt.with_for_update() if lock else stmt))
    return sorted(rows, key=lambda r: r.position)


async def requisition_line(
    session: AsyncSession, requisition_id: uuid.UUID, line_key: uuid.UUID, *, lock: bool = False
) -> ProcurementRequisitionLine | None:
    stmt = select(ProcurementRequisitionLine).where(
        ProcurementRequisitionLine.requisition_id == requisition_id,
        ProcurementRequisitionLine.line_key == line_key,
    )
    return await session.scalar(stmt.with_for_update() if lock else stmt)


async def drop_lines(
    session: AsyncSession, model: Any, parent_col: Any, parent_id: uuid.UUID
) -> None:
    await session.execute(delete(model).where(parent_col == parent_id))


async def rfq_lines(
    session: AsyncSession, rfq_id: uuid.UUID, *, lock: bool = False
) -> list[ProcurementRfqLine]:
    stmt = (
        select(ProcurementRfqLine)
        .where(ProcurementRfqLine.rfq_id == rfq_id)
        .order_by(ProcurementRfqLine.line_key)
        .limit(MAX_LINES)
    )
    rows = list(await session.scalars(stmt.with_for_update() if lock else stmt))
    return sorted(rows, key=lambda r: r.position)


async def rfq_suppliers(session: AsyncSession, rfq_id: uuid.UUID) -> list[ProcurementRfqSupplier]:
    return list(
        await session.scalars(
            select(ProcurementRfqSupplier)
            .where(ProcurementRfqSupplier.rfq_id == rfq_id)
            .order_by(ProcurementRfqSupplier.vendor_id)
            .limit(MAX_LINES)
        )
    )


async def quotes_of_rfq(
    session: AsyncSession, project_id: uuid.UUID, rfq_id: uuid.UUID, statuses: Sequence[str]
) -> list[ProcurementQuote]:
    return list(
        await session.scalars(
            select(ProcurementQuote)
            .where(
                ProcurementQuote.project_id == project_id,
                ProcurementQuote.rfq_id == rfq_id,
                ProcurementQuote.status.in_(statuses),
            )
            .order_by(ProcurementQuote.id)
            .limit(MAX_LINES)
        )
    )


async def live_quote(
    session: AsyncSession, rfq_id: uuid.UUID, vendor_id: uuid.UUID, except_id: uuid.UUID | None
) -> uuid.UUID | None:
    stmt = select(ProcurementQuote.id).where(
        ProcurementQuote.rfq_id == rfq_id,
        ProcurementQuote.vendor_id == vendor_id,
        ProcurementQuote.status.notin_(("cancelled", "rejected", "expired")),
    )
    if except_id is not None:
        stmt = stmt.where(ProcurementQuote.id != except_id)
    return await session.scalar(stmt.limit(1))


async def quote_lines(
    session: AsyncSession, quote_ids: Iterable[uuid.UUID]
) -> list[ProcurementQuoteLine]:
    ids = sorted(set(quote_ids))
    if not ids:
        return []
    rows = await session.scalars(
        select(ProcurementQuoteLine)
        .where(ProcurementQuoteLine.quote_id.in_(ids))
        .order_by(ProcurementQuoteLine.quote_id, ProcurementQuoteLine.position)
        .limit(MAX_LINES * 20)
    )
    return list(rows)


async def award_lines(
    session: AsyncSession, award_id: uuid.UUID, *, lock: bool = False
) -> list[ProcurementAwardLine]:
    stmt = (
        select(ProcurementAwardLine)
        .where(ProcurementAwardLine.award_id == award_id)
        .order_by(ProcurementAwardLine.line_key)
        .limit(MAX_LINES)
    )
    rows = list(await session.scalars(stmt.with_for_update() if lock else stmt))
    return sorted(rows, key=lambda r: r.position)


async def award_line(
    session: AsyncSession, award_id: uuid.UUID, line_key: uuid.UUID, *, lock: bool = False
) -> ProcurementAwardLine | None:
    stmt = select(ProcurementAwardLine).where(
        ProcurementAwardLine.award_id == award_id, ProcurementAwardLine.line_key == line_key
    )
    return await session.scalar(stmt.with_for_update() if lock else stmt)


async def awarded_by_invitation(
    session: AsyncSession, project_id: uuid.UUID, rfq_id: uuid.UUID, except_award: uuid.UUID | None
) -> tuple[dict[uuid.UUID, Decimal], dict[uuid.UUID, Decimal]]:
    """Quantities held by live awards of this RFQ: per invitation key and per quoted line id."""
    stmt = (
        select(
            ProcurementAwardLine.invitation_key,
            ProcurementAwardLine.quote_line_id,
            func.sum(ProcurementAwardLine.quantity),
        )
        .join(ProcurementAward, ProcurementAward.id == ProcurementAwardLine.award_id)
        .where(
            ProcurementAwardLine.project_id == project_id,
            ProcurementAwardLine.rfq_id == rfq_id,
            ProcurementAward.status.in_(LIVE_AWARD),
        )
        .group_by(ProcurementAwardLine.invitation_key, ProcurementAwardLine.quote_line_id)
    )
    if except_award is not None:
        stmt = stmt.where(ProcurementAwardLine.award_id != except_award)
    by_invite: dict[uuid.UUID, Decimal] = {}
    by_offer: dict[uuid.UUID, Decimal] = {}
    for invite, offer, qty in await session.execute(stmt):
        by_invite[invite] = by_invite.get(invite, Decimal(0)) + Decimal(qty)
        by_offer[offer] = by_offer.get(offer, Decimal(0)) + Decimal(qty)
    return by_invite, by_offer


async def has_approved_award(
    session: AsyncSession, project_id: uuid.UUID, rfq_id: uuid.UUID
) -> bool:
    found = await session.scalar(
        select(ProcurementAward.id)
        .where(
            ProcurementAward.project_id == project_id,
            ProcurementAward.rfq_id == rfq_id,
            ProcurementAward.status == "approved",
        )
        .limit(1)
    )
    return found is not None


# --- reservations ---------------------------------------------------------------------------------


async def reservation(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    source_kind: str,
    source_id: uuid.UUID,
    line_key: uuid.UUID,
    consumer_kind: str,
    consumer_id: uuid.UUID,
    consumer_line_key: uuid.UUID,
) -> ProcurementSourceReservation | None:
    return await session.scalar(
        select(ProcurementSourceReservation)
        .where(
            ProcurementSourceReservation.project_id == project_id,
            ProcurementSourceReservation.source_kind == source_kind,
            ProcurementSourceReservation.source_id == source_id,
            ProcurementSourceReservation.line_key == line_key,
            ProcurementSourceReservation.consumer_kind == consumer_kind,
            ProcurementSourceReservation.consumer_id == consumer_id,
            ProcurementSourceReservation.consumer_line_key == consumer_line_key,
        )
        .with_for_update()
    )


async def reservations_of_consumer(
    session: AsyncSession,
    project_id: uuid.UUID,
    consumer_kind: str,
    consumer_id: uuid.UUID,
    consumer_line_key: uuid.UUID | None,
) -> list[ProcurementSourceReservation]:
    stmt = select(ProcurementSourceReservation).where(
        ProcurementSourceReservation.project_id == project_id,
        ProcurementSourceReservation.consumer_kind == consumer_kind,
        ProcurementSourceReservation.consumer_id == consumer_id,
    )
    if consumer_line_key is not None:
        stmt = stmt.where(ProcurementSourceReservation.consumer_line_key == consumer_line_key)
    stmt = stmt.order_by(
        ProcurementSourceReservation.source_id,
        ProcurementSourceReservation.line_key,
        ProcurementSourceReservation.id,
    ).limit(MAX_LINES)
    return list(await session.scalars(stmt.with_for_update()))


async def consumers_of_source(
    session: AsyncSession, project_id: uuid.UUID, source_kind: str, source_id: uuid.UUID
) -> list[ProcurementSourceReservation]:
    return list(
        await session.scalars(
            select(ProcurementSourceReservation)
            .where(
                ProcurementSourceReservation.project_id == project_id,
                ProcurementSourceReservation.source_kind == source_kind,
                ProcurementSourceReservation.source_id == source_id,
            )
            .order_by(ProcurementSourceReservation.id)
            .limit(MAX_LINES * 10)
        )
    )


async def open_tenders_holding(
    session: AsyncSession, project_id: uuid.UUID, requisition_id: uuid.UUID
) -> bool:
    """An RFQ that is not yet closed or withdrawn still holds quantity of this requisition."""
    found = await session.scalar(
        select(ProcurementRfq.id)
        .join(
            ProcurementSourceReservation,
            ProcurementSourceReservation.consumer_id == ProcurementRfq.id,
        )
        .where(
            ProcurementSourceReservation.project_id == project_id,
            ProcurementSourceReservation.source_kind == "requisition",
            ProcurementSourceReservation.source_id == requisition_id,
            ProcurementSourceReservation.consumer_kind == "rfq",
            ProcurementRfq.status.in_(OPEN_TENDER),
        )
        .limit(1)
    )
    return found is not None


# --- budget ---------------------------------------------------------------------------------------


async def open_obligations(
    session: AsyncSession,
    project_id: uuid.UUID,
    lines: Iterable[tuple[uuid.UUID, uuid.UUID, date]],
    *,
    exclude_prefix: str | None,
) -> dict[tuple[uuid.UUID, uuid.UUID, date], Decimal]:
    """Open RC5 earmarks, commitments and consumption per (plan, line, month), other than the
    portions of the source being decided (``exclude_prefix``)."""
    wanted = set(lines)
    if not wanted:
        return {}
    line_keys = sorted({k[1] for k in wanted})
    o = ProcurementObligation
    stmt = (
        select(
            o.budget_plan_id,
            o.budget_line_key,
            o.budget_month,
            func.sum(o.earmarked + o.committed + o.consumed),
        )
        .where(o.project_id == project_id, o.budget_line_key.in_(line_keys), o.closed.is_(False))
        .group_by(o.budget_plan_id, o.budget_line_key, o.budget_month)
    )
    if exclude_prefix:
        stmt = stmt.where(o.obligation_key.notlike(exclude_prefix.replace("%", r"\%") + "%"))
    out: dict[tuple[uuid.UUID, uuid.UUID, date], Decimal] = {}
    for plan, line, month, total in await session.execute(stmt):
        if (
            plan is not None
            and line is not None
            and month is not None
            and (plan, line, month) in wanted
        ):
            out[(plan, line, month)] = Decimal(total or 0)
    return out


# --- lookups --------------------------------------------------------------------------------------


async def option_rows(
    session: AsyncSession,
    model: Any,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    code_col: Any,
    label_col: Any,
    search: str | None,
    filters: Sequence[Any],
    after: tuple[str, uuid.UUID] | None,
    limit: int,
) -> list[Any]:
    stmt = select(model).where(
        model.organization_id == organization_id, model.project_id == project_id, *filters
    )
    if search:
        like = "%" + search.strip().replace("%", r"\%").replace("_", r"\_") + "%"
        stmt = stmt.where(or_(label_col.ilike(like), code_col.ilike(like)))
    if after is not None:
        v, i = after
        stmt = stmt.where(or_(code_col > v, and_(code_col == v, model.id > i)))
    return list(await session.scalars(stmt.order_by(code_col, model.id).limit(limit + 1)))
