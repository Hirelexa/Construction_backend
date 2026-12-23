"""Cash flow and profit and loss. Nothing is entered by hand and nothing is stored: every figure is
worked out when read, from payments, expenses, investments, bank interest and charges, the recorded
completion percentage, and the marketing spend log (read only, so marketing is counted once).

One query per statement, with GROUP BY: the facts of each stream are put side by side (UNION ALL)
and
grouped, never joined to each other first, because joining payments to invoices first would multiply
the totals.
"""

# ruff: noqa: S608, E501  (SQL text: fragments are fixed constants and every value is a bound parameter)

import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text

from app.core.errors import UnprocessableError
from app.modules.auth.dependencies import AuthContext
from app.modules.finance.base import FinanceBase
from app.modules.finance.common import money, month_start, next_month
from app.modules.finance.repository import InvoiceFilters
from app.modules.finance.schemas import (
    CashFlowOut,
    CashFlowPoint,
    ExpectedInflow,
    HeadTotal,
    ProfitLossOut,
    WaterfallStep,
)

MAX_DAYS = 1100


def bucket_sql(column: str, granularity: str) -> str:
    """The period label of a date column: 2026-11 or 2026-Q4."""
    if granularity == "quarter":
        return f"(to_char({column}, 'YYYY') || '-Q' || to_char({column}, 'Q'))"
    return f"to_char({column}, 'YYYY-MM')"


def periods(start: date, end: date, granularity: str) -> list[str]:
    """Every period label from ``start`` up to (not including) ``end``, in order."""
    labels: list[str] = []
    day = month_start(start)
    while day < end:
        label = (
            f"{day.year}-Q{(day.month - 1) // 3 + 1}"
            if granularity == "quarter"
            else day.strftime("%Y-%m")
        )
        if label not in labels:
            labels.append(label)
        day = next_month(day)
    return labels


