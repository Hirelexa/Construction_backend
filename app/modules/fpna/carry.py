"""Validity of carried-forward budget authority (D-14).

Semantics (also in ``BUDGET_EXPIRY_AUTOMATION.md``):

* A carry approved under an active budget policy that has ``expiry_months`` N creates a balance. The validity
  period of N months **includes the destination month**: carried into May with N = 3, it is usable through
  31 July (May, June, July). ``expires_on`` is that **last usable day**; on the next project day it is expired.
* What is left of a balance: spending, open commitments and pending reservations in the destination month use
  the **carried authority first** (oldest expiry first), so only the unused remainder can expire. Example: ₹2,00,000
  carried into May, ₹75,000 spent in May: ₹1,25,000 is the balance that can expire.
* At expiry the unused, eligible remainder is **frozen**: it cannot be moved again (carry, transfer, retain,
  redistribute), only surrendered or lapsed through the ordinary approval. Spending already recorded, open
  commitments and pending reservations are never frozen. Nothing is posted and no cash or bank movement is made.
* A carry out of a month that holds an active balance inherits that balance's expiry: chaining a carry never
  extends the validity.
* Every step is an append-only event. Warnings and recommendations go to the responsible department and Finance.
"""

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.fpna import budget_policy as bp
from app.modules.fpna import calc
from app.modules.fpna.models import FpnaCarryBalance, FpnaCarryEvent, FpnaPlan, FpnaPlanLine

WARN_DAYS = 14
MAX_EXTENSION_MONTHS = 3  # an expiry can be moved at most this far beyond its original date


def expiry_day(destination: date, months: int) -> date:
    """The last usable day: the end of the N-th month counting the destination month as the first."""
    return calc.month_end(calc.add_months(destination, months - 1))


async def event(
    session: AsyncSession,
    b: FpnaCarryBalance,
    name: str,
    amount: Decimal,
    today: date,
    detail: str | None = None,
) -> None:
    session.add(
        FpnaCarryEvent(
            organization_id=b.organization_id,
            project_id=b.project_id,
            balance_id=b.id,
            event=name,
            amount=amount,
            detail=detail,
            business_date=today,
        )  # fmt: skip
    )
    await session.flush()


async def track_approved_carry(session: AsyncSession, svc: Any, adj: Any, today: date) -> int:
    """After a carry is approved: one balance per destination leg when a policy gives it a validity period."""
    from app.modules.fpna.models import FpnaAdjustmentLeg

    if adj.kind != "carry_next":
        return 0
    legs = list(
        await session.scalars(
            select(FpnaAdjustmentLeg).where(FpnaAdjustmentLeg.adjustment_id == adj.id)
        )
    )
    sources = [x for x in legs if x.delta < 0]
    made = 0
    for leg in (x for x in legs if x.delta > 0):
        plan = await session.get(FpnaPlan, leg.plan_id)
        line = await session.scalar(
            select(FpnaPlanLine).where(
                FpnaPlanLine.plan_id == leg.plan_id, FpnaPlanLine.key == leg.line_key
            )
        )
        if plan is None or line is None:
            continue
        pol = await bp.active_policy(
            session, adj.organization_id, adj.project_id, line.department_id, today
        )
        if pol is None or pol.expiry_months is None:
            continue
        expires = expiry_day(leg.month, pol.expiry_months)
        origin = None
        if sources:
            origin = await session.scalar(
                select(FpnaCarryBalance)
                .where(
                    FpnaCarryBalance.root_id == plan.root_id, FpnaCarryBalance.line_key == leg.line_key,
                    FpnaCarryBalance.destination_month == sources[0].month, FpnaCarryBalance.status == "active",
                )
                .order_by(FpnaCarryBalance.expires_on)
                .limit(1)
            )  # fmt: skip
        if origin is not None and origin.expires_on < expires:
            expires = origin.expires_on  # chaining never extends the validity
        b = FpnaCarryBalance(
            organization_id=adj.organization_id, project_id=adj.project_id, plan_id=plan.id, root_id=plan.root_id,
            line_key=leg.line_key, department_id=line.department_id, adjustment_id=adj.id,
            source_balance_id=origin.id if origin else None, source_month=sources[0].month if sources else leg.month,
            destination_month=leg.month, original_amount=leg.delta, expires_on=expires, original_expires_on=expires, status="active",
            frozen_amount=Decimal(0), policy_id=pol.id, policy_version=pol.version,
        )  # fmt: skip
        session.add(b)
        await session.flush()
        await event(
            session,
            b,
            "created",
            leg.delta,
            today,
            f"valid through {expires} under '{pol.name}' v{pol.version}",
        )
        made += 1
    return made


