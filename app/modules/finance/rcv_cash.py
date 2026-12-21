# ruff: noqa: E501, S608 - long prose lines and fixed SQL fragments
"""Why the legacy cash flow and the verified cash forecast differ, measure by measure.

The legacy ``/cash-flow`` counts every *recorded* receipt as cash. The forecast counts a receipt as
actual only when the bank (a confirmed match) or verified evidence says it cleared, and expects the
rest. Neither is wrong: they answer different questions. This breakdown puts the measures side by
side and accounts for the whole difference. A payment is in exactly one of cleared or unreconciled,
so nothing is counted twice, and the two always add up to the recorded total.
"""

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import planning_contract as c
from app.core.errors import UnprocessableError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.forecast.interface import opening_anchor
from app.modules.planhub.interface import require_project

ZERO = Decimal("0.00")


class Measure(c.Wire):
    key: c.Name
    label: c.Text
    amount: c.Money | None
    note: c.Text | None = None


class Explained(c.Wire):
    key: c.Name
    label: c.Text
    amount: c.Money
    counted_by_legacy: c.Flag
    counted_by_forecast: c.Flag


class CashReconciliation(c.Wire):
    date_from: c.Date
    date_to: c.Date
    currency: c.Currency
    measures: list[Measure]
    legacy_cash_inflow: c.Amount
    forecast_actual_inflow: c.Amount
    difference: c.Money
    explained: list[Explained]
    unexplained: c.Money
    issues: list[c.Issue]


