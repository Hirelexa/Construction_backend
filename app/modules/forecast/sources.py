# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Read-only adapters: what each part of the business says will be received or paid.

Each adapter turns its records into obligations for the engine and reports how complete it is. An
adapter whose records do not exist yet (purchase orders, running-account bills, payroll) says
``missing``; the forecast then shows the gap and never substitutes zero. Nothing here writes.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.finance.interface import _CONTRACT_TRIGGER
from app.modules.forecast.engine import NAMESPACE, Obligation, money
from app.modules.sales.interface import PlannedReceipts, planned_receipts

_STAGE_OF = {"on_booking": "booking", "on_agreement": "aos"}
_HEAD_STAGE = {
    "commission": "commission",
    "refund": "refund",
    "financing": "financing_out",
    "operating": "other_out",
}


@dataclass
class Status:
    source: str
    status: str  # current, stale, missing or partial
    reason: str | None = None


@dataclass
class Loaded:
    obligations: list[Obligation] = field(default_factory=list)
    statuses: list[Status] = field(default_factory=list)
    unscheduled_budget: Decimal | None = None
    restricted_percent: Decimal = Decimal(0)
    plan_issues: list[str] = field(default_factory=list)


def stage_of(trigger: str | None) -> str:
    return _STAGE_OF.get(_CONTRACT_TRIGGER.get(trigger or "", "on_stage"), "clp")


def _oid(*parts: object) -> uuid.UUID:
    return uuid.uuid5(NAMESPACE, ":".join(str(p) for p in parts))