async def frozen_by_key(
    session: AsyncSession, project_id: uuid.UUID
) -> dict[tuple[uuid.UUID, uuid.UUID, date], Decimal]:
    """Expired authority that may only be surrendered or lapsed, by (plan root, line, month)."""
    out: dict[tuple[uuid.UUID, uuid.UUID, date], Decimal] = {}
    for b in await session.scalars(
        select(FpnaCarryBalance).where(
            FpnaCarryBalance.project_id == project_id, FpnaCarryBalance.status == "expired"
        )
    ):
        k = (b.root_id, b.line_key, b.destination_month)
        out[k] = out.get(k, Decimal(0)) + b.frozen_amount
    return out


async def release_on_lapse(session: AsyncSession, adj: Any, today: date) -> None:
    """A surrender or lapse that reaches an expired balance releases that much of it."""
    from app.modules.fpna.models import FpnaAdjustmentLeg

    if adj.kind != "lapse":
        return
    for leg in await session.scalars(
        select(FpnaAdjustmentLeg).where(
            FpnaAdjustmentLeg.adjustment_id == adj.id, FpnaAdjustmentLeg.delta < 0
        )
    ):
        plan = await session.get(FpnaPlan, leg.plan_id)
        if plan is None:
            continue
        left = -leg.delta
        for b in await session.scalars(
            select(FpnaCarryBalance)
            .where(FpnaCarryBalance.root_id == plan.root_id, FpnaCarryBalance.line_key == leg.line_key,
                   FpnaCarryBalance.destination_month == leg.month, FpnaCarryBalance.status == "expired")
            .order_by(FpnaCarryBalance.expires_on, FpnaCarryBalance.created_at, FpnaCarryBalance.id)
        ):  # fmt: skip
            take = min(left, b.frozen_amount)
            if take <= 0:
                continue
            b.frozen_amount -= take
            left -= take
            await event(
                session,
                b,
                "released",
                take,
                today,
                "surrendered or lapsed through an approved movement",
            )
            if b.frozen_amount == 0:
                b.status = "closed"
                await event(session, b, "closed", Decimal(0), today, "nothing left to expire")


async def remaining_by_balance(
    session: AsyncSession,
    svc: Any,
    project_id: uuid.UUID,
    org: uuid.UUID,
    balances: list[FpnaCarryBalance],
    today: date,
) -> dict[uuid.UUID, dict[str, Decimal]]:
    """For each balance: what is left of the carried amount, what was used, what is reserved, and the part
    that is still eligible to expire (never more than is actually free)."""
    out: dict[uuid.UUID, dict[str, Decimal]] = {}
    groups: dict[tuple[uuid.UUID, uuid.UUID, date], list[FpnaCarryBalance]] = {}
    for b in balances:
        groups.setdefault((b.root_id, b.line_key, b.destination_month), []).append(b)
    for (root, line, month), rows in groups.items():
        plan = await session.scalar(
            select(FpnaPlan).where(FpnaPlan.root_id == root, FpnaPlan.status == "active").limit(1)
        )
        if plan is None:
            continue
        use_rows = [
            r
            for r in await svc.use_rows(project_id, org, [plan], {month}, today)
            if r[1].key == line
        ]
        if not use_rows:
            continue
        use = use_rows[0][3]
        frozen_here = sum((b.frozen_amount for b in rows if b.status == "expired"), Decimal(0))
        reserved = max(
            Decimal(0), use.holds - frozen_here
        )  # pending reservations protect their amount
        used = use.consumed + use.open_commitments + reserved
        free = max(Decimal(0), use.available - reserved)
        carried_first = used
        for b in sorted(rows, key=lambda x: (x.expires_on, x.created_at, x.id)):
            took = min(b.original_amount, max(Decimal(0), carried_first))
            carried_first -= took
            left = b.original_amount - took
            eligible = (
                min(left, free)
                if b.status == "active"
                else min(b.frozen_amount, free + b.frozen_amount)
            )
            out[b.id] = {
                "remaining": left,
                "used": took,
                "reserved": min(reserved, b.original_amount),
                "eligible": max(Decimal(0), eligible),
                "baseline": use.baseline,
            }
    return out


async def responsible_users(
    session: AsyncSession, org: uuid.UUID, project_id: uuid.UUID, department_id: uuid.UUID | None
) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    """The people to tell: budget editors who hold the department, and Finance (budget approvers)."""
    from app.modules.auth.interface import active_user_ids_with_permission

    editors = await active_user_ids_with_permission(session, org, "fpna_budget:edit")
    holders: set[uuid.UUID] = set()
    if department_id is not None:
        rows = await session.execute(
            text(
                "SELECT user_id FROM fpna_department_scopes WHERE organization_id = :o AND department_id = :d AND (project_id IS NULL OR project_id = :p)"
            ),
            {"o": org, "d": department_id, "p": project_id},
        )
        holders = {r[0] for r in rows}
    dept = [u for u in editors if u in holders]
    finance = list(await active_user_ids_with_permission(session, org, "fpna_budget:act"))
    return dept, finance
