"""Bank reconciliation: statements, matching and closing a month.

The rules that matter most:
- A match pairs one bank line with one book entry (a payment, an expense or an interest or charges
  adjustment). One function, ``_confirm``, makes every confirmed match: a person confirming,
  auto-match,
  and the actions that create the entry from the line. The database refuses a confirmed match with a
  different amount, side or account, and a line or entry confirmed twice.
- Auto-match confirms only when exactly one candidate fits completely (same side, amount, within
seven
  days, and the reference). Anything less is only a suggestion with a confidence, for a person to
  decide.
- Closing a month needs every line matched and the difference explained, and locks it in the
database.
"""

# ruff: noqa: S608, E501  (SQL text: fragments are fixed constants and every value is a bound parameter)

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Row

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.finance.base import FinanceBase
from app.modules.finance.billing import BillingService
from app.modules.finance.common import money, month_start, need, next_month
from app.modules.finance.models import BankAdjustment, BankStatement
from app.modules.finance.schemas import (
    BankAccountOut,
    BookItemOut,
    PeriodAction,
    PeriodOut,
    ReconAction,
    ReconciliationOut,
    ReconciliationSummary,
    ReconResult,
    RowIssue,
    StatementLineOut,
    StatementReport,
    SuggestionOut,
)
from app.modules.finance.statements import parse_statement

BATCH = 500
AUTO_LINES = 2000
WINDOW_DAYS = 7
_COLUMN = {"payment": "payment_id", "expense": "expense_id", "adjustment": "adjustment_id"}


def _norm(value: str | None) -> str:
    return "".join((value or "").lower().split())


