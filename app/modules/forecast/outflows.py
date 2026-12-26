# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Read-only outflow adapters: what the project will pay, from the ERP records that already say so.

The ERP's own records are the source of truth; nothing here writes or copies them. Each rupee is
counted once, at the furthest stage it has reached:

    planned -> committed -> certified -> approved -> scheduled -> actual (cleared)

and an amount past its date is ``overdue``. A source that does not exist in this ERP is reported
``missing`` with the dependency named, a source that exists but cannot say everything is ``partial``:
the forecast then says it is incomplete. Missing data is never read as zero.

Sources used: contractor invoices and payments, unbilled labour cost, pay runs and salary
structures (split over the projects an employee is assigned to), approved marketing budgets and loan
interest. Expenses, marketing spend and refunds are read in ``sources`` and are told here which of
their records are the same cash as a contractor payment, so a payment is counted once.
"""

import calendar
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.forecast.engine import Obligation, money
from app.modules.forecast.sources import Loaded, Status, _oid

# What the ERP does not have at all. Each names the module that would have to exist.
MISSING = (
    (
        "other_liabilities",
        "Dependency: a liabilities register. Statutory fees, land consideration and legal obligations carry no amounts and no paid status in this ERP, so they are not forecast.",
    ),
)
OUTFLOW_SOURCES = (
    "contractor_bills",
    "contractor_work_orders",
    "site_labour",
    "wage_registers",
    "payroll",
    "expenses",
    "marketing_spend",
    "marketing_budget",
    "refunds",
    "loan_interest",
    "loan_repayments",
    "procurement",
    *(m[0] for m in MISSING),
)


def month_end(month: date) -> date:
    return date(month.year, month.month, calendar.monthrange(month.year, month.month)[1])


def add_months(day: date, n: int) -> date:
    k = day.year * 12 + day.month - 1 + n
    return date(k // 12, k % 12 + 1, 1)


def _stage(due: date | None, as_of: date, category: str) -> tuple[str, date | None]:
    """A date in the past makes an unpaid amount overdue; it is then expected now."""
    if due is not None and due < as_of:
        return "overdue", as_of
    return category, due


async def _terms(session: AsyncSession, org: uuid.UUID, project_id: uuid.UUID) -> int | None:
    """Days from the end of a bill's period to payment, from the project's forecast settings."""
    days = await session.scalar(
        text(
            "SELECT contractor_payment_days FROM forecast_settings WHERE project_id = :p"
            " AND organization_id = :o"
        ),
        {"p": project_id, "o": org},
    )
    return int(days) if days is not None else None


async def load_outflows(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    *,
    as_of: date,
    date_from: date,
    date_to: date,
    since: date,
    out: Loaded,
) -> set[uuid.UUID]:
    """Add the outflow obligations and their statuses to ``out``. Returns the expense ids that are
    the same cash as a contractor payment (matched on reference and amount), which the expense
    adapter must not count again."""
    terms = await _terms(session, org, project_id)
    matched = await _contractor(session, org, project_id, as_of, since, terms, out)
    await _labour(session, org, project_id, as_of, terms, out)
    await _payroll(session, org, project_id, as_of, date_from, date_to, since, out)
    await _marketing_budget(session, org, project_id, as_of, date_from, date_to, out)
    await _loan_interest(session, org, project_id, as_of, date_from, date_to, out)
    await _procurement(session, org, project_id, as_of, out)
    for source, why in MISSING:
        out.statuses.append(Status(source, "missing", why))
    return matched


async def _contractor(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    as_of: date,
    since: date,
    terms: int | None,
    out: Loaded,
) -> set[uuid.UUID]:
    invoices = (
        await session.execute(
            text(
                "SELECT i.id, i.invoice_no, i.status, i.period_end, i.net_amount, i.retention"
                " FROM contractor_invoices i JOIN contractor_work_orders w ON w.id = i.work_order_id"
                " AND w.organization_id = i.organization_id WHERE w.project_id = :p"
                " AND i.organization_id = :o AND i.status <> 'rejected'"
            ),
            {"p": project_id, "o": org},
        )
    ).all()
    payments = (
        await session.execute(
            text(
                "SELECT x.id, x.invoice_id, x.amount, x.paid_on, x.status, x.reference, x.updated_at"
                " FROM contractor_payments x JOIN contractor_invoices i ON i.id = x.invoice_id"
                " AND i.organization_id = x.organization_id JOIN contractor_work_orders w"
                " ON w.id = i.work_order_id AND w.organization_id = i.organization_id"
                " WHERE w.project_id = :p AND x.organization_id = :o AND x.status <> 'failed'"
            ),
            {"p": project_id, "o": org},
        )
    ).all()
    by_invoice: dict[uuid.UUID, list[Any]] = {}
    for pay in payments:
        by_invoice.setdefault(pay.invoice_id, []).append(pay)
    references = {
        (r.reference, Decimal(r.amount)): r.id
        for r in await session.execute(
            text(
                "SELECT id, reference, amount FROM expenses WHERE project_id = :p AND organization_id = :o"
                " AND voided_at IS NULL AND reference IS NOT NULL AND origin = 'manual'"
            ),
            {"p": project_id, "o": org},
        )
    }
    matched: set[uuid.UUID] = set()
    for inv in invoices:
        net = Decimal(inv.net_amount)
        due = (
            add_days(inv.period_end, terms) if terms is not None and inv.period_end else None
        )  # None: the ERP records no payment terms
        paid = Decimal(0)
        scheduled = Decimal(0)
        for pay in by_invoice.get(inv.id, []):
            amount = Decimal(pay.amount)
            if pay.reference and (pay.reference, amount) in references:
                matched.add(references[(pay.reference, amount)])
            if pay.status == "processed":
                paid += amount
                when = pay.paid_on or pay.updated_at.date()
                if when >= since and when <= as_of:
                    out.obligations.append(
                        Obligation(
                            id=pay.id,
                            direction="out",
                            stage="contractor",
                            source_type="contractor_payment",
                            source_id=pay.id,
                            amount=money(amount),
                            actual_on=when,
                            explanation=f"paid to contractor against {inv.invoice_no}",
                            is_cash=True,
                            category="actual",
                        )
                    )
            else:  # initiated: a payment the contractor module has queued
                scheduled += amount
                category, when_due = _stage(pay.paid_on or due, as_of, "scheduled")
                out.obligations.append(
                    Obligation(
                        id=pay.id,
                        direction="out",
                        stage="contractor",
                        source_type="contractor_payment",
                        source_id=pay.id,
                        amount=money(amount),
                        contract_due_on=pay.paid_on or due,
                        expected_on=when_due or as_of,
                        explanation=f"payment initiated against {inv.invoice_no}",
                        category=category,
                    )
                )
        rest = max(Decimal(0), net - paid - scheduled)
        if rest > 0 and inv.status != "paid":
            base = {
                "approved": "approved",
                "records_verified": "certified",
                "manpower_verified": "committed",
                "submitted": "committed",
            }[inv.status]
            category, when_due = _stage(due, as_of, base)
            why = {
                "approved": "approved payable, not yet scheduled",
                "certified": "certified by site records, awaiting approval",
                "committed": "claimed by the contractor, awaiting verification",
            }[base]
            out.obligations.append(
                Obligation(
                    id=_oid("contractor-invoice", inv.id),
                    direction="out",
                    stage="contractor",
                    source_type="contractor_invoice",
                    source_id=inv.id,
                    amount=money(rest),
                    contract_due_on=due,
                    expected_on=when_due,
                    explanation=f"{inv.invoice_no}: {why}"
                    + ("" if due is not None else " (no payment terms recorded: undated)"),
                    category=category,
                )
            )
        retention = Decimal(inv.retention)
        if retention > 0 and inv.status in ("approved", "paid"):
            out.obligations.append(
                Obligation(
                    id=_oid("contractor-retention", inv.id),
                    direction="out",
                    stage="contractor",
                    source_type="contractor_retention",
                    source_id=inv.id,
                    amount=money(retention),
                    explanation=f"{inv.invoice_no}: retention held, release date not recorded",
                    category="committed",
                )
            )
    work_orders = await session.scalar(
        text(
            "SELECT count(*) FROM contractor_work_orders WHERE project_id = :p AND organization_id = :o"
            " AND status = 'active'"
        ),
        {"p": project_id, "o": org},
    )
    out.statuses.append(
        Status(
            "contractor_bills",
            "current" if terms is not None or not invoices else "partial",
            None
            if terms is not None or not invoices
            else "Invoices are counted, but the ERP records no payment terms, so unpaid ones have no date (set contractor_payment_days in the forecast settings).",
        )
    )
    out.statuses.append(
        Status(
            "contractor_work_orders",
            "partial" if work_orders else "current",
            "Work orders carry no contract value, so work not yet billed cannot be forecast."
            if work_orders
            else None,
        )
    )
    return matched


def add_days(day: date, n: int) -> date:
    from datetime import timedelta

    return day + timedelta(days=n)


async def _labour(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    as_of: date,
    terms: int | None,
    out: Loaded,
) -> None:
    """Labour already worked but not yet in a contractor invoice (the invoice, once it exists, is the
    obligation, so the same muster roll is never counted twice)."""
    rows = (
        await session.execute(
            text(
                "SELECT e.id, e.total, e.period FROM labour_cost_entries e WHERE e.project_id = :p"
                " AND e.organization_id = :o AND NOT EXISTS (SELECT 1 FROM contractor_invoice_muster_rolls m"
                " JOIN contractor_invoices i ON i.id = m.invoice_id AND i.organization_id = m.organization_id"
                " WHERE m.muster_roll_id = e.muster_roll_id AND m.organization_id = e.organization_id"
                " AND i.status <> 'rejected')"
            ),
            {"p": project_id, "o": org},
        )
    ).all()
    for r in rows:
        base = add_days(month_end(r.period), terms) if terms is not None else None
        category, when = _stage(base, as_of, "committed")
        out.obligations.append(
            Obligation(
                id=_oid("labour", r.id),
                direction="out",
                stage="contractor",
                source_type="labour_cost",
                source_id=r.id,
                amount=money(Decimal(r.total)),
                contract_due_on=base,
                expected_on=when,
                explanation="labour worked, not yet invoiced"
                + ("" if base is not None else " (no payment terms recorded: undated)"),
                category=category,
            )
        )
    out.statuses.append(Status("site_labour", "current"))
    out.statuses.append(
        Status(
            "wage_registers",
            "current",
            "Contractor wage registers are the contractor's own payroll; the contractor's invoice covers them, so they are not counted again.",
        )
    )


async def _payroll(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    as_of: date,
    date_from: date,
    date_to: date,
    since: date,
    out: Loaded,
) -> None:
    mine = {
        r.employee_id: int(r.k)
        for r in await session.execute(
            text(
                "SELECT ep.employee_id, (SELECT count(*) FROM employee_projects x WHERE"
                " x.employee_id = ep.employee_id AND x.organization_id = :o) AS k FROM employee_projects ep"
                " WHERE ep.project_id = :p AND ep.organization_id = :o"
            ),
            {"p": project_id, "o": org},
        )
    }
    anywhere = {
        r.employee_id
        for r in await session.execute(
            text("SELECT DISTINCT employee_id FROM employee_projects WHERE organization_id = :o"),
            {"o": org},
        )
    }
    slips = (
        await session.execute(
            text(
                "SELECT r.id AS run_id, r.pay_month, r.status, r.paid_at, s.employee_id, s.net_pay"
                " FROM hrms_pay_runs r JOIN hrms_payslips s ON s.pay_run_id = r.id"
                " AND s.organization_id = r.organization_id WHERE r.organization_id = :o"
                " AND r.pay_month >= :a AND r.pay_month <= :z"
            ),
            {"o": org, "a": date(since.year, since.month, 1), "z": date_to},
        )
    ).all()
    structures = (
        await session.execute(
            text(
                "SELECT employee_id, basic_pay, allowances, effective_from FROM hrms_salary_structures"
                " WHERE organization_id = :o AND status = 'active' AND employee_id IS NOT NULL"
            ),
            {"o": org},
        )
    ).all()
    if not slips and not structures:
        if mine:  # people are assigned to the project but nothing says what they are paid
            out.statuses.append(
                Status(
                    "payroll",
                    "missing",
                    "Dependency: no pay runs or salary structures exist for the assigned employees.",
                )
            )
        else:
            out.statuses.append(
                Status(
                    "payroll",
                    "partial",
                    "No employee is assigned to this project, so no payroll is attributed to it.",
                )
            )
        return
    runs: dict[uuid.UUID, dict[str, Any]] = {}
    unassigned = Decimal(0)
    for s in slips:
        run = runs.setdefault(
            s.run_id,
            {"month": s.pay_month, "status": s.status, "paid_at": s.paid_at, "share": Decimal(0)},
        )
        net = Decimal(s.net_pay)
        if s.employee_id in mine:
            run["share"] += net / mine[s.employee_id]
        elif (s.employee_id is None or s.employee_id not in anywhere) and s.status != "paid":
            unassigned += net
    months_with_run = {r["month"] for r in runs.values()}
    for run_id, run in runs.items():
        share = money(run["share"])
        if share <= 0:
            continue
        due = month_end(run["month"])
        if run["status"] == "paid":
            when = run["paid_at"].date() if run["paid_at"] else due
            if since <= when <= as_of:
                out.obligations.append(
                    Obligation(
                        id=_oid("payrun", run_id, project_id),
                        direction="out",
                        stage="payroll",
                        source_type="payroll_run",
                        source_id=run_id,
                        amount=share,
                        actual_on=when,
                        explanation=f"payroll of {run['month']:%b %Y}, paid (this project's share)",
                        is_cash=True,
                        category="actual",
                    )
                )
            continue
        base = "approved" if run["status"] == "approved" else "planned"
        category, when = _stage(due, as_of, base)
        out.obligations.append(
            Obligation(
                id=_oid("payrun", run_id, project_id),
                direction="out",
                stage="payroll",
                source_type="payroll_run",
                source_id=run_id,
                amount=share,
                contract_due_on=due,
                expected_on=when,
                explanation=f"payroll of {run['month']:%b %Y}, {run['status']} (this project's share)",
                category=category if run["status"] == "approved" else "planned",
            )
        )
    estimated = False
    month = date(max(as_of, date_from).year, max(as_of, date_from).month, 1)
    while month < date_to:
        if month not in months_with_run:
            gross = Decimal(0)
            for st in structures:
                if st.employee_id in mine and st.effective_from <= month_end(month):
                    gross += (Decimal(st.basic_pay) + Decimal(st.allowances)) / mine[st.employee_id]
            if gross > 0:
                estimated = True
                out.obligations.append(
                    Obligation(
                        id=_oid("payroll-estimate", project_id, month),
                        direction="out",
                        stage="payroll",
                        source_type="salary_structure",
                        source_id=_oid("payroll-estimate-source", project_id, month),
                        amount=money(gross),
                        expected_on=max(month_end(month), as_of),
                        explanation=f"payroll of {month:%b %Y} estimated from salary structures (gross, excluding overtime and employer charges)",
                        category="planned",
                    )
                )
        month = add_months(month, 1)
    problems: list[str] = []
    if not mine:
        problems.append(
            "No employee is assigned to this project, so no payroll is attributed to it."
        )
    if unassigned > 0:
        problems.append(
            f"{money(unassigned)} of unpaid payroll belongs to employees with no project and is in no project forecast."
        )
    if estimated:
        problems.append("Months without a pay run are estimated from salary structures.")
    out.statuses.append(
        Status("payroll", "partial" if problems else "current", " ".join(problems) or None)
    )


async def _marketing_budget(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    as_of: date,
    date_from: date,
    date_to: date,
    out: Loaded,
) -> None:
    """The approved marketing budget of a month, less what has already been spent in that month
    (spend is counted once, as paid, by the spend adapter)."""
    this_month = date(as_of.year, as_of.month, 1)
    plans = (
        await session.execute(
            text(
                "SELECT DISTINCT ON (month) id, month, (funnel->>'budget')::numeric AS budget, version"
                " FROM marketing_plans WHERE project_id = :p AND organization_id = :o"
                " AND status IN ('approved', 'active') AND month >= :a AND month < :z"
                " ORDER BY month, (status = 'active') DESC, version DESC, created_at DESC"
            ),
            {
                "p": project_id,
                "o": org,
                "a": max(this_month, date(date_from.year, date_from.month, 1)),
                "z": date_to,
            },
        )
    ).all()
    spent = {
        r.m: Decimal(r.total)
        for r in await session.execute(
            text(
                "SELECT date_trunc('month', spend_date)::date AS m, sum(amount) AS total FROM spend_entries"
                " WHERE project_id = :p AND organization_id = :o AND voided_at IS NULL GROUP BY 1"
            ),
            {"p": project_id, "o": org},
        )
    }
    for plan in plans:
        left = max(Decimal(0), Decimal(plan.budget or 0) - spent.get(plan.month, Decimal(0)))
        if left > 0:
            out.obligations.append(
                Obligation(
                    id=_oid("marketing-budget", plan.id),
                    direction="out",
                    stage="marketing",
                    source_type="marketing_plan",
                    source_id=plan.id,
                    source_version=plan.version,
                    amount=money(left),
                    expected_on=max(plan.month, as_of),
                    explanation=f"approved marketing budget of {plan.month:%b %Y}, not yet spent",
                    category="planned",
                )
            )
    out.statuses.append(Status("marketing_budget", "current"))


async def _loan_interest(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    as_of: date,
    date_from: date,
    date_to: date,
    out: Loaded,
) -> None:
    loans = (
        await session.execute(
            text(
                "SELECT id, amount, invested_on, interest_rate, source_name FROM investments WHERE project_id = :p"
                " AND organization_id = :o AND voided_at IS NULL AND kind = 'loan'"
            ),
            {"p": project_id, "o": org},
        )
    ).all()
    unpriced = [loan.source_name for loan in loans if loan.interest_rate is None]
    for loan in loans:
        if loan.interest_rate is None:
            continue
        month = add_months(date(max(as_of, date_from).year, max(as_of, date_from).month, 1), 0)
        while month < date_to:
            if month >= date(loan.invested_on.year, loan.invested_on.month, 1):
                out.obligations.append(
                    Obligation(
                        id=_oid("loan-interest", loan.id, month),
                        direction="out",
                        stage="financing_out",
                        source_type="loan_interest",
                        source_id=loan.id,
                        amount=money(
                            Decimal(loan.amount) * Decimal(loan.interest_rate) / Decimal(1200)
                        ),
                        expected_on=max(month_end(month), as_of),
                        explanation=f"interest of {month:%b %Y} on the {loan.source_name} loan: simple interest on the full principal (no repayment schedule is recorded)",
                        category="planned",
                    )
                )
            month = add_months(month, 1)
    out.statuses.append(
        Status(
            "loan_interest",
            "partial" if unpriced else "current",
            f"The loan from {', '.join(unpriced)} has no interest rate, so its interest is not forecast."
            if unpriced
            else ("Estimated as simple interest on the principal." if loans else None),
        )
    )
    out.statuses.append(
        Status(
            "loan_repayments",
            "missing" if loans else "current",
            "Dependency: a loan register with repayment schedules. Principal repayments are not recorded in this ERP."
            if loans
            else None,
        )
    )


# The RC5 obligation projection holds each supplier obligation portion once, with its stage replaced
# at source (an earmark becomes a commitment, a commitment becomes billed consumption, consumption is
# recorded and then cleared). Each portion is read here as up to four parts that never overlap:
# open commitment, billed but not yet paid, recorded (pending bank) and bank-cleared cash.
# Earmarks of approved requisitions are not RC4 commitments and are left out. The recorded and
# cleared parts are already rows of the RC4 cash register (written when a settlement is posted and
# cleared only by approved bank matches), so the cash rebuild skips them (stage ``procurement_cash``).
PROCUREMENT_CASH = "procurement_cash"


async def _procurement(
    session: AsyncSession, org: uuid.UUID, project_id: uuid.UUID, as_of: date, out: Loaded
) -> None:
    rows = (
        await session.execute(
            text(
                "SELECT o.id, o.obligation_key, o.source_kind, o.source_id, o.source_version, o.committed,"
                " o.consumed, o.recorded, o.cleared, o.expected_on, o.due_on, o.planned_on, o.budget_month,"
                " o.updated_at, l.department_id, l.cost_center_id, l.category_id, l.campaign_id"
                " FROM procurement_obligations o LEFT JOIN fpna_plan_lines l ON l.plan_id = o.budget_plan_id"
                " AND l.key = o.budget_line_key AND l.organization_id = o.organization_id"
                " WHERE o.project_id = :p AND o.organization_id = :o AND o.closed IS FALSE"
                " AND (o.committed > 0 OR o.consumed > 0 OR o.recorded > 0 OR o.cleared > 0)"
                " ORDER BY o.obligation_key LIMIT 20000"
            ),
            {"p": project_id, "o": org},
        )
    ).all()
    unmapped = 0
    for r in rows:
        dims = (
            (r.department_id, r.cost_center_id, r.category_id, r.campaign_id)
            if r.department_id is not None
            else None
        )
        unmapped += dims is None
        month = r.budget_month
        common: dict[str, Any] = {
            "direction": "out",
            "source_type": f"procurement_{r.source_kind}",
            "source_id": r.source_id,
            "source_version": r.source_version,
            "dims": dims,
            "budget_month": month,
            "planned_on": r.planned_on,
        }
        committed = Decimal(r.committed)
        billed = max(Decimal(0), Decimal(r.consumed) - Decimal(r.recorded))
        pending = max(Decimal(0), Decimal(r.recorded) - Decimal(r.cleared))
        cleared = Decimal(r.cleared)
        if committed > 0:
            out.obligations.append(
                Obligation(
                    id=_oid("procurement", r.obligation_key, "committed"),
                    stage="procurement",
                    amount=money(committed),
                    expected_on=max(r.expected_on or as_of, as_of),
                    contract_due_on=r.expected_on,
                    category="committed",
                    explanation=f"{r.obligation_key}: open purchase commitment",
                    **common,
                )
            )
        if billed > 0:
            due = r.due_on or r.expected_on
            out.obligations.append(
                Obligation(
                    id=_oid("procurement", r.obligation_key, "billed"),
                    stage="procurement",
                    amount=money(billed),
                    expected_on=max(due or as_of, as_of),
                    contract_due_on=due,
                    category="overdue" if due is not None and due < as_of else "approved",
                    explanation=f"{r.obligation_key}: supplier bill not yet paid",
                    **common,
                )
            )
        if pending > 0:
            out.obligations.append(
                Obligation(
                    id=_oid("procurement", r.obligation_key, "recorded"),
                    stage=PROCUREMENT_CASH,
                    amount=money(pending),
                    expected_on=as_of,
                    category="scheduled",
                    explanation=f"{r.obligation_key}: paid, awaiting bank clearance",
                    **common,
                )
            )
        if cleared > 0:
            out.obligations.append(
                Obligation(
                    id=_oid("procurement", r.obligation_key, "cleared"),
                    stage=PROCUREMENT_CASH,
                    amount=money(cleared),
                    settled=money(cleared),
                    actual_on=r.updated_at.date(),
                    is_cash=True,
                    category="actual",
                    explanation=f"{r.obligation_key}: supplier payment cleared by the bank",
                    **common,
                )
            )
    out.statuses.append(
        Status(
            "procurement", "partial", f"{unmapped} procurement line(s) name no usable budget line."
        )
        if unmapped
        else Status("procurement", "current")
    )