async def anchor(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    source_id: uuid.UUID,
    date_from: date,
) -> tuple[Decimal | None, date | None, str | None]:
    """The reconciled balance the forecast starts from, and the day it is true from. The latest
    closed month before the range wins; with none, the account's own opening balance. With neither,
    the opening is unknown (never zero)."""
    account = (
        await session.execute(
            text(
                "SELECT id, opening_balance, opening_date FROM bank_accounts WHERE id = :i"
                " AND project_id = :p AND organization_id = :o"
            ),
            {"i": source_id, "p": project_id, "o": org},
        )
    ).first()
    if account is None:
        return None, None, "The opening bank account is not in this project."
    closed = (
        await session.execute(
            text(
                "SELECT month, closing_bank_balance FROM reconciliation_periods WHERE"
                " bank_account_id = :a AND organization_id = :o AND status = 'closed'"
                " AND closing_bank_balance IS NOT NULL AND month < :d ORDER BY month DESC LIMIT 1"
            ),
            {"a": source_id, "o": org, "d": date_from},
        )
    ).first()
    if closed is not None:
        month: date = closed.month
        nxt = date(month.year + (month.month // 12), month.month % 12 + 1, 1)
        return Decimal(closed.closing_bank_balance), nxt, None
    if account.opening_date <= date_from:
        return Decimal(account.opening_balance), account.opening_date, None
    return None, None, "No reconciled balance exists before the start of the range."


async def load(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    *,
    sales_plan_id: uuid.UUID,
    as_of: date,
    date_from: date,
    date_to: date,
    since: date,
    units_per_month: int,
) -> Loaded:
    out = Loaded()
    await _receivables(session, org, project_id, as_of, out)
    await _plan(session, org, project_id, sales_plan_id, as_of, date_to, units_per_month, out)
    await _loans(session, org, project_id, as_of, out)
    from app.modules.forecast.outflows import load_outflows

    same_cash = await load_outflows(
        session,
        org,
        project_id,
        as_of=as_of,
        date_from=date_from,
        date_to=date_to,
        since=since,
        out=out,
    )
    await _refunds(session, org, project_id, as_of, out)
    await _actual_outflows(session, org, project_id, since, as_of, out, skip=same_cash)
    await _financing(session, org, project_id, since, as_of, out)
    await _budget(session, org, project_id, out)
    percent = await session.scalar(
        text(
            "SELECT restricted_cash_percent FROM forecast_settings WHERE project_id = :p"
            " AND organization_id = :o"
        ),
        {"p": project_id, "o": org},
    )
    try:
        out.restricted_percent = Decimal(str(percent)) if percent is not None else Decimal(0)
    except ArithmeticError:
        out.restricted_percent = Decimal(0)
    out.statuses.append(
        Status(
            "restricted_cash",
            "current",
            "No restriction is configured." if not percent else "Configured by the project.",
        )
    )
    return out


async def _receivables(
    session: AsyncSession, org: uuid.UUID, project_id: uuid.UUID, as_of: date, out: Loaded
) -> None:
    rows = (
        await session.execute(
            text(
                "SELECT b.id AS booking_id, u.tower_id, b.gst_rate, b.booked_on, m.id AS mid, m.seq,"
                " m.amount, m.trigger, m.due_date, m.expected_on, m.due_in_days FROM bookings b"
                " JOIN units u ON u.id = b.unit_id JOIN booking_milestones m ON m.booking_id = b.id"
                " WHERE b.project_id = :p AND b.organization_id = :o AND b.status <> 'cancelled'"
                " ORDER BY b.id, m.seq"
            ),
            {"p": project_id, "o": org},
        )
    ).all()
    invoices = (
        await session.execute(
            text(
                "SELECT i.id, i.booking_id, i.milestone_id, i.total_amount, i.taxable_amount,"
                " i.received_amount, i.due_date, i.invoice_number, u.tower_id FROM invoices i"
                " JOIN bookings b ON b.id = i.booking_id JOIN units u ON u.id = b.unit_id"
                " WHERE i.project_id = :p AND i.organization_id = :o AND i.voided_at IS NULL"
                " AND b.status <> 'cancelled'"
            ),
            {"p": project_id, "o": org},
        )
    ).all()
    tranche_milestone = {
        r.invoice_id: r.milestone_id
        for r in await session.execute(
            text(
                "SELECT oi.invoice_id, m.id AS milestone_id FROM billing_obligation_invoices oi"
                " JOIN billing_obligations o ON o.id = oi.obligation_id JOIN booking_milestones m"
                " ON m.booking_id = o.booking_id AND ('seq:' || m.seq) = o.component"
                " WHERE o.project_id = :p AND o.organization_id = :o"
            ),
            {"p": project_id, "o": org},
        )
    }
    promise = {
        r.invoice_id: r.promise_on
        for r in await session.execute(
            text(
                "SELECT invoice_id, promise_on FROM collection_followups WHERE project_id = :p"
                " AND organization_id = :o AND status <> 'resolved' AND promise_on IS NOT NULL"
            ),
            {"p": project_id, "o": org},
        )
    }
    milestone_of = {m.mid: m for m in rows}
    stage_for_invoice: dict[uuid.UUID, str] = {}
    invoiced_by_milestone: dict[uuid.UUID, Decimal] = defaultdict(Decimal)
    for inv in invoices:
        mid = inv.milestone_id or tranche_milestone.get(inv.id)
        m = milestone_of.get(mid) if mid else None
        stage_for_invoice[inv.id] = stage_of(m.trigger) if m else "other_receipts"
        if mid:
            invoiced_by_milestone[mid] += Decimal(inv.taxable_amount)
        remaining = Decimal(inv.total_amount) - Decimal(inv.received_amount)
        if remaining <= 0:
            continue
        expected = max(inv.due_date, as_of)  # an overdue balance stays visible: due date untouched
        if inv.id in promise:
            expected = max(promise[inv.id], as_of)
        out.obligations.append(
            Obligation(
                id=inv.id,
                direction="in",
                stage=stage_for_invoice[inv.id],
                source_type="invoice",
                source_id=inv.id,
                amount=money(remaining),
                contract_due_on=inv.due_date,
                expected_on=expected,
                booking_id=inv.booking_id,
                tower_id=inv.tower_id,
                replaces_id=m.mid if m else None,
                explanation=f"invoice {inv.invoice_number}: unpaid balance",
            )
        )
    # A stage of the schedule that has no invoice yet (or only part of one) is still to be billed.
    for m in rows:
        gst = Decimal(m.gst_rate or 0)
        full = Decimal(m.amount) * (Decimal(1) + gst / Decimal(100))
        billed = invoiced_by_milestone.get(m.mid, Decimal(0)) * (Decimal(1) + gst / Decimal(100))
        left = full - billed
        if left <= Decimal("0.005"):
            continue
        stage = stage_of(m.trigger)
        when = m.due_date or (
            m.expected_on
            if stage == "clp" and m.expected_on
            else (m.booked_on + timedelta(days=m.due_in_days) if stage != "clp" else None)
        )
        out.obligations.append(
            Obligation(
                id=m.mid,
                direction="in",
                stage=stage,
                source_type="booking_milestone",
                source_id=m.mid,
                amount=money(left),
                contract_due_on=m.due_date,
                expected_on=max(when, as_of) if when else None,
                planned_on=when,
                booking_id=m.booking_id,
                tower_id=m.tower_id,
                explanation="scheduled stage not yet billed",
            )
        )
    payments = (
        await session.execute(
            text(
                "SELECT p.id, p.booking_id, p.amount, p.received_on, p.receipt_number,"
                " u.tower_id, (EXISTS (SELECT 1 FROM reconciliation_matches x WHERE x.payment_id ="
                " p.id AND x.status = 'confirmed') OR EXISTS (SELECT 1 FROM payment_submissions s"
                " WHERE s.payment_id = p.id AND s.verification = 'verified' AND s.settlement ="
                " 'cleared')) AS cleared FROM payments p JOIN bookings b ON b.id = p.booking_id"
                " JOIN units u ON u.id = b.unit_id WHERE p.project_id = :p AND p.organization_id = :o"
                " AND p.status = 'recorded' AND b.status <> 'cancelled'"
            ),
            {"p": project_id, "o": org},
        )
    ).all()
    allocations: dict[uuid.UUID, list[Any]] = defaultdict(list)
    for a in await session.execute(
        text(
            "SELECT payment_id, invoice_id, amount FROM payment_allocations WHERE organization_id = :o"
            " AND voided_at IS NULL AND booking_id IN (SELECT id FROM bookings WHERE project_id = :p)"
        ),
        {"o": org, "p": project_id},
    ):
        allocations[a.payment_id].append(a)
    uncleared = 0
    for p in payments:
        parts: list[tuple[str, Decimal, str]] = []
        left = Decimal(p.amount)
        for a in allocations.get(p.id, []):
            parts.append(
                (
                    stage_for_invoice.get(a.invoice_id, "other_receipts"),
                    Decimal(a.amount),
                    str(a.invoice_id),
                )
            )
            left -= Decimal(a.amount)
        if left > 0:
            parts.append(("other_receipts", left, "unapplied"))
        for stage, amount, tag in parts:
            if p.cleared:
                out.obligations.append(
                    Obligation(
                        id=_oid("payment", p.id, tag),
                        direction="in",
                        stage=stage,
                        source_type="payment",
                        source_id=p.id,
                        amount=money(amount),
                        actual_on=p.received_on,
                        booking_id=p.booking_id,
                        tower_id=p.tower_id,
                        explanation=f"receipt {p.receipt_number}: cleared"
                        + (" (not yet applied to an invoice)" if tag == "unapplied" else ""),
                        is_cash=True,
                    )
                )
            else:
                uncleared += 1
                out.obligations.append(
                    Obligation(
                        id=_oid("payment", p.id, tag),
                        direction="in",
                        stage=stage,
                        source_type="payment",
                        source_id=p.id,
                        amount=money(amount),
                        expected_on=max(p.received_on, as_of),
                        booking_id=p.booking_id,
                        tower_id=p.tower_id,
                        explanation=f"receipt {p.receipt_number}: recorded, awaiting the bank",
                    )
                )
    out.statuses.append(Status("invoices", "current"))
    out.statuses.append(
        Status(
            "payments",
            "partial" if uncleared else "current",
            f"{uncleared} recorded receipt(s) are not yet cleared by the bank."
            if uncleared
            else None,
        )
    )


async def _plan(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    plan_id: uuid.UUID,
    as_of: date,
    date_to: date,
    units_per_month: int,
    out: Loaded,
) -> None:
    planned: PlannedReceipts | None = await planned_receipts(
        session,
        org,
        project_id,
        plan_id,
        as_of=as_of,
        date_to=date_to,
        units_per_month=units_per_month,
    )
    if planned is None:
        out.statuses.append(Status("sales_plan", "missing", "The sales plan is not available."))
        return
    for month, kinds in planned.months:
        for kind, amount in kinds.items():
            if amount > 0:
                out.obligations.append(
                    Obligation(
                        id=_oid("plan", plan_id, month, kind),
                        direction="in",
                        stage=kind,
                        source_type="sales_plan",
                        source_id=plan_id,
                        amount=amount,
                        expected_on=max(month, as_of),
                        planned_on=month,
                        explanation=f"planned sales of {month:%b %Y}: {kind} receipts",
                    )
                )
    if planned.unscheduled > 0:
        out.obligations.append(
            Obligation(
                id=_oid("plan", plan_id, "unscheduled"),
                direction="in",
                stage="clp",
                source_type="sales_plan",
                source_id=plan_id,
                amount=planned.unscheduled,
                explanation="planned stages with no date yet",
            )
        )
    if planned.outside_range > 0:
        out.obligations.append(
            Obligation(
                id=_oid("plan", plan_id, "outside"),
                direction="in",
                stage="clp",
                source_type="sales_plan",
                source_id=plan_id,
                amount=planned.outside_range,
                expected_on=date_to,
                explanation="planned stages after the end of the range",
            )
        )
    out.plan_issues.extend(planned.issues)
    out.statuses.append(
        Status(
            "sales_plan",
            "partial" if planned.issues else "current",
            "; ".join(planned.issues) or None,
        )
    )


async def _loans(
    session: AsyncSession, org: uuid.UUID, project_id: uuid.UUID, as_of: date, out: Loaded
) -> None:
    """A bank's disbursement still to come pays an invoice: it moves part of that invoice's
    expected cash to the bank's date, and does not add a second obligation."""
    rows = (
        await session.execute(
            text(
                "SELECT d.id, d.expected_on, d.splits FROM loan_disbursements d WHERE d.project_id = :p"
                " AND d.organization_id = :o AND d.status IN ('requested', 'processing', 'partial')"
            ),
            {"p": project_id, "o": org},
        )
    ).all()
    by_id = {o.id: i for i, o in enumerate(out.obligations)}
    for d in rows:
        for split in d.splits:
            inv = uuid.UUID(split["invoice_id"])
            i = by_id.get(inv)
            if i is None:
                continue
            host = out.obligations[i]
            take = min(Decimal(split["amount"]), host.amount)
            if take <= 0:
                continue
            out.obligations[i] = Obligation(**{**host.__dict__, "amount": host.amount - take})
            out.obligations.append(
                Obligation(
                    id=_oid("loan", d.id, inv),
                    direction="in",
                    stage=host.stage,
                    source_type="customer_loan",
                    source_id=d.id,
                    amount=money(take),
                    contract_due_on=host.contract_due_on,
                    expected_on=max(d.expected_on, as_of),
                    booking_id=host.booking_id,
                    tower_id=host.tower_id,
                    replaces_id=host.id,
                    explanation="home loan disbursement expected from the bank",
                )
            )
    out.statuses.append(Status("customer_loans", "current"))


async def _refunds(
    session: AsyncSession, org: uuid.UUID, project_id: uuid.UUID, as_of: date, out: Loaded
) -> None:
    rows = (
        await session.execute(
            text(
                "SELECT id, settlement_id, amount, status, updated_at, settled_on FROM refund_requests WHERE project_id = :p"
                " AND organization_id = :o AND status IN ('approved', 'settled', 'reconciled')"
            ),
            {"p": project_id, "o": org},
        )
    ).all()
    recorded = [
        (x.settlement_id, Decimal(x.amount))
        for x in (
            await session.execute(
                text(
                    "SELECT settlement_id, amount FROM expenses WHERE project_id = :p AND organization_id = :o"
                    " AND voided_at IS NULL AND origin = 'refund'"
                ),
                {"p": project_id, "o": org},
            )
        ).all()
    ]
    counted_twice = 0
    for r in rows:
        paid = r.status in ("settled", "reconciled")
        when: datetime = r.updated_at
        paid_on = r.settled_on or when.date()
        key = (r.settlement_id, Decimal(r.amount))
        if paid and key in recorded:
            recorded.remove(key)  # already an expense of the refund head: paid cash counted once
            counted_twice += 1
            continue
        out.obligations.append(
            Obligation(
                id=r.id,
                direction="out",
                stage="refund",
                source_type="refund_request",
                source_id=r.id,
                amount=money(Decimal(r.amount)),
                actual_on=paid_on if paid else None,
                expected_on=None if paid else as_of,
                explanation="refund " + ("paid" if paid else "approved, not yet paid"),
                is_cash=paid,
                category="actual" if paid else "approved",
            )
        )
    out.statuses.append(
        Status(
            "refunds",
            "current",
            f"{counted_twice} settled refund(s) are already expenses of the refund head and are counted once."
            if counted_twice
            else None,
        )
    )


async def _actual_outflows(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    since: date,
    as_of: date,
    out: Loaded,
    skip: set[uuid.UUID] | None = None,
) -> None:
    """Expenses and the marketing log, as paid. The Finance reports already count both, so each is
    read once here and nowhere else."""
    rows = (
        await session.execute(
            text(
                "SELECT e.id, e.amount, e.expense_date, e.payee, h.kind FROM expenses e JOIN"
                " expense_heads h ON h.id = e.head_id AND h.organization_id = e.organization_id"
                " WHERE e.project_id = :p AND e.organization_id = :o AND e.voided_at IS NULL"
                " AND e.expense_date >= :a AND e.expense_date <= :z"
            ),
            {"p": project_id, "o": org, "a": since, "z": as_of},
        )
    ).all()
    skipped = 0
    for e in rows:
        if skip and e.id in skip:
            skipped += 1  # the same cash as a contractor payment, counted there
            continue
        out.obligations.append(
            Obligation(
                id=e.id,
                direction="out",
                stage=_HEAD_STAGE.get(e.kind, "other_out"),
                source_type="expense",
                source_id=e.id,
                amount=money(Decimal(e.amount)),
                actual_on=e.expense_date,
                explanation=f"paid to {e.payee}",
                is_cash=True,
            )
        )
    spend = (
        await session.execute(
            text(
                "SELECT id, amount, spend_date FROM spend_entries WHERE project_id = :p AND"
                " organization_id = :o AND voided_at IS NULL AND spend_date >= :a AND spend_date <= :z"
            ),
            {"p": project_id, "o": org, "a": since, "z": as_of},
        )
    ).all()
    for s in spend:
        out.obligations.append(
            Obligation(
                id=s.id,
                direction="out",
                stage="marketing",
                source_type="marketing_spend",
                source_id=s.id,
                amount=money(Decimal(s.amount)),
                actual_on=s.spend_date,
                explanation="marketing spend",
                is_cash=True,
            )
        )
    out.statuses.append(
        Status(
            "expenses",
            "current",
            f"{skipped} expense(s) are the same cash as a contractor payment and are counted once."
            if skipped
            else None,
        )
    )
    out.statuses.append(Status("marketing_spend", "current"))


async def _financing(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    since: date,
    as_of: date,
    out: Loaded,
) -> None:
    rows = (
        await session.execute(
            text(
                "SELECT id, amount, invested_on, kind, source_name FROM investments WHERE project_id"
                " = :p AND organization_id = :o AND voided_at IS NULL AND invested_on >= :a"
                " AND invested_on <= :z"
            ),
            {"p": project_id, "o": org, "a": since, "z": as_of},
        )
    ).all()
    for r in rows:
        out.obligations.append(
            Obligation(
                id=r.id,
                direction="in",
                stage="financing_in",
                source_type="investment",
                source_id=r.id,
                amount=money(Decimal(r.amount)),
                actual_on=r.invested_on,
                explanation=f"{r.kind} from {r.source_name}",
                is_cash=True,
            )
        )
    out.statuses.append(Status("financing", "current"))


async def _budget(
    session: AsyncSession, org: uuid.UUID, project_id: uuid.UUID, out: Loaded
) -> None:
    """The approved budget has amounts but no dates. What is left of it after what was paid is
    reported as unscheduled spending, never spread over periods by guess."""
    total = await session.scalar(
        text(
            "SELECT sum(l.amount) FROM budget_lines l JOIN budget_versions v ON v.id = l.budget_version_id"
            " AND v.organization_id = l.organization_id WHERE v.project_id = :p AND v.organization_id = :o"
            " AND v.kind = 'approved_baseline' AND v.status = 'approved'"
        ),
        {"p": project_id, "o": org},
    )
    if total is None:
        out.statuses.append(Status("budget", "missing", "There is no approved baseline budget."))
        return
    paid = sum(
        (o.amount for o in out.obligations if o.direction == "out" and o.is_cash), Decimal(0)
    )
    out.unscheduled_budget = max(Decimal(0), Decimal(total) - paid)
    out.statuses.append(
        Status(
            "budget", "partial", "The budget has no dates: its remainder is shown as unscheduled."
        )
    )
