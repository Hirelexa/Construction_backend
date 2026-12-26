"""The financial planning module's public interface for other modules."""

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.dependencies import ModuleCaller


async def export_readable(
    session: AsyncSession,
    caller: ModuleCaller,
    project_id: uuid.UUID,
    *,
    scope: str | None,
    report: str,
    scope_recorded: bool,
    departments: list[str] | None,
) -> bool:
    """Whether the caller's current department access still covers a saved FP&A export, judged at
    download time against what the file recorded when it was prepared (legacy files fail closed)."""
    from app.modules.fpna.scope import export_covered, scope_of

    current = await scope_of(session, caller, project_id)
    return export_covered(
        current, scope=scope, report=report, scope_recorded=scope_recorded, departments=departments
    )


async def department_scope(
    session: AsyncSession, caller: ModuleCaller, project_id: uuid.UUID
) -> frozenset[uuid.UUID] | None:
    """The departments the caller may see on the project: None for the explicit all-departments
    grant, an empty set when nothing is assigned (no departmental access, never unlimited)."""
    from app.modules.fpna.scope import scope_of

    return await scope_of(session, caller, project_id)


async def refresh_fpna_forecasts(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> int:
    """Something a forecast reads changed: queue a fresh run of each latest snapshot of the project
    whose records have moved. Returns how many jobs were queued."""
    from app.modules.fpna.svc_forecast import sweep_stale

    return await sweep_stale(
        session, organization_id=organization_id, project_id=project_id, commit=False
    )


# --- RC5 procurement and accounts payable -----------------------------------------------------------
# Procurement never touches FP&A tables itself: authority, closed months and supplier cash go through
# these functions (see app/modules/procurement/common/rc4.py).


async def locked_through(session: AsyncSession, project_id: uuid.UUID) -> date | None:
    """The last day of the latest closed month of the project, or None."""
    from datetime import timedelta

    from sqlalchemy import func, select

    from app.modules.fpna.models import FpnaPeriodLock

    month = await session.scalar(
        select(func.max(FpnaPeriodLock.month)).where(
            FpnaPeriodLock.project_id == project_id, FpnaPeriodLock.locked.is_(True)
        )
    )
    if month is None:
        return None
    nxt = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
    return nxt - timedelta(days=1)


async def assert_dates_open(session: AsyncSession, project_id: uuid.UUID, days: list[date]) -> None:
    """A closed month accepts no procurement effect dated in it (409 locked_period)."""
    from sqlalchemy import select

    from app.core.errors import LockedPeriodError
    from app.modules.fpna.models import FpnaPeriodLock

    months = {date(d.year, d.month, 1) for d in days if d is not None}
    if not months:
        return
    locked = await session.scalar(
        select(FpnaPeriodLock.month)
        .where(
            FpnaPeriodLock.project_id == project_id,
            FpnaPeriodLock.month.in_(months),
            FpnaPeriodLock.locked.is_(True),
        )
        .limit(1)
    )
    if locked is not None:
        raise LockedPeriodError(f"{locked:%Y-%m} is closed.")


async def line_headroom(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID, keys: list[Any]
) -> dict[Any, Any]:
    """RC4 authority still available on each (plan, line key, month) of an active plan: revised
    minus consumed minus open commitments (procurement's own commitments and billed consumption are
    already in these figures, read from its obligation projection) minus authority held by pending
    movements and expired carried balances. Earmarks of approved requisitions are procurement's own
    bucket and are subtracted by procurement. A closed month or an inactive plan has no headroom."""
    from sqlalchemy import select

    from app.modules.fpna.models import FpnaPeriodLock, FpnaPlan
    from app.modules.fpna.service import Rc4Service
    from app.modules.planhub.support import project_today
    from app.modules.procurement.common.rc4 import Headroom

    out: dict[Any, Any] = {}
    if not keys:
        return out
    plans = {
        p.id: p
        for p in await session.scalars(
            select(FpnaPlan).where(
                FpnaPlan.id.in_({k.budget_plan_id for k in keys}),
                FpnaPlan.project_id == project_id,
                FpnaPlan.organization_id == organization_id,
            )
        )
    }
    locked = set(
        await session.scalars(
            select(FpnaPeriodLock.month).where(
                FpnaPeriodLock.project_id == project_id,
                FpnaPeriodLock.month.in_({k.month for k in keys}),
                FpnaPeriodLock.locked.is_(True),
            )
        )
    )
    usable = [p for p in plans.values() if p.status == "active"]
    as_of = await project_today(session, organization_id, project_id)
    service = Rc4Service(session)
    found: dict[tuple[uuid.UUID, uuid.UUID, Any], Any] = {}
    for plan, line, month, use in await service.use_rows(
        project_id, organization_id, usable, {k.month for k in keys}, as_of
    ):
        found[(plan.id, line.key, month)] = (line.department_id, use)
    for k in keys:
        chosen = plans.get(k.budget_plan_id)
        hit = found.get((k.budget_plan_id, k.budget_line_key, k.month))
        if chosen is None:
            out[k] = Headroom(None, None, False, "The budget plan is not in this project.")
        elif chosen.status != "active":
            out[k] = Headroom(None, None, False, "The budget plan is not active.")
        elif hit is None:
            out[k] = Headroom(None, None, False, "The budget line has no amount for that month.")
        elif k.month in locked:
            out[k] = Headroom(None, hit[0], True, "The budget month is closed.")
        else:
            dept, use = hit
            out[k] = Headroom(use.available - use.holds, dept, use.holds > 0, None)
    return out


async def record_supplier_cash(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    *,
    obligation_key: str,
    source: dict[str, object],
    amount: Decimal,
    paid_on: date,
    bank_ref: str,
    dimensions: dict[str, object] | None,
) -> uuid.UUID:
    """A posted supplier settlement line as a *recorded* (pending) outflow of the RC4 cash register.
    Only an approved RC4 bank match clears it. One row per key: posting again returns the same id."""
    from sqlalchemy import select

    from app.modules.fpna import calc
    from app.modules.fpna.models import FpnaCash

    key = f"procurement:{obligation_key}"[:300]
    row = await session.scalar(
        select(FpnaCash)
        .where(FpnaCash.project_id == project_id, FpnaCash.obligation_key == key)
        .with_for_update()
    )
    if row is not None:
        if row.stage == "reversed" and row.matched == 0:
            row.stage, row.remaining, row.version = "recorded", amount, row.version + 1
        return row.id
    row = FpnaCash(
        organization_id=organization_id, project_id=project_id, obligation_key=key,
        source={**source, "module": "procurement"}, direction="out", class_="operating",
        stage="recorded", amount=amount, remaining=amount, due_on=paid_on, forecast_on=paid_on,
        planned_on=paid_on, planned_on_basis="contract", dimensions=dimensions,
        bank_ref=bank_ref[:100], digest=calc.digest([key, str(amount), str(paid_on), bank_ref]),
    )  # fmt: skip
    session.add(row)
    await session.flush()
    return row.id


async def reverse_supplier_cash(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID, cash_id: uuid.UUID
) -> None:
    """Reverse a settlement's pending cash. While an approved bank match still covers it, the match
    must be reversed first in RC4 bank matching (never netted here)."""
    from sqlalchemy import select

    from app.core.errors import ConflictError, NotFoundError
    from app.modules.fpna.models import FpnaCash

    row = await session.scalar(
        select(FpnaCash)
        .where(
            FpnaCash.id == cash_id,
            FpnaCash.project_id == project_id,
            FpnaCash.organization_id == organization_id,
            FpnaCash.obligation_key.startswith("procurement:"),
        )
        .with_for_update()
    )
    if row is None:
        raise NotFoundError("Cash entry not found.")
    if row.matched != 0:
        raise ConflictError("Reverse the approved bank match first, in bank matching.")
    if row.stage != "reversed":
        row.stage, row.remaining, row.version = "reversed", type(row.amount)(0), row.version + 1


async def supplier_cash_state(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    cash_ids: list[uuid.UUID],
) -> dict[uuid.UUID, Any]:
    """For each settlement cash row: its stage, amount, what active approved matches cleared, and the
    durable match history (by match id, never by date). Bounded."""
    from sqlalchemy import select, text

    from app.modules.fpna.models import FpnaCash
    from app.modules.procurement.common.rc4 import BankMatch, CashState

    out: dict[uuid.UUID, Any] = {}
    ids = list(dict.fromkeys(cash_ids))[:500]
    if not ids:
        return out
    rows = list(
        await session.scalars(
            select(FpnaCash).where(
                FpnaCash.id.in_(ids),
                FpnaCash.project_id == project_id,
                FpnaCash.organization_id == organization_id,
            )
        )
    )
    history: dict[uuid.UUID, list[Any]] = {}
    for r in await session.execute(
        text(
            "SELECT m.id, m.version, m.status, m.bank_row_id, m.reversal_of, m.approval_id, p.cash_id,"
            " p.amount, l.txn_date FROM fpna_match_parts p"
            " JOIN fpna_matches m ON m.id = p.match_id AND m.organization_id = p.organization_id"
            " LEFT JOIN bank_statement_lines l ON l.id = m.bank_row_id AND l.organization_id = m.organization_id"
            " WHERE p.organization_id = :o AND m.project_id = :p AND p.cash_id = ANY(:ids)"
            " ORDER BY m.created_at, m.id LIMIT 2000"
        ),
        {"o": organization_id, "p": project_id, "ids": ids},
    ):
        history.setdefault(r.cash_id, []).append(
            BankMatch(
                match_id=r.id,
                version=r.version,
                status=r.status,
                bank_row_id=r.bank_row_id,
                bank_txn_date=r.txn_date,
                amount=abs(Decimal(r.amount)),
                reversal_of=r.reversal_of,
                approval_id=r.approval_id,
            )  # fmt: skip
        )
    for row in rows:
        out[row.id] = CashState(
            cash_id=row.id, stage=row.stage, amount=row.amount,
            cleared=max(Decimal(0), row.matched), matches=history.get(row.id, []),
            history_available=True,
        )  # fmt: skip
    return out