class CashService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _sum(self, sql: str, **params: object) -> Decimal:
        value = await self.session.scalar(text(sql), params)
        return Decimal(value or 0).quantize(Decimal("0.01"))

    async def reconcile(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        date_from: date,
        date_to: date,
        opening_source_id: uuid.UUID | None,
    ) -> CashReconciliation:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        if date_from >= date_to:
            raise UnprocessableError("date_to is exclusive and must be after date_from.")
        p = {"p": project_id, "o": org, "a": date_from, "z": date_to}
        base = (
            "FROM payments p WHERE p.project_id = :p AND p.organization_id = :o AND p.status = 'recorded'"
            " AND p.received_on >= :a AND p.received_on < :z"
        )
        cleared_flag = (
            "(EXISTS (SELECT 1 FROM reconciliation_matches m WHERE m.payment_id = p.id AND m.status = 'confirmed')"
            " OR EXISTS (SELECT 1 FROM payment_submissions s WHERE s.payment_id = p.id"
            " AND s.verification = 'verified' AND s.settlement = 'cleared'))"
        )
        recorded = await self._sum("SELECT sum(p.amount) " + base, **p)
        verified = await self._sum(
            "SELECT sum(p.amount) " + base + " AND EXISTS (SELECT 1 FROM payment_submissions s"
            " WHERE s.payment_id = p.id AND s.verification = 'verified')",
            **p,
        )
        cleared = await self._sum("SELECT sum(p.amount) " + base + " AND " + cleared_flag, **p)
        allocated = await self._sum("SELECT sum(p.allocated_amount) " + base, **p)
        unreconciled = recorded - cleared
        financing = await self._sum(
            "SELECT sum(amount) FROM investments WHERE project_id = :p AND organization_id = :o"
            " AND voided_at IS NULL AND invested_on >= :a AND invested_on < :z",
            **p,
        )
        interest = await self._sum(
            "SELECT sum(a.amount) FROM bank_adjustments a JOIN bank_accounts k ON k.id = a.bank_account_id"
            " AND k.organization_id = a.organization_id WHERE a.organization_id = :o AND k.project_id = :p"
            " AND a.kind = 'interest' AND a.voided_at IS NULL AND a.adj_date >= :a AND a.adj_date < :z",
            **p,
        )
        # What the legacy page calls inflow, and what the forecast treats as actual cash in.
        legacy = recorded + financing + interest
        forecast_actual = cleared + financing
        issues: list[c.Issue] = []
        explained = [
            Explained(
                key="uncleared_receipts",
                label="Receipts recorded but not yet cleared by the bank: cash to the legacy page, expected to the forecast",
                amount=unreconciled,
                counted_by_legacy=True,
                counted_by_forecast=False,
            ),
            Explained(
                key="bank_interest",
                label="Bank interest: in the legacy page, not a forecast receipt",
                amount=interest,
                counted_by_legacy=True,
                counted_by_forecast=False,
            ),
        ]
        difference = legacy - forecast_actual
        unexplained = difference - sum((e.amount for e in explained), ZERO)
        if unexplained != 0:
            issues.append(
                c.Issue(
                    code="unexplained_difference",
                    message="Part of the difference is not accounted for. Report it.",
                    severity="blocking",
                )
            )
        available: Decimal | None = None
        restricted: Decimal | None = None
        note = "Give opening_source_id to see available and restricted cash."
        if opening_source_id is not None:
            balance, anchor_day, why = await opening_anchor(
                self.session, org, project_id, opening_source_id, date_from
            )
            if balance is None or anchor_day is None:
                note = why or "The opening balance is unknown."
            else:
                pre = {"p": project_id, "o": org, "a": anchor_day, "z": date_from}
                moved_in = await self._sum(
                    "SELECT sum(p.amount) " + base + " AND " + cleared_flag, **pre
                )
                out = await self._sum(
                    "SELECT sum(amount) FROM expenses WHERE project_id = :p AND organization_id = :o"
                    " AND voided_at IS NULL AND expense_date >= :a AND expense_date < :z",
                    **pre,
                )
                closing = (
                    balance
                    + moved_in
                    - out
                    + cleared
                    + financing
                    - await self._sum(
                        "SELECT sum(amount) FROM expenses WHERE project_id = :p AND organization_id = :o"
                        " AND voided_at IS NULL AND expense_date >= :a AND expense_date < :z",
                        **p,
                    )
                )
                percent = await self.session.scalar(
                    text(
                        "SELECT value FROM finance_configurations WHERE project_id = :p AND"
                        " organization_id = :o AND key = 'restricted_cash_percent'"
                    ),
                    {"p": project_id, "o": org},
                )
                restricted = max(ZERO, closing) * Decimal(str(percent or 0)) / Decimal(100)
                restricted = restricted.quantize(Decimal("0.01"))
                available = closing - restricted
                note = "Reconciled opening plus cleared movements; restricted by the project's configured share."
        currency = str(
            await self.session.scalar(
                text(
                    "SELECT currency FROM planning_configurations WHERE project_id = :p AND organization_id = :o"
                ),
                {"p": project_id, "o": org},
            )
            or "INR"
        )
        return CashReconciliation(
            date_from=date_from,
            date_to=date_to,
            currency=currency,
            measures=[
                Measure(key="recorded_receipts", label="Recorded receipts", amount=recorded),
                Measure(
                    key="verified_receipts",
                    label="Verified receipts (evidence checked)",
                    amount=verified,
                ),
                Measure(key="bank_cleared_receipts", label="Bank-cleared receipts", amount=cleared),
                Measure(
                    key="unreconciled_receipts", label="Unreconciled receipts", amount=unreconciled
                ),
                Measure(key="allocated_payments", label="Allocated to invoices", amount=allocated),
                Measure(
                    key="unallocated_payments",
                    label="Not allocated to an invoice",
                    amount=recorded - allocated,
                ),
                Measure(key="available_cash", label="Available cash", amount=available, note=note),
                Measure(
                    key="restricted_cash", label="Restricted cash", amount=restricted, note=note
                ),
            ],
            legacy_cash_inflow=legacy,
            forecast_actual_inflow=forecast_actual,
            difference=difference,
            explained=explained,
            unexplained=unexplained,
            issues=issues,
        )
