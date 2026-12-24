"""What unused budget authority is for, and the central pool (D-14).

The six actions have distinct meanings and are recorded as such in an append-only ledger:

* **retain**: nothing moves. The authority stays available under its budget and period; the decision is recorded.
* **reserve**: earmarked for a stated purpose (a ``reserve`` movement).
* **surrender**: returned to the project's **central budget pool** (a ``lapse`` movement that also credits the pool).
* **lapse**: expires under policy (a ``lapse`` movement; the pool is not credited).
* **carry forward** / **redistribute**: moved to a permitted period or destination (existing movements).
* **pool release**: authorised redistribution *from* the pool (a ``supplement`` movement that debits the pool).

The label travels in the movement's reason as a leading tag (``[surrender] ...``), which the preview writes and the
digest covers; it is stored on the movement when it is created. No cash row and no bank movement is ever made."""

import re
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.fpna.errors import OverAllocatedError
from app.modules.fpna.models import (
    FpnaAdjustment,
    FpnaAdjustmentLeg,
    FpnaAuthorityLedger,
    FpnaPlanLine,
)

TAG = re.compile(r"^\[(retain|reserve|surrender|lapse|pool_release)\]\s")
BY_KIND = {
    "carry_next": "carry_forward",
    "spread": "redistribute",
    "transfer": "redistribute",
    "reserve": "reserve",
    "lapse": "lapse",
    "supplement": "supplement",
    "defer": "redistribute",
}
ALLOWED = {
    "surrender": "lapse",
    "lapse": "lapse",
    "reserve": "reserve",
    "retain": "reserve",
    "pool_release": "supplement",
}


def tag(label: str, reason: str) -> str:
    return f"[{label}] {reason}"[:1000]


def label_of(kind: str, reason: str) -> str:
    """The purpose of a movement: its tag when it carries one that fits its kind, else what its kind implies."""
    m = TAG.match(reason)
    if m and ALLOWED.get(m.group(1)) == kind:
        return m.group(1)
    return BY_KIND.get(kind, kind)


async def lock_pool(session: AsyncSession, project_id: uuid.UUID) -> None:
    """One lock per project's pool, always taken after the plan rows: two requests for the same pooled authority
    take turns, and the order never changes so they cannot wait on each other."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"fpna_pool:{project_id}"},
    )


async def pool_balance(session: AsyncSession, project_id: uuid.UUID) -> Decimal:
    return Decimal(
        await session.scalar(
            select(func.coalesce(func.sum(FpnaAuthorityLedger.pool_effect), 0)).where(
                FpnaAuthorityLedger.project_id == project_id
            )
        )
        or 0
    )


async def pool_held(
    session: AsyncSession, project_id: uuid.UUID, exclude: uuid.UUID | None = None
) -> Decimal:
    """Pool authority that requests not yet decided have already asked for."""
    return Decimal(
        await session.scalar(
            select(func.coalesce(func.sum(FpnaAdjustment.authority_delta), 0)).where(
                FpnaAdjustment.project_id == project_id,
                FpnaAdjustment.action_label == "pool_release",
                FpnaAdjustment.status.in_(("draft", "submitted")),
                FpnaAdjustment.id != (exclude or uuid.UUID(int=0)),
            )
        )
        or 0
    )


async def check_pool_release(
    session: AsyncSession, project_id: uuid.UUID, kind: str, reason: str, authority: Decimal,
    exclude: uuid.UUID | None = None,
) -> None:  # fmt: skip
    """A pool release cannot ask for more than the pool holds after the requests already waiting."""
    if label_of(kind, reason) != "pool_release":
        return
    await lock_pool(session, project_id)
    free = await pool_balance(session, project_id) - await pool_held(session, project_id, exclude)
    if authority > free:
        raise OverAllocatedError(
            f"The central pool has only {free:.2f} that is not already asked for; "
            f"{authority:.2f} was requested."
        )


async def _entry(
    session: AsyncSession, adj: Any, label: str, amount: Decimal, pool: Decimal, today: date,
    leg: Any = None, department_id: uuid.UUID | None = None,
) -> None:  # fmt: skip
    session.add(
        FpnaAuthorityLedger(
            organization_id=adj.organization_id,
            project_id=adj.project_id,
            entry=label,
            amount=amount,
            pool_effect=pool,
            adjustment_id=adj.id,
            plan_id=leg.plan_id if leg is not None else None,
            line_key=leg.line_key if leg is not None else None,
            month=leg.month if leg is not None else None,
            department_id=department_id,
            reason=adj.reason,
            business_date=today,
            created_by=adj.created_by,
        )  # fmt: skip
    )


async def record_approved(session: AsyncSession, adj: Any, today: date) -> str:
    """After a movement is approved: its ledger entry and, for a surrender or a pool release, the pool effect."""
    label = adj.action_label or label_of(adj.kind, adj.reason)
    legs = list(
        await session.scalars(
            select(FpnaAdjustmentLeg)
            .where(FpnaAdjustmentLeg.adjustment_id == adj.id)
            .order_by(FpnaAdjustmentLeg.position)
        )
    )
    first = legs[0] if legs else None
    dept = None
    if first is not None:
        dept = await session.scalar(
            select(FpnaPlanLine.department_id).where(
                FpnaPlanLine.plan_id == first.plan_id, FpnaPlanLine.key == first.line_key
            )
        )
    out = sum((-x.delta for x in legs if x.delta < 0), Decimal(0))
    if label == "pool_release":
        await lock_pool(session, adj.project_id)
        if adj.authority_delta > await pool_balance(session, adj.project_id):
            raise OverAllocatedError("The central pool no longer holds that much.")
        await _entry(
            session,
            adj,
            "pool_release",
            adj.authority_delta,
            -adj.authority_delta,
            today,
            first,
            dept,
        )
    elif label == "surrender":
        await lock_pool(session, adj.project_id)
        await _entry(session, adj, "surrender", out, out, today, first, dept)
    elif label in ("lapse", "reserve"):
        amount = out if label == "lapse" else adj.reserve_delta
        await _entry(session, adj, label, amount, Decimal(0), today, first, dept)
    elif label in ("carry_forward", "redistribute"):
        await _entry(
            session,
            adj,
            label,
            sum((x.delta for x in legs if x.delta > 0), Decimal(0)),
            Decimal(0),
            today,
            first,
            dept,
        )
    return label
