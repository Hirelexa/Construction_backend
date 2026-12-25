"""Unused-budget policies (D-14): what may be done with budget nobody has used.

A policy lists the actions allowed (carry forward, redistribute, transfer, retain, surrender, lapse), the
categories they apply to, a cap on what may be carried (an amount, a percentage of the month it comes from,
or both), how far ahead authority may be moved, and when it expires. It is **checked inside every
movement** (``svc_move._check_move``), so no route around the policy exists: a movement the policy does
not allow is refused with the reason. A movement no policy covers behaves as before.

Retain is the existing *reserve* movement (authority held back, annual authority unchanged); surrender is
the existing *lapse* (authority leaves the department). Neither touches consumed, committed or reserved
amounts (the movement rules already guarantee that) and neither creates a bank transaction.
"""

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.fpna import calc
from app.modules.fpna.errors import PolicyMissingError
from app.modules.fpna.models import FpnaBudgetPolicy, FpnaPlan, FpnaPlanLine, FpnaPlanMonth

KIND_ACTIONS: dict[str, tuple[str, ...]] = {
    "carry_next": ("carry_forward",),
    "spread": ("redistribute",),
    "transfer": ("transfer",),
    "reserve": ("retain",),
    "lapse": ("surrender", "lapse"),
}


async def active_policy(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    department_id: uuid.UUID | None,
    as_of: date,
) -> FpnaBudgetPolicy | None:
    rows = list(
        await session.scalars(
            select(FpnaBudgetPolicy).where(
                FpnaBudgetPolicy.organization_id == org,
                FpnaBudgetPolicy.status == "active",
                FpnaBudgetPolicy.effective_from <= as_of,
            )
        )
    )
    fits = [
        p
        for p in rows
        if (p.expires_on is None or p.expires_on >= as_of)
        and p.project_id in (None, project_id)
        and p.department_id in (None, department_id)
    ]
    if not fits:
        return None
    return max(
        fits,
        key=lambda p: ((p.project_id is not None) * 2 + (p.department_id is not None), str(p.id)),
    )


async def check(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    data: Any,
    plans: dict[uuid.UUID, FpnaPlan],
    today: date,
    *,
    action: str | None = None,
) -> FpnaBudgetPolicy | None:
    """Refuse a movement the applicable policy does not allow. Returns the policy that applied, if any.

    The action a movement is for decides what the policy must allow: a surrender needs ``surrender``, a lapse
    needs ``lapse``, a reserve needs ``retain`` or ``reserve``; ``action`` names it when the movement does not."""
    kinds = KIND_ACTIONS.get(data.kind)
    from app.modules.fpna.authority import label_of

    label = action or label_of(data.kind, data.reason)
    if label in ("surrender", "lapse"):
        kinds = (label,)
    elif label in ("retain", "reserve"):
        kinds = ("retain", "reserve") if label == "reserve" else ("retain",)
    if kinds is None:
        return None
    lines: dict[tuple[uuid.UUID, uuid.UUID], FpnaPlanLine] = {}
    for leg in data.legs:
        line = await session.scalar(
            select(FpnaPlanLine).where(
                FpnaPlanLine.plan_id == leg.plan_id, FpnaPlanLine.key == leg.line_key
            )
        )
        if line is not None:
            lines[(leg.plan_id, leg.line_key)] = line
    applied: FpnaBudgetPolicy | None = None
    for dept in {ln.department_id for ln in lines.values()}:
        pol = await active_policy(session, org, project_id, dept, today)
        if pol is None:
            continue
        applied = pol
        if not any(k in pol.actions_allowed for k in kinds):
            raise PolicyMissingError(
                f"The unused-budget policy '{pol.name}' does not allow this action for that department."
            )
        eligible = {str(x) for x in pol.eligible_category_ids}
        mine = [ln for ln in lines.values() if ln.department_id == dept]
        if eligible and any(str(ln.category_id) not in eligible for ln in mine):
            raise PolicyMissingError(f"The policy '{pol.name}' does not cover that cost category.")
        ups = [x for x in data.legs if calc.dec(x.delta) > 0]
        downs = [x for x in data.legs if calc.dec(x.delta) < 0]
        if data.kind == "carry_next":
            carried = sum((calc.dec(x.delta) for x in ups), Decimal(0))
            if pol.carry_cap_amount is not None and carried > pol.carry_cap_amount:
                raise PolicyMissingError(
                    f"The policy '{pol.name}' allows carrying at most {calc.text(pol.carry_cap_amount)}."
                )
            if pol.carry_cap_percent is not None:
                base = Decimal(0)
                for x in downs:
                    base += await session.scalar(
                        select(FpnaPlanMonth.baseline).where(
                            FpnaPlanMonth.plan_id == x.plan_id,
                            FpnaPlanMonth.line_id == lines[(x.plan_id, x.line_key)].id,
                            FpnaPlanMonth.month == calc.first_of(x.month),
                        )
                    ) or Decimal(0)
                if carried > base * pol.carry_cap_percent / Decimal(100):
                    raise PolicyMissingError(
                        f"The policy '{pol.name}' allows carrying at most {pol.carry_cap_percent}% of the month it comes from."
                    )
        if pol.max_months_ahead is not None and ups and downs:
            first = min(calc.first_of(x.month) for x in downs)
            last = max(calc.first_of(x.month) for x in ups)
            ahead = (last.year - first.year) * 12 + (last.month - first.month)
            if ahead > pol.max_months_ahead:
                raise PolicyMissingError(
                    f"The policy '{pol.name}' allows moving authority at most {pol.max_months_ahead} months ahead."
                )
        if pol.same_year_only and len({plans[x.plan_id].fiscal_start for x in data.legs}) > 1:
            raise PolicyMissingError(
                f"The policy '{pol.name}' keeps movements inside one fiscal year."
            )
    return applied