class ReconciliationService(FinanceBase):
    def __init__(
        self, session: Any, billing: BillingService, *, close_two_person: bool = True
    ) -> None:
        super().__init__(session)
        self.billing = billing
        self.close_two_person = close_two_person

    # --- lookups ----------------------------------------------------------------------------------

    async def _account(
        self, auth: AuthContext, project_id: uuid.UUID, account_id: uuid.UUID
    ) -> Any:
        account = await self.repo.bank_account(auth.organization.id, project_id, account_id)
        if account is None:
            raise NotFoundError("Bank account not found.")
        return account

    async def _line(self, auth: AuthContext, project_id: uuid.UUID, line_id: uuid.UUID) -> Row[Any]:
        row = (
            await self.session.execute(
                text(
                    "SELECT l.id, l.bank_account_id, l.txn_date, l.description, l.reference, "
                    "l.debit, l.credit FROM bank_statement_lines l "
                    "JOIN bank_accounts k ON k.id = l.bank_account_id AND k.organization_id = l.organization_id "
                    "WHERE l.id = :id AND l.organization_id = :o AND k.project_id = :p"
                ),
                {"id": line_id, "o": auth.organization.id, "p": project_id},
            )
        ).first()
        if row is None:
            raise NotFoundError("Bank line not found.")
        return row

    async def _is_confirmed(self, line_id: uuid.UUID) -> bool:
        return bool(
            await self.session.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM reconciliation_matches "
                    "WHERE bank_line_id = :l AND status = 'confirmed')"
                ),
                {"l": line_id},
            )
        )

    # --- uploading a statement --------------------------------------------------------------------

    async def upload_statement(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        account_id: uuid.UUID,
        *,
        file_name: str,
        raw: bytes,
        dry_run: bool,
        client: ClientInfo,
    ) -> StatementReport:
        """Parse a CSV statement. A dry run writes nothing and returns every error with its row. The
        real run is all or nothing, and adds only the lines the account does not have yet, so an
        overlapping statement does not duplicate anything. The same file cannot be uploaded twice.
        The
        file is parsed, never executed, and is not kept."""
        await self.project(auth, project_id)
        account = await self._account(auth, project_id, account_id)
        org = auth.organization.id
        parsed = parse_statement(raw)
        if not parsed.errors and not parsed.lines:
            parsed.errors.append(RowIssue(row=0, message="The file has no transactions."))
        if parsed.errors:
            return StatementReport(
                dry_run=dry_run,
                ok=False,
                total_rows=parsed.total_rows,
                new_lines=0,
                duplicate_lines=0,
                errors=parsed.errors,
            )
        hashes = [line.line_hash for line in parsed.lines]
        known: set[str] = set()
        for start in range(0, len(hashes), 2000):
            rows = await self.session.execute(
                text(
                    "SELECT line_hash FROM bank_statement_lines "
                    "WHERE bank_account_id = :a AND line_hash = ANY(CAST(:h AS varchar[]))"
                ),
                {"a": account.id, "h": hashes[start : start + 2000]},
            )
            known.update(r[0] for r in rows)
        fresh = [line for line in parsed.lines if line.line_hash not in known]
        report = StatementReport(
            dry_run=dry_run,
            ok=True,
            total_rows=parsed.total_rows,
            new_lines=len(fresh),
            duplicate_lines=len(parsed.lines) - len(fresh),
            errors=[],
        )
        if dry_run:
            return report
        if await self.session.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM bank_statements WHERE bank_account_id = :a AND sha256 = :h)"
            ),
            {"a": account.id, "h": parsed.file_hash},
        ):
            raise ConflictError("This statement was already uploaded for this account.")
        days = [line.txn_date for line in parsed.lines]
        statement = await self.guarded(
            lambda: self.repo.add(
                BankStatement(
                    organization_id=org,
                    bank_account_id=account.id,
                    period_start=min(days),
                    period_end=max(days),
                    file_name=file_name[:255],
                    sha256=parsed.file_hash,
                    line_count=len(parsed.lines),
                    uploaded_by=auth.user.id,
                )
            )
        )
        for start in range(0, len(fresh), BATCH):  # fixed-size batches, one transaction
            await self.session.execute(
                text(
                    "INSERT INTO bank_statement_lines (organization_id, bank_account_id, statement_id, "
                    "txn_date, description, reference, debit, credit, balance, line_hash) "
                    "VALUES (:o, :a, :s, :d, :t, :r, :db, :cr, :b, :h) "
                    "ON CONFLICT (bank_account_id, line_hash) DO NOTHING"
                ),
                [
                    {
                        "o": org,
                        "a": account.id,
                        "s": statement.id,
                        "d": line.txn_date,
                        "t": line.description,
                        "r": line.reference,
                        "db": line.debit,
                        "cr": line.credit,
                        "b": line.balance,
                        "h": line.line_hash,
                    }
                    for line in fresh[start : start + BATCH]
                ],
            )
        await self.audit(
            auth,
            client,
            "Uploaded bank statement",
            f"{account.name}: {len(fresh)} new lines, {report.duplicate_lines} already there",
            target_type="bank_statement",
            target_id=statement.id,
        )
        await self.commit()
        report.statement_id = statement.id
        return report

    # --- the review screen ------------------------------------------------------------------------

    async def reconciliation(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        account_id: uuid.UUID,
        month: date,
        tab: str,
    ) -> ReconciliationOut:
        await self.project(auth, project_id)
        account = await self._account(auth, project_id, account_id)
        org = auth.organization.id
        m, n = month_start(month), next_month(month_start(month))
        params = {"org": org, "a": account.id, "m": m, "n": n}

        having = {"to_review": "AND cm.id IS NULL", "matched": "AND cm.id IS NOT NULL"}.get(tab, "")
        lines = (
            await self.session.execute(
                text(
                    f"""
                    SELECT l.id, l.txn_date, l.description, l.reference, l.debit, l.credit, l.balance,
                           cm.id AS match_id, cm.payment_id AS c_payment, cm.expense_id AS c_expense,
                           cm.adjustment_id AS c_adjustment, cm.financing_id AS c_financing,
                           sg.id AS sug_id, sg.kind AS sug_kind, sg.payment_id AS s_payment,
                           sg.expense_id AS s_expense, sg.adjustment_id AS s_adjustment,
                           sg.confidence AS sug_confidence
                      FROM bank_statement_lines l
                      LEFT JOIN reconciliation_matches cm
                             ON cm.bank_line_id = l.id AND cm.status = 'confirmed'
                      LEFT JOIN LATERAL (
                            SELECT s.* FROM reconciliation_matches s
                             WHERE s.bank_line_id = l.id AND s.status = 'suggested'
                             ORDER BY s.confidence DESC NULLS LAST, s.id LIMIT 1) sg ON cm.id IS NULL
                     WHERE l.organization_id = :org AND l.bank_account_id = :a
                       AND l.txn_date >= :m AND l.txn_date < :n {having}
                     ORDER BY l.txn_date, l.id
                    """
                ),
                params,
            )
        ).all()
        labels = await self._labels(
            org,
            payments={x for r in lines for x in (r.c_payment, r.s_payment) if x},
            expenses={x for r in lines for x in (r.c_expense, r.s_expense) if x},
            adjustments={x for r in lines for x in (r.c_adjustment, r.s_adjustment) if x},
            financing={r.c_financing for r in lines if r.c_financing},
        )

        def entry(kind: str | None, payment: Any, expense: Any, adjustment: Any) -> tuple[Any, str]:
            ident = payment or expense or adjustment
            return ident, labels.get(ident, "")

        out_lines: list[StatementLineOut] = []
        for r in lines:
            suggestion = None
            if r.sug_id:
                ident, label = entry(r.sug_kind, r.s_payment, r.s_expense, r.s_adjustment)
                suggestion = SuggestionOut(
                    match_id=r.sug_id,
                    kind=r.sug_kind,
                    entry_id=ident,
                    label=label,
                    confidence=r.sug_confidence,
                )
            _, matched_label = entry(
                None, r.c_payment, r.c_expense, r.c_adjustment or r.c_financing
            )
            out_lines.append(
                StatementLineOut(
                    id=r.id,
                    txn_date=r.txn_date,
                    description=r.description,
                    reference=r.reference,
                    debit=r.debit,
                    credit=r.credit,
                    balance=r.balance,
                    state="matched" if r.match_id else "to_review",
                    match_id=r.match_id,
                    matched_label=matched_label or None,
                    suggestion=suggestion,
                )
            )

        summary = await self._summary(auth, account, m, n)
        deposits, unpresented = await self._uncleared(org, account.id, n)
        return ReconciliationOut(
            account=BankAccountOut.model_validate(account, from_attributes=True),
            summary=summary,
            lines=out_lines,
            uncleared_deposits=deposits,
            unpresented_payments=unpresented,
        )

    async def _labels(
        self,
        org: uuid.UUID,
        *,
        payments: set[Any],
        expenses: set[Any],
        adjustments: set[Any],
        financing: set[Any] | None = None,
    ) -> dict[Any, str]:
        labels: dict[Any, str] = {}
        if payments:
            for r in await self.session.execute(
                text(
                    "SELECT p.id, p.receipt_number || ' · ' || p.payer_name "
                    "|| coalesce(' · for ' || x.paid_for, '') AS label FROM payments p "
                    "LEFT JOIN LATERAL (SELECT string_agg(i.invoice_number "
                    "|| coalesce(' (' || i.milestone_name || ')', ''), ', ' "
                    "ORDER BY i.issued_on, i.invoice_number) AS paid_for "
                    "FROM payment_allocations a JOIN invoices i ON i.id = a.invoice_id "
                    "AND i.organization_id = a.organization_id "
                    "WHERE a.payment_id = p.id AND a.organization_id = p.organization_id "
                    "AND a.voided_at IS NULL) x ON true "
                    "WHERE p.organization_id = :o AND p.id = ANY(CAST(:ids AS uuid[]))"
                ),
                {"o": org, "ids": list(payments)},
            ):
                labels[r.id] = r.label
        if expenses:
            for r in await self.session.execute(
                text(
                    "SELECT e.id, h.name || ' · ' || e.payee AS label FROM expenses e "
                    "JOIN expense_heads h ON h.id = e.head_id AND h.organization_id = e.organization_id "
                    "WHERE e.organization_id = :o AND e.id = ANY(CAST(:ids AS uuid[]))"
                ),
                {"o": org, "ids": list(expenses)},
            ):
                labels[r.id] = r.label
        if adjustments:
            for r in await self.session.execute(
                text(
                    "SELECT id, CASE kind WHEN 'interest' THEN 'Bank interest' ELSE 'Bank charges' END "
                    "AS label FROM bank_adjustments WHERE organization_id = :o "
                    "AND id = ANY(CAST(:ids AS uuid[]))"
                ),
                {"o": org, "ids": list(adjustments)},
            ):
                labels[r.id] = r.label
        if financing:
            for r in await self.session.execute(
                text(
                    "SELECT id, CASE kind WHEN 'drawdown' THEN 'Loan drawdown' WHEN 'repayment' "
                    "THEN 'Loan repayment' WHEN 'prepayment' THEN 'Loan prepayment' ELSE 'Loan fee' END "
                    "|| coalesce(' · ' || reference, '') AS label FROM bank_financing_entries "
                    "WHERE organization_id = :o AND id = ANY(CAST(:ids AS uuid[]))"
                ),
                {"o": org, "ids": list(financing)},
            ):
                labels[r.id] = r.label
        return labels

    async def _uncleared(
        self, org: uuid.UUID, account_id: uuid.UUID, month_end: date
    ) -> tuple[list[BookItemOut], list[BookItemOut]]:
        """Recorded payments with no confirmed match (deposits not yet in the bank) and expenses
        with
        no confirmed match (payments not yet presented), as of the end of the month. Worked out when
        read, never stored."""
        params = {"o": org, "a": account_id, "n": month_end}
        deposits = (
            await self.session.execute(
                text(
                    "SELECT p.id, p.received_on AS d, p.receipt_number || ' · ' || p.payer_name AS title, "
                    "p.reference, p.amount FROM payments p "
                    "WHERE p.organization_id = :o AND p.bank_account_id = :a AND p.status = 'recorded' "
                    "AND p.received_on < :n AND NOT EXISTS (SELECT 1 FROM reconciliation_matches m "
                    "WHERE m.payment_id = p.id AND m.status = 'confirmed') ORDER BY p.received_on, p.id"
                ),
                params,
            )
        ).all()
        unpresented = (
            await self.session.execute(
                text(
                    "SELECT e.id, e.expense_date AS d, h.name || ' · ' || e.payee AS title, "
                    "e.reference, e.amount FROM expenses e "
                    "JOIN expense_heads h ON h.id = e.head_id AND h.organization_id = e.organization_id "
                    "WHERE e.organization_id = :o AND e.bank_account_id = :a AND e.voided_at IS NULL "
                    "AND e.expense_date < :n AND NOT EXISTS (SELECT 1 FROM reconciliation_matches m "
                    "WHERE m.expense_id = e.id AND m.status = 'confirmed') ORDER BY e.expense_date, e.id"
                ),
                params,
            )
        ).all()

        def item(kind: str, r: Row[Any]) -> BookItemOut:
            return BookItemOut(
                kind=kind,
                id=r.id,
                date=r.d,
                title=r.title,
                reference=r.reference,
                amount=r.amount,
            )

        return (
            [item("payment", r) for r in deposits],
            [item("expense", r) for r in unpresented],
        )

    async def _summary(
        self, auth: AuthContext, account: Any, m: date, n: date
    ) -> ReconciliationSummary:
        org = auth.organization.id
        params = {"o": org, "a": account.id, "m": m, "n": n, "open": account.opening_date}
        counts = (
            await self.session.execute(
                text(
                    "SELECT count(*) AS total, count(cm.id) AS matched FROM bank_statement_lines l "
                    "LEFT JOIN reconciliation_matches cm ON cm.bank_line_id = l.id AND cm.status = 'confirmed' "
                    "WHERE l.organization_id = :o AND l.bank_account_id = :a "
                    "AND l.txn_date >= :m AND l.txn_date < :n"
                ),
                params,
            )
        ).one()
        balances = (
            await self.session.execute(
                text(
                    """
                    SELECT
                      (SELECT coalesce(sum(amount), 0) FROM payments
                        WHERE organization_id = :o AND bank_account_id = :a AND status = 'recorded'
                          AND received_on >= :open AND received_on < :n) AS payments_in,
                      (SELECT coalesce(sum(amount), 0) FROM bank_adjustments
                        WHERE organization_id = :o AND bank_account_id = :a AND kind = 'interest'
                          AND voided_at IS NULL AND adj_date >= :open AND adj_date < :n) AS interest,
                      (SELECT coalesce(sum(amount), 0) FROM expenses
                        WHERE organization_id = :o AND bank_account_id = :a AND voided_at IS NULL
                          AND expense_date >= :open AND expense_date < :n) AS expenses_out,
                      (SELECT coalesce(sum(amount), 0) FROM bank_adjustments
                        WHERE organization_id = :o AND bank_account_id = :a AND kind = 'charges'
                          AND voided_at IS NULL AND adj_date >= :open AND adj_date < :n) AS charges,
                      (SELECT coalesce(sum(amount), 0) FROM bank_financing_entries
                        WHERE organization_id = :o AND bank_account_id = :a AND kind = 'drawdown'
                          AND voided_at IS NULL AND entry_date >= :open AND entry_date < :n) AS drawdowns,
                      (SELECT coalesce(sum(amount), 0) FROM bank_financing_entries
                        WHERE organization_id = :o AND bank_account_id = :a AND kind <> 'drawdown'
                          AND voided_at IS NULL AND entry_date >= :open AND entry_date < :n) AS debt_service,
                      (SELECT coalesce(sum(credit - debit), 0) FROM bank_statement_lines
                        WHERE organization_id = :o AND bank_account_id = :a
                          AND txn_date >= :open AND txn_date < :n) AS bank_net
                    """
                ),
                params,
            )
        ).one()
        book = (
            account.opening_balance
            + balances.payments_in
            + balances.interest
            + balances.drawdowns
            - balances.expenses_out
            - balances.charges
            - balances.debt_service
        )
        bank = account.opening_balance + balances.bank_net
        deposits, unpresented = await self._uncleared(org, account.id, n)
        in_transit = sum((d.amount for d in deposits), Decimal(0))
        outstanding = sum((u.amount for u in unpresented), Decimal(0))
        explained = bank + in_transit - outstanding == book
        status = (
            await self.session.scalar(
                text(
                    "SELECT status FROM reconciliation_periods WHERE bank_account_id = :a AND month = :m"
                ),
                params,
            )
            or "open"
        )
        to_review = counts.total - counts.matched
        return ReconciliationSummary(
            month=m,
            status=status,
            total_lines=counts.total,
            matched_lines=counts.matched,
            to_review_lines=to_review,
            book_balance=money(book),
            bank_balance=money(bank),
            uncleared_deposits=money(in_transit),
            unpresented_payments=money(outstanding),
            difference=money(bank - book),
            explained=explained,
            can_close=status == "open" and counts.total > 0 and to_review == 0 and explained,
        )

    # --- matching ---------------------------------------------------------------------------------

    async def _confirm(
        self,
        org: uuid.UUID,
        line_id: uuid.UUID,
        kind: str,
        entry_id: uuid.UUID,
        by: uuid.UUID,
    ) -> uuid.UUID:
        """The one function that makes a confirmed match. The database checks the same account, the
        same side and the same amount, and that neither the line nor the entry is already
        matched."""
        column = _COLUMN[kind]
        existing = (
            await self.session.execute(
                text(
                    f"SELECT id FROM reconciliation_matches WHERE bank_line_id = :l AND {column} = :e"
                ),
                {"l": line_id, "e": entry_id},
            )
        ).first()

        async def write() -> uuid.UUID:
            if existing:
                await self.session.execute(
                    text(
                        "UPDATE reconciliation_matches SET status = 'confirmed', confidence = NULL, "
                        "decided_by = :by, decided_at = now() WHERE id = :id"
                    ),
                    {"by": by, "id": existing.id},
                )
                match_id: uuid.UUID = existing.id
            else:
                match_id = (
                    await self.session.execute(
                        text(
                            f"INSERT INTO reconciliation_matches (organization_id, bank_line_id, kind, {column}, "
                            "status, decided_by, decided_at) VALUES (:o, :l, :k, :e, 'confirmed', :by, now()) "
                            "RETURNING id"
                        ),
                        {"o": org, "l": line_id, "k": kind, "e": entry_id, "by": by},
                    )
                ).scalar_one()
            # The system's other guesses for this line and this entry are now moot.
            await self.session.execute(
                text(
                    f"DELETE FROM reconciliation_matches WHERE status = 'suggested' AND id <> :id "
                    f"AND (bank_line_id = :l OR {column} = :e)"
                ),
                {"id": match_id, "l": line_id, "e": entry_id},
            )
            return match_id

        return await self.guarded(write)

    async def _match(self, auth: AuthContext, match_id: uuid.UUID) -> Row[Any]:
        row = (
            await self.session.execute(
                text(
                    "SELECT id, bank_line_id, kind, payment_id, expense_id, adjustment_id, financing_id, status "
                    "FROM reconciliation_matches WHERE id = :id AND organization_id = :o"
                ),
                {"id": match_id, "o": auth.organization.id},
            )
        ).first()
        if row is None:
            raise NotFoundError("Match not found.")
        return row

    async def action(
        self, auth: AuthContext, project_id: uuid.UUID, data: ReconAction, client: ClientInfo
    ) -> ReconResult:
        await self.project(auth, project_id)
        handler = {
            "auto_match": self._auto_match,
            "confirm": self._decide,
            "reject": self._decide,
            "unmatch": self._unmatch,
            "create_receipt": self._create_receipt,
            "apply_to_invoice": self._apply_to_invoice,
            "record_interest": self._adjustment,
            "record_charges": self._adjustment,
        }[data.action]
        result: ReconResult = await handler(auth, project_id, data)
        await self.audit(
            auth,
            client,
            f"Reconciliation: {data.action.replace('_', ' ')}",
            result.detail or "",
            target_type="reconciliation",
            target_id=data.line_id or data.match_id,
        )
        await self.commit()
        return result

    async def _decide(
        self, auth: AuthContext, project_id: uuid.UUID, data: ReconAction
    ) -> ReconResult:
        org = auth.organization.id
        if data.match_id is not None:
            m = await self._match(auth, data.match_id)
            if m.status == "confirmed":
                raise ConflictError("This match is already confirmed. Unmatch it first.")
            line_id, kind = m.bank_line_id, m.kind
            entry_id = m.payment_id or m.expense_id or m.adjustment_id
        else:
            line_id = need(data.line_id, "The bank line")
            await self._line(auth, project_id, line_id)
            kind = "payment" if data.payment_id else "expense"
            entry_id = data.payment_id or data.expense_id
        entry_id = need(entry_id, "The book entry")
        if data.action == "confirm":
            await self._confirm(org, line_id, kind, entry_id, auth.user.id)
            return ReconResult(action="confirm", confirmed=1, detail=f"{kind} matched")
        column = _COLUMN[kind]

        async def reject() -> None:
            await self.session.execute(
                text(
                    f"INSERT INTO reconciliation_matches (organization_id, bank_line_id, kind, {column}, "
                    "status, decided_by, decided_at) VALUES (:o, :l, :k, :e, 'rejected', :by, now()) "
                    "ON CONFLICT (bank_line_id, payment_id, expense_id, adjustment_id) "
                    "DO UPDATE SET status = 'rejected', confidence = NULL, decided_by = :by, decided_at = now()"
                ),
                {"o": org, "l": line_id, "k": kind, "e": entry_id, "by": auth.user.id},
            )

        await self.guarded(reject)
        return ReconResult(action="reject", rejected=1, detail=f"{kind} marked not a match")

    async def _unmatch(
        self, auth: AuthContext, project_id: uuid.UUID, data: ReconAction
    ) -> ReconResult:
        m = await self._match(auth, need(data.match_id, "The match"))
        if m.status != "confirmed":
            raise ConflictError("Only a confirmed match can be unmatched.")

        async def undo() -> None:
            await self.session.execute(
                text(
                    "UPDATE reconciliation_matches SET status = 'rejected', decided_by = :by, "
                    "decided_at = now() WHERE id = :id"
                ),
                {"by": auth.user.id, "id": m.id},
            )
            if m.financing_id:  # a borrowing entry booked from this line goes with the match
                await self.session.execute(
                    text(
                        "UPDATE bank_financing_entries SET voided_at = now(), voided_by = :by, "
                        "void_reason = 'Unmatched from the bank line' WHERE id = :f AND voided_at IS NULL"
                    ),
                    {"by": auth.user.id, "f": m.financing_id},
                )
            if m.adjustment_id:  # an adjustment made from this line goes with the match
                await self.session.execute(
                    text(
                        "UPDATE bank_adjustments SET voided_at = now(), voided_by = :by, "
                        "void_reason = 'Unmatched from the bank line' WHERE id = :a AND voided_at IS NULL"
                    ),
                    {"by": auth.user.id, "a": m.adjustment_id},
                )

        await self.guarded(undo)
        return ReconResult(action="unmatch", rejected=1, detail="unmatched")

    async def _auto_match(
        self, auth: AuthContext, project_id: uuid.UUID, data: ReconAction
    ) -> ReconResult:
        org = auth.organization.id
        account = await self._account(
            auth, project_id, need(data.bank_account_id, "The bank account")
        )
        first = month_start(need(data.month, "The month"))
        m, n = first, next_month(first)
        rows = (
            await self.session.execute(
                text(
                    f"""
                    SELECT 'payment' AS kind, l.id AS line_id, l.txn_date, l.reference AS line_ref,
                           l.description, p.id AS entry_id, p.reference AS entry_ref, p.received_on AS entry_date
                      FROM bank_statement_lines l
                      JOIN payments p ON p.organization_id = l.organization_id
                                     AND p.bank_account_id = l.bank_account_id AND p.status = 'recorded'
                                     AND p.amount = l.credit
                                     AND p.received_on BETWEEN l.txn_date - {WINDOW_DAYS} AND l.txn_date + {WINDOW_DAYS}
                     WHERE l.organization_id = :o AND l.bank_account_id = :a AND l.credit > 0
                       AND l.txn_date >= :m AND l.txn_date < :n
                       AND NOT EXISTS (SELECT 1 FROM reconciliation_matches c
                                        WHERE c.bank_line_id = l.id AND c.status = 'confirmed')
                       AND NOT EXISTS (SELECT 1 FROM payment_submissions u
                                        WHERE u.bank_transaction_id = l.id)
                       AND NOT EXISTS (SELECT 1 FROM refund_requests u
                                        WHERE u.bank_transaction_id = l.id)
                       AND NOT EXISTS (SELECT 1 FROM reconciliation_matches c
                                        WHERE c.payment_id = p.id AND c.status = 'confirmed')
                       AND NOT EXISTS (SELECT 1 FROM reconciliation_matches r
                                        WHERE r.bank_line_id = l.id AND r.payment_id = p.id
                                          AND r.status = 'rejected')
                    UNION ALL
                    SELECT 'expense', l.id, l.txn_date, l.reference, l.description, e.id, e.reference,
                           e.expense_date
                      FROM bank_statement_lines l
                      JOIN expenses e ON e.organization_id = l.organization_id
                                     AND e.bank_account_id = l.bank_account_id AND e.voided_at IS NULL
                                     AND e.amount = l.debit
                                     AND e.expense_date BETWEEN l.txn_date - {WINDOW_DAYS} AND l.txn_date + {WINDOW_DAYS}
                     WHERE l.organization_id = :o AND l.bank_account_id = :a AND l.debit > 0
                       AND l.txn_date >= :m AND l.txn_date < :n
                       AND NOT EXISTS (SELECT 1 FROM reconciliation_matches c
                                        WHERE c.bank_line_id = l.id AND c.status = 'confirmed')
                       AND NOT EXISTS (SELECT 1 FROM payment_submissions u
                                        WHERE u.bank_transaction_id = l.id)
                       AND NOT EXISTS (SELECT 1 FROM refund_requests u
                                        WHERE u.bank_transaction_id = l.id)
                       AND NOT EXISTS (SELECT 1 FROM reconciliation_matches c
                                        WHERE c.expense_id = e.id AND c.status = 'confirmed')
                       AND NOT EXISTS (SELECT 1 FROM reconciliation_matches r
                                        WHERE r.bank_line_id = l.id AND r.expense_id = e.id
                                          AND r.status = 'rejected')
                    LIMIT {AUTO_LINES}
                    """
                ),
                {"o": org, "a": account.id, "m": m, "n": n},
            )
        ).all()

        by_line: dict[uuid.UUID, list[Row[Any]]] = {}
        for r in rows:
            by_line.setdefault(r.line_id, []).append(r)

        def full(r: Row[Any]) -> bool:
            ref = _norm(r.entry_ref)
            return bool(ref) and (ref == _norm(r.line_ref) or ref in _norm(r.description))

        # An entry that fully fits two lines is ambiguous: it is suggested, never confirmed.
        claims: dict[uuid.UUID, int] = {}
        for candidates in by_line.values():
            for c in candidates:
                if full(c):
                    claims[c.entry_id] = claims.get(c.entry_id, 0) + 1
        confirmed = suggested = 0
        for line_id, candidates in by_line.items():
            fits = [c for c in candidates if full(c) and claims[c.entry_id] == 1]
            if len(fits) == 1:
                await self._confirm(org, line_id, fits[0].kind, fits[0].entry_id, auth.user.id)
                confirmed += 1
                continue
            for c in candidates:
                days = abs((c.entry_date - c.txn_date).days)
                confidence = 90 if full(c) else 60 if days <= 2 else 40
                column = _COLUMN[c.kind]
                inserted = await self.guarded(
                    lambda c=c, column=column, confidence=confidence, line_id=line_id: (
                        self.session.execute(
                            text(
                                f"INSERT INTO reconciliation_matches (organization_id, bank_line_id, kind, "
                                f"{column}, status, confidence) VALUES (:o, :l, :k, :e, 'suggested', :c) "
                                "ON CONFLICT DO NOTHING RETURNING id"
                            ),
                            {"o": org, "l": line_id, "k": c.kind, "e": c.entry_id, "c": confidence},
                        )
                    )
                )
                suggested += 1 if inserted.first() else 0
        return ReconResult(
            action="auto_match",
            confirmed=confirmed,
            suggested=suggested,
            detail=f"{confirmed} confirmed, {suggested} suggested",
        )

    async def _unmatched_line(
        self, auth: AuthContext, project_id: uuid.UUID, line_id: uuid.UUID, side: str
    ) -> Row[Any]:
        line = await self._line(auth, project_id, line_id)
        if await self._is_confirmed(line.id):
            raise ConflictError("This bank line is already matched.")
        if (side == "credit" and line.credit <= 0) or (side == "debit" and line.debit <= 0):
            raise UnprocessableError(f"This action needs a {side} line.")
        return line

    async def _receipt_for(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        line: Row[Any],
        booking: Any,
        data: ReconAction,
    ) -> Any:
        reference = line.reference or f"STMT-{line.id.hex[:12]}"
        return await self.billing.new_receipt(
            auth,
            project_id,
            booking,
            amount=line.credit,
            reference=reference,
            received_on=line.txn_date,
            bank_account_id=line.bank_account_id,
            payer_name=data.payer_name,
            note=data.note,
        )

    async def _create_receipt(
        self, auth: AuthContext, project_id: uuid.UUID, data: ReconAction
    ) -> ReconResult:
        """An unmatched credit becomes a payment against a chosen booking, in the line's account,
        on the
        line's date and for its amount, and is confirmed in the same transaction."""
        line = await self._unmatched_line(
            auth, project_id, need(data.line_id, "The bank line"), "credit"
        )
        booking = await self.repo.booking(
            auth.organization.id, project_id, need(data.booking_id, "The booking")
        )
        if booking is None:
            raise NotFoundError("Booking not found.")
        if booking.status == "cancelled":
            raise ConflictError("A cancelled booking cannot receive payments.")
        payment = await self._receipt_for(auth, project_id, line, booking, data)
        await self._confirm(auth.organization.id, line.id, "payment", payment.id, auth.user.id)
        return ReconResult(
            action="create_receipt",
            confirmed=1,
            detail=f"{payment.receipt_number} created and matched",
        )

    async def _apply_to_invoice(
        self, auth: AuthContext, project_id: uuid.UUID, data: ReconAction
    ) -> ReconResult:
        line = await self._unmatched_line(
            auth, project_id, need(data.line_id, "The bank line"), "credit"
        )
        invoice = await self.repo.invoice(
            auth.organization.id, project_id, need(data.invoice_id, "The invoice")
        )
        if invoice is None:
            raise NotFoundError("Invoice not found.")
        if invoice.voided_at is not None:
            raise ConflictError("That invoice is void.")
        if line.credit > invoice.total_amount - invoice.received_amount:
            raise UnprocessableError("The line is more than what is left to pay on that invoice.")
        booking = await self.repo.booking(auth.organization.id, project_id, invoice.booking_id)
        payment = await self._receipt_for(auth, project_id, line, booking, data)
        await self.billing._allocate(
            auth.organization.id,
            payment,
            [type("Item", (), {"invoice_id": invoice.id, "amount": line.credit})()],
            auto=False,
            by=auth.user.id,
        )
        await self._confirm(auth.organization.id, line.id, "payment", payment.id, auth.user.id)
        return ReconResult(
            action="apply_to_invoice",
            confirmed=1,
            detail=f"{payment.receipt_number} applied to {invoice.invoice_number}",
        )

    async def _adjustment(
        self, auth: AuthContext, project_id: uuid.UUID, data: ReconAction
    ) -> ReconResult:
        """Interest credited or charges debited by the bank: create the adjustment from the line and
        confirm it, so it feeds cash flow and profit and loss."""
        interest = data.action == "record_interest"
        line = await self._unmatched_line(
            auth, project_id, need(data.line_id, "The bank line"), "credit" if interest else "debit"
        )
        adjustment = await self.guarded(
            lambda: self.repo.add(
                BankAdjustment(
                    organization_id=auth.organization.id,
                    bank_account_id=line.bank_account_id,
                    kind="interest" if interest else "charges",
                    amount=line.credit if interest else line.debit,
                    adj_date=line.txn_date,
                    note=data.note,
                    created_by=auth.user.id,
                )
            )
        )
        await self._confirm(
            auth.organization.id, line.id, "adjustment", adjustment.id, auth.user.id
        )
        return ReconResult(
            action=data.action,
            confirmed=1,
            detail=f"{'interest' if interest else 'charges'} {adjustment.amount} recorded and matched",
        )

    # --- closing a month --------------------------------------------------------------------------

    async def period_action(
        self, auth: AuthContext, project_id: uuid.UUID, data: PeriodAction, client: ClientInfo
    ) -> PeriodOut:
        project = await self.project(auth, project_id)
        account = await self._account(auth, project_id, data.bank_account_id)
        org = auth.organization.id
        m, n = month_start(data.month), next_month(month_start(data.month))
        row = (
            await self.session.execute(
                text(
                    "SELECT id, status FROM reconciliation_periods WHERE bank_account_id = :a AND month = :m"
                ),
                {"a": account.id, "m": m},
            )
        ).first()
        if data.action == "close":
            if row is not None and row.status == "closed":
                raise ConflictError("This month is already closed.")
            if n > project.today:
                raise ConflictError("A month can only be closed after it has ended.")
            summary = await self._summary(auth, account, m, n)
            if summary.total_lines == 0:
                raise ConflictError("There is no statement for this month.")
            if summary.to_review_lines:
                raise ConflictError(f"{summary.to_review_lines} bank lines are not matched yet.")
            if not summary.explained:
                raise ConflictError(
                    "The difference between the books and the bank is not explained."
                )
            if self.close_two_person and await self.session.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM payments WHERE organization_id = :o AND bank_account_id = :a "
                    "AND received_on >= :m AND received_on < :n AND created_by = :u)"
                ),
                {"o": org, "a": account.id, "m": m, "n": n, "u": auth.user.id},
            ):
                raise ConflictError(
                    "Someone else has to close this month: you recorded payments in it."
                )

            async def close() -> None:
                await self.session.execute(
                    text(
                        "INSERT INTO reconciliation_periods (organization_id, bank_account_id, month, status, "
                        "closing_book_balance, closing_bank_balance, closed_by, closed_at) "
                        "VALUES (:o, :a, :m, 'closed', :bk, :bn, :u, now()) "
                        "ON CONFLICT (bank_account_id, month) DO UPDATE SET status = 'closed', "
                        "closing_book_balance = :bk, closing_bank_balance = :bn, closed_by = :u, closed_at = now()"
                    ),
                    {
                        "o": org,
                        "a": account.id,
                        "m": m,
                        "bk": summary.book_balance,
                        "bn": summary.bank_balance,
                        "u": auth.user.id,
                    },
                )

            await self.guarded(close)
            await self.audit(
                auth, client, "Closed month", f"{account.name} {m:%B %Y}",
                target_type="reconciliation_period",
            )  # fmt: skip
        else:
            if row is None or row.status != "closed":
                raise ConflictError("This month is not closed.")
            reason = need(data.reason, "The reason")
            await self.session.execute(
                text(
                    "UPDATE reconciliation_periods SET status = 'open', closing_book_balance = NULL, "
                    "closing_bank_balance = NULL, closed_by = NULL, closed_at = NULL, "
                    "reopened_by = :u, reopened_at = now(), reopen_reason = :r WHERE id = :id"
                ),
                {"u": auth.user.id, "r": reason, "id": row.id},
            )
            await self.audit(
                auth, client, "Reopened month", f"{account.name} {m:%B %Y}: {reason}",
                target_type="reconciliation_period",
            )  # fmt: skip
        await self.commit()
        return await self._period(account.id, m)

    async def _period(self, account_id: uuid.UUID, m: date) -> PeriodOut:
        row = (
            await self.session.execute(
                text(
                    "SELECT status, closing_book_balance, closing_bank_balance, closed_at, reopen_reason "
                    "FROM reconciliation_periods WHERE bank_account_id = :a AND month = :m"
                ),
                {"a": account_id, "m": m},
            )
        ).one()
        return PeriodOut(
            bank_account_id=account_id,
            month=m,
            status=row.status,
            closing_book_balance=row.closing_book_balance,
            closing_bank_balance=row.closing_bank_balance,
            closed_at=row.closed_at,
            reopen_reason=row.reopen_reason,
        )