class ReportService(FinanceBase):
    def _range(
        self, date_from: date | None, date_to: date | None, today: date
    ) -> tuple[date, date]:
        end = date_to or today + timedelta(days=1)
        start = date_from or month_start(end - timedelta(days=1)).replace(month=1)
        if not start < end:
            raise UnprocessableError("'from' must be before 'to'.")
        if (end - start).days > MAX_DAYS:
            raise UnprocessableError(f"The range can be at most {MAX_DAYS} days.")
        return start, end

    async def _inflow_sources(self, params: dict[str, Any]) -> list[HeadTotal]:
        """The money in, by where it came from: the milestone each payment paid (over all
        buyers), payments not yet applied to an invoice, and bank interest. Built from the same
        rows as ``inflow``, so the parts add up to it."""
        paid_for = (
            await self.session.execute(
                text(
                    "SELECT coalesce(i.milestone_name, 'Other invoices') AS head, "
                    "sum(a.amount) AS total FROM payment_allocations a "
                    "JOIN payments p ON p.id = a.payment_id AND p.organization_id = a.organization_id "
                    "JOIN invoices i ON i.id = a.invoice_id AND i.organization_id = a.organization_id "
                    "WHERE a.organization_id = :org AND p.project_id = :project "
                    "AND p.status = 'recorded' AND a.voided_at IS NULL "
                    "AND p.received_on >= :d_from AND p.received_on < :d_to GROUP BY 1"
                ),
                params,
            )
        ).all()
        payments = await self.session.scalar(
            text(
                "SELECT coalesce(sum(amount), 0) FROM payments WHERE organization_id = :org "
                "AND project_id = :project AND status = 'recorded' "
                "AND received_on >= :d_from AND received_on < :d_to"
            ),
            params,
        )
        interest = await self.session.scalar(
            text(
                "SELECT coalesce(sum(a.amount), 0) FROM bank_adjustments a "
                "JOIN bank_accounts k ON k.id = a.bank_account_id "
                "AND k.organization_id = a.organization_id "
                "WHERE a.organization_id = :org AND k.project_id = :project "
                "AND a.kind = 'interest' AND a.voided_at IS NULL "
                "AND a.adj_date >= :d_from AND a.adj_date < :d_to"
            ),
            params,
        )
        sources: dict[str, Decimal] = {str(r.head): Decimal(r.total) for r in paid_for}
        unapplied = Decimal(payments or 0) - sum(sources.values(), Decimal(0))
        if unapplied > 0:
            sources["Not yet applied to an invoice"] = unapplied
        if interest and Decimal(interest) > 0:
            sources["Bank interest"] = Decimal(interest)
        return [
            HeadTotal(head=h, amount=money(a))
            for h, a in sorted(sources.items(), key=lambda kv: -kv[1])
        ]

    async def cash_flow(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        *,
        date_from: date | None,
        date_to: date | None,
        granularity: str,
    ) -> CashFlowOut:
        project = await self.project(auth, project_id)
        start, end = self._range(date_from, date_to, project.today)
        params = {"org": auth.organization.id, "project": project_id, "d_from": start, "d_to": end}
        facts = f"""
            WITH facts AS (
              SELECT 'equity' AS stream, invested_on AS d, amount AS a, '' AS head
                FROM investments WHERE organization_id = :org AND project_id = :project
                 AND voided_at IS NULL AND kind = 'equity'
                 AND invested_on >= :d_from AND invested_on < :d_to
              UNION ALL
              SELECT 'loan', invested_on, amount, ''
                FROM investments WHERE organization_id = :org AND project_id = :project
                 AND voided_at IS NULL AND kind = 'loan'
                 AND invested_on >= :d_from AND invested_on < :d_to
              UNION ALL
              SELECT 'inflow', received_on, amount, ''
                FROM payments WHERE organization_id = :org AND project_id = :project
                 AND status = 'recorded' AND received_on >= :d_from AND received_on < :d_to
              UNION ALL
              SELECT 'inflow', a.adj_date, a.amount, ''
                FROM bank_adjustments a
                JOIN bank_accounts k ON k.id = a.bank_account_id AND k.organization_id = a.organization_id
               WHERE a.organization_id = :org AND k.project_id = :project AND a.kind = 'interest'
                 AND a.voided_at IS NULL AND a.adj_date >= :d_from AND a.adj_date < :d_to
              UNION ALL
              SELECT 'outflow', e.expense_date, e.amount, h.name
                FROM expenses e
                JOIN expense_heads h ON h.id = e.head_id AND h.organization_id = e.organization_id
               WHERE e.organization_id = :org AND e.project_id = :project AND e.voided_at IS NULL
                 AND e.expense_date >= :d_from AND e.expense_date < :d_to
              UNION ALL
              SELECT 'outflow', a.adj_date, a.amount, 'Bank charges'
                FROM bank_adjustments a
                JOIN bank_accounts k ON k.id = a.bank_account_id AND k.organization_id = a.organization_id
               WHERE a.organization_id = :org AND k.project_id = :project AND a.kind = 'charges'
                 AND a.voided_at IS NULL AND a.adj_date >= :d_from AND a.adj_date < :d_to
              UNION ALL
              SELECT 'outflow', f.entry_date, f.amount, 'Loan servicing'
                FROM bank_financing_entries f
               WHERE f.organization_id = :org AND f.project_id = :project AND f.kind <> 'drawdown'
                 AND f.voided_at IS NULL AND f.entry_date >= :d_from AND f.entry_date < :d_to
              UNION ALL
              SELECT 'outflow', spend_date, amount, 'Marketing'
                FROM spend_entries WHERE organization_id = :org AND project_id = :project
                 AND voided_at IS NULL AND spend_date >= :d_from AND spend_date < :d_to
              UNION ALL
              SELECT 'outflow', q.settled_on, q.amount, 'Customer refunds'
                FROM (SELECT r.*, row_number() OVER (
                               PARTITION BY r.settlement_id, r.amount
                               ORDER BY r.settled_on, r.id) AS nth
                        FROM refund_requests r
                       WHERE r.organization_id = :org AND r.project_id = :project
                         AND r.status IN ('settled', 'reconciled')
                         AND r.settled_on IS NOT NULL) q
               WHERE q.settled_on >= :d_from AND q.settled_on < :d_to
                 AND q.nth > (SELECT count(*) FROM expenses e
                               WHERE e.organization_id = q.organization_id
                                 AND e.project_id = q.project_id AND e.voided_at IS NULL
                                 AND e.origin = 'refund' AND e.settlement_id = q.settlement_id
                                 AND e.amount = q.amount)
            )
            SELECT {bucket_sql("d", granularity)} AS period, stream, head, sum(a) AS total
              FROM facts GROUP BY 1, 2, 3
        """
        rows = (await self.session.execute(text(facts), params)).all()
        expected = (
            await self.session.execute(
                text(
                    f"SELECT {bucket_sql('due_date', granularity)} AS period, "
                    "sum(total_amount - received_amount) AS total FROM invoices "
                    "WHERE organization_id = :org AND project_id = :project AND voided_at IS NULL "
                    "AND received_amount < total_amount AND due_date >= :d_from AND due_date < :d_to "
                    "GROUP BY 1 ORDER BY 1"
                ),
                params,
            )
        ).all()
        # The invoice tiles' own figure, so this page and the Dashboard cannot disagree.
        invoices = await self.repo.invoice_stats(
            auth.organization.id, project_id, InvoiceFilters(), project.today
        )

        labels = periods(start, end, granularity)
        by: dict[str, dict[str, Decimal]] = {
            label: {
                "equity": Decimal(0),
                "loan": Decimal(0),
                "inflow": Decimal(0),
                "outflow": Decimal(0),
            }
            for label in labels
        }
        heads: dict[str, Decimal] = {}
        for r in rows:
            by.setdefault(
                r.period,
                {
                    "equity": Decimal(0),
                    "loan": Decimal(0),
                    "inflow": Decimal(0),
                    "outflow": Decimal(0),
                },
            )[r.stream] += Decimal(r.total)
            if r.stream == "outflow":
                heads[r.head] = heads.get(r.head, Decimal(0)) + Decimal(r.total)

        series: list[CashFlowPoint] = []
        running = Decimal(0)
        for label in sorted(by):
            v = by[label]
            invested = v["equity"] + v["loan"]
            net = invested + v["inflow"] - v["outflow"]
            running += net
            series.append(
                CashFlowPoint(
                    period=label,
                    invested=money(invested),
                    inflow=money(v["inflow"]),
                    outflow=money(v["outflow"]),
                    net=money(net),
                    cash_in_hand=money(running),
                )
            )
        equity = sum((v["equity"] for v in by.values()), Decimal(0))
        loans = sum((v["loan"] for v in by.values()), Decimal(0))
        inflow = sum((v["inflow"] for v in by.values()), Decimal(0))
        outflow = sum((v["outflow"] for v in by.values()), Decimal(0))
        return CashFlowOut(
            date_from=start,
            date_to=end,
            granularity=granularity,
            equity=money(equity),
            loans=money(loans),
            invested=money(equity + loans),
            inflow=money(inflow),
            outflow=money(outflow),
            cash_in_hand=money(equity + loans + inflow - outflow),
            series=series,
            outflow_by_head=[
                HeadTotal(head=h, amount=money(a))
                for h, a in sorted(heads.items(), key=lambda kv: -kv[1])
            ],
            inflow_by_source=await self._inflow_sources(params),
            expected_inflow=[
                ExpectedInflow(period=r.period, amount=money(r.total)) for r in expected
            ],
            open_invoices_total=money(invoices.pending),
        )

    async def profit_loss(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        *,
        date_from: date | None,
        date_to: date | None,
    ) -> ProfitLossOut:
        """Revenue by percentage of completion, other income, costs by head, and the profit. A
        management view, not statutory accounts: whether revenue is recognised over time or at
        transfer
        is for the company's accountant to decide."""
        project = await self.project(auth, project_id)
        start, end = self._range(date_from, date_to, project.today)
        last_day = end - timedelta(days=1)
        params: dict[str, Any] = {
            "org": auth.organization.id,
            "project": project_id,
            "d_from": start,
            "d_to": end,
            "d_last": last_day,
            "tz": project.timezone,
        }
        revenue_row = (
            await self.session.execute(
                text(
                    """
                    WITH pct AS (
                      SELECT
                        coalesce((SELECT percent_complete FROM completion_snapshots
                                   WHERE project_id = :project AND as_of <= :d_last
                                   ORDER BY as_of DESC LIMIT 1), 0) AS p_end,
                        coalesce((SELECT percent_complete FROM completion_snapshots
                                   WHERE project_id = :project AND as_of < :d_from
                                   ORDER BY as_of DESC LIMIT 1), 0) AS p_before
                    )
                    SELECT
                      coalesce(sum(b.agreement_value
                        * (pct.p_end - CASE WHEN b.booked_on < :d_from THEN pct.p_before ELSE 0 END)
                        / 100) FILTER (WHERE b.status <> 'cancelled' AND b.booked_on < :d_to), 0) AS earned,
                      coalesce(sum(b.agreement_value * pct.p_before / 100)
                        FILTER (WHERE b.status = 'cancelled' AND b.booked_on < :d_from
                                AND (b.cancelled_at AT TIME ZONE :tz)::date >= :d_from
                                AND (b.cancelled_at AT TIME ZONE :tz)::date < :d_to), 0) AS reversed,
                      0 AS unused
                    FROM bookings b CROSS JOIN pct
                    WHERE b.organization_id = :org AND b.project_id = :project
                    """
                ),
                params,
            )
        ).one()
        completion = (
            await self.session.execute(
                text(
                    "SELECT percent_complete FROM completion_snapshots "
                    "WHERE project_id = :project AND as_of <= :d_last ORDER BY as_of DESC LIMIT 1"
                ),
                params,
            )
        ).scalar_one_or_none()
        income_row = (
            await self.session.execute(
                text(
                    """
                    SELECT
                      (SELECT coalesce(sum(a.amount), 0) FROM bank_adjustments a
                         JOIN bank_accounts k ON k.id = a.bank_account_id
                                             AND k.organization_id = a.organization_id
                        WHERE a.organization_id = :org AND k.project_id = :project
                          AND a.kind = 'interest' AND a.voided_at IS NULL
                          AND a.adj_date >= :d_from AND a.adj_date < :d_to) AS interest,
                      (SELECT coalesce(sum(s.forfeited_amount), 0) FROM cancellation_settlements s
                        WHERE s.organization_id = :org AND s.project_id = :project
                          AND (s.decided_at AT TIME ZONE :tz)::date >= :d_from
                          AND (s.decided_at AT TIME ZONE :tz)::date < :d_to) AS forfeited
                    """
                ),
                params,
            )
        ).one()
        cost_rows = (
            await self.session.execute(
                text(
                    """
                    SELECT h.name AS head, sum(e.amount) AS total
                      FROM expenses e
                      JOIN expense_heads h ON h.id = e.head_id AND h.organization_id = e.organization_id
                     WHERE e.organization_id = :org AND e.project_id = :project AND e.voided_at IS NULL
                       AND h.kind IN ('operating', 'commission')
                       AND e.expense_date >= :d_from AND e.expense_date < :d_to
                     GROUP BY h.name
                    UNION ALL
                    SELECT 'Bank charges', sum(a.amount) FROM bank_adjustments a
                      JOIN bank_accounts k ON k.id = a.bank_account_id
                                          AND k.organization_id = a.organization_id
                     WHERE a.organization_id = :org AND k.project_id = :project
                       AND a.kind = 'charges' AND a.voided_at IS NULL
                       AND a.adj_date >= :d_from AND a.adj_date < :d_to
                    HAVING sum(a.amount) IS NOT NULL
                    UNION ALL
                    SELECT 'Marketing', sum(amount) FROM spend_entries
                     WHERE organization_id = :org AND project_id = :project AND voided_at IS NULL
                       AND spend_date >= :d_from AND spend_date < :d_to
                    HAVING sum(amount) IS NOT NULL
                    """
                ),
                params,
            )
        ).all()

        revenue = Decimal(revenue_row.earned) - Decimal(revenue_row.reversed)
        interest = Decimal(income_row.interest)
        forfeited = Decimal(income_row.forfeited)
        costs = sorted(((r.head, Decimal(r.total)) for r in cost_rows), key=lambda item: -item[1])
        total_costs = sum((a for _, a in costs), Decimal(0))
        profit = revenue + interest + forfeited - total_costs
        waterfall = [WaterfallStep(label="Revenue", amount=money(revenue), kind="revenue")]
        if interest:
            waterfall.append(
                WaterfallStep(label="Bank interest", amount=money(interest), kind="income")
            )
        if forfeited:
            waterfall.append(
                WaterfallStep(
                    label="Forfeited on cancellations", amount=money(forfeited), kind="income"
                )
            )
        waterfall += [WaterfallStep(label=h, amount=money(-a), kind="cost") for h, a in costs]
        waterfall.append(WaterfallStep(label="Profit", amount=money(profit), kind="profit"))
        return ProfitLossOut(
            date_from=start,
            date_to=end,
            revenue=money(revenue),
            other_income=money(interest + forfeited),
            interest=money(interest),
            forfeited=money(forfeited),
            costs=[HeadTotal(head=h, amount=money(a)) for h, a in costs],
            total_costs=money(total_costs),
            profit=money(profit),
            waterfall=waterfall,
            completion_percent=money(completion) if completion is not None else None,
        )
