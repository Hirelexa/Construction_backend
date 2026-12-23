"""The project's own books: expenses, investments, expense heads, bank accounts and the recorded
construction completion that revenue is worked out from.

Expenses and investments are records: amount and date are never edited, a wrong one is voided with a
reason and entered again. Marketing is not a head (its cost is read from the spend log, so a head
would
count it twice). A refund is an expense linked to a cancellation settlement, with the system head
"Customer refunds".
"""

import uuid
from datetime import date

from sqlalchemy import text

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.finance.base import FinanceBase, request_hash
from app.modules.finance.common import decode_cursor, encode_cursor, money, need
from app.modules.finance.models import (
    BankAccount,
    CompletionSnapshot,
    Expense,
    ExpenseHead,
    Investment,
)
from app.modules.finance.repository import ExpenseFilters
from app.modules.finance.schemas import (
    ActionResult,
    BankAccountCreate,
    BankAccountOut,
    CompletionCreate,
    CompletionOut,
    ExpenseCreate,
    ExpensePage,
    ExpenseRow,
    HeadCreate,
    HeadOut,
    InvestmentCreate,
    InvestmentPage,
    InvestmentRow,
    Skipped,
    VoidAction,
)

SYSTEM_HEADS = (
    ("Partner commission", "commission", 1),
    ("Customer refunds", "refund", 2),
)


class LedgerService(FinanceBase):
    # --- expense heads ----------------------------------------------------------------------------

    async def ensure_system_heads(self, org: uuid.UUID) -> None:
        """The two heads the system keeps. Safe to call any time: it only adds what is missing."""
        for name, kind, order in SYSTEM_HEADS:
            await self.session.execute(
                text(
                    "INSERT INTO expense_heads "
                    "(organization_id, name, kind, is_system, sort_order) "
                    "VALUES (:o, :n, :k, true, :s) ON CONFLICT (organization_id, name) DO NOTHING"
                ),
                {"o": org, "n": name, "k": kind, "s": order},
            )

    async def list_heads(self, auth: AuthContext) -> list[HeadOut]:
        await self.ensure_system_heads(auth.organization.id)
        await self.session.commit()
        return [
            HeadOut.model_validate(h, from_attributes=True)
            for h in await self.repo.heads(auth.organization.id)
        ]

    async def create_head(self, auth: AuthContext, data: HeadCreate, client: ClientInfo) -> HeadOut:
        head = await self.guarded(
            lambda: self.repo.add(
                ExpenseHead(organization_id=auth.organization.id, name=data.name, kind=data.kind)
            )
        )
        await self.audit(
            auth,
            client,
            "Added expense head",
            head.name,
            target_type="expense_head",
            target_id=head.id,
        )
        await self.commit()
        return HeadOut.model_validate(head, from_attributes=True)

    # --- expenses ---------------------------------------------------------------------------------

    async def create_expense(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        data: ExpenseCreate,
        key: str,
        client: ClientInfo,
    ) -> tuple[ExpenseRow, bool]:
        project = await self.project(auth, project_id)
        org = auth.organization.id
        fingerprint = request_hash(str(project_id), data.model_dump(mode="json"))
        earlier = await self.replay(self.repo.expense_by_key, auth, key, fingerprint)
        if earlier is not None:
            return await self._expense_row(auth, project_id, earlier.id), False
        if data.expense_date > project.today:
            raise UnprocessableError("The date cannot be in the future.")
        if data.bank_account_id is not None and (
            await self.repo.bank_account(org, project_id, data.bank_account_id) is None
        ):
            raise NotFoundError("Bank account not found.")
        if data.reference and data.reference.strip() and data.payee and data.payee.strip():
            twin = await self.repo.same_expense(
                org,
                project_id,
                payee=data.payee,
                reference=data.reference,
                amount=data.amount,
            )
            if twin is not None:
                raise ConflictError(
                    f"This expense is already recorded: {data.payee.strip()}, reference "
                    f"{data.reference.strip()}, {data.amount}. If it is a different payment, "
                    "use a different reference."
                )

        settlement_id: uuid.UUID | None = None
        if data.settlement_id is not None:
            settlement = await self.repo.settlement_by_id(org, project_id, data.settlement_id)
            if settlement is None:
                raise NotFoundError("Settlement not found.")
            await self.ensure_system_heads(org)
            head = need(await self.repo.system_head(org, "refund"), "The refund head")
            settlement_id = settlement.id
            refunded = await self.repo.refunded_total(org, settlement.id)
            if refunded + data.amount > settlement.refund_amount:
                raise UnprocessableError(
                    f"Only {settlement.refund_amount - refunded} is left to refund "
                    "on this settlement."
                )
        else:
            chosen = await self.repo.head(org, need(data.head_id, "The head"))
            if chosen is None:
                raise NotFoundError("Expense head not found.")
            head = chosen
            if not head.is_active:
                raise UnprocessableError("This expense head is turned off.")
            if head.kind in ("commission", "refund"):
                raise UnprocessableError(
                    "This head is kept by the system: commission is paid from a commission "
                    "installment and a refund from a settlement."
                )
        expense = Expense(
            organization_id=org,
            project_id=project_id,
            head_id=head.id,
            amount=data.amount,
            expense_date=data.expense_date,
            payee=data.payee,
            origin="refund" if settlement_id else "manual",
            settlement_id=settlement_id,
            bank_account_id=data.bank_account_id,
            reference=data.reference,
            note=data.note,
            idempotency_key=key,
            request_hash=fingerprint,
            created_by=auth.user.id,
        )
        expense, created = await self.insert_idempotent(
            expense, self.repo.expense_by_key, auth, key, fingerprint
        )
        if created:
            await self.audit(
                auth,
                client,
                "Recorded expense",
                f"{head.name}: {expense.amount} on {expense.expense_date}",
                target_type="expense",
                target_id=expense.id,
            )
        await self.commit()
        return await self._expense_row(auth, project_id, expense.id), created

    async def _expense_row(
        self, auth: AuthContext, project_id: uuid.UUID, expense_id: uuid.UUID
    ) -> ExpenseRow:
        row = (
            await self.session.execute(
                text(
                    "SELECT e.id, e.head_id, h.name AS head_name, e.amount, e.expense_date, "
                    "e.payee, "
                    "e.origin, e.reference, e.note, e.bank_account_id, e.voided_at, e.void_reason, "
                    "u.name AS created_by_name FROM expenses e "
                    "JOIN expense_heads h ON h.id = e.head_id "
                    "AND h.organization_id = e.organization_id "
                    "LEFT JOIN users u ON u.id = e.created_by "
                    "WHERE e.id = :id AND e.organization_id = :o AND e.project_id = :p"
                ),
                {"id": expense_id, "o": auth.organization.id, "p": project_id},
            )
        ).first()
        if row is None:
            raise NotFoundError("Expense not found.")
        return ExpenseRow.model_validate(dict(row._mapping))

    async def list_expenses(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        f: ExpenseFilters,
        *,
        cursor: str | None,
        limit: int,
    ) -> ExpensePage:
        await self.project(auth, project_id)
        org = auth.organization.id
        after = decode_cursor(cursor) if cursor else None
        rows = await self.repo.list_expenses(org, project_id, f, after=after, limit=limit + 1)
        page = rows[:limit]
        return ExpensePage(
            items=[ExpenseRow.model_validate(dict(r._mapping)) for r in page],
            next_cursor=encode_cursor(page[-1].expense_date, page[-1].id)
            if len(rows) > limit
            else None,
            total_amount=money(await self.repo.expense_total(org, project_id, f)),
        )

    async def void_expenses(
        self, auth: AuthContext, project_id: uuid.UUID, data: VoidAction, client: ClientInfo
    ) -> ActionResult:
        await self.project(auth, project_id)
        found = {
            e.id: e
            for e in await self.repo.expenses_by_ids(auth.organization.id, project_id, data.ids)
        }
        changed = 0
        skipped: list[Skipped] = []
        for eid in data.ids:
            if eid not in found:
                skipped.append(Skipped(id=eid, reason="Not found."))
            elif found[eid].voided_at is not None:
                skipped.append(Skipped(id=eid, reason="Already void."))
            elif await self.guarded(
                lambda eid=eid: self.repo.void_expense(eid, auth.user.id, data.reason)
            ):
                changed += 1
        if changed:
            await self.audit(
                auth, client, "Voided expenses", f"{changed} expense(s)", target_type="expense"
            )
        await self.commit()
        return ActionResult(
            action="void", changed=changed, skipped=len(skipped), skipped_items=skipped
        )

    # --- investments ------------------------------------------------------------------------------

    async def create_investment(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        data: InvestmentCreate,
        key: str,
        client: ClientInfo,
    ) -> tuple[InvestmentRow, bool]:
        project = await self.project(auth, project_id)
        fingerprint = request_hash(str(project_id), data.model_dump(mode="json"))
        earlier = await self.replay(self.repo.investment_by_key, auth, key, fingerprint)
        if earlier is not None:
            return InvestmentRow.model_validate(earlier, from_attributes=True), False
        if data.invested_on > project.today:
            raise UnprocessableError("The date cannot be in the future.")
        if data.bank_account_id is not None and (
            await self.repo.bank_account(auth.organization.id, project_id, data.bank_account_id)
            is None
        ):
            raise NotFoundError("Bank account not found.")
        investment = Investment(
            organization_id=auth.organization.id,
            project_id=project_id,
            kind=data.kind,
            source_name=data.source_name,
            amount=data.amount,
            invested_on=data.invested_on,
            interest_rate=data.interest_rate,
            note=data.note,
            bank_account_id=data.bank_account_id,
            idempotency_key=key,
            request_hash=fingerprint,
            created_by=auth.user.id,
        )
        investment, created = await self.insert_idempotent(
            investment, self.repo.investment_by_key, auth, key, fingerprint
        )
        if created:
            await self.audit(
                auth,
                client,
                "Recorded investment",
                f"{investment.kind}: {investment.amount} from {investment.source_name}",
                target_type="investment",
                target_id=investment.id,
            )
        await self.commit()
        await self.session.refresh(investment)  # the figures as the database stored them
        return InvestmentRow.model_validate(investment, from_attributes=True), created

    async def list_investments(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        *,
        kind: str | None,
        date_from: date | None,
        date_to: date | None,
        voided: bool | None,
        cursor: str | None,
        limit: int,
    ) -> InvestmentPage:
        await self.project(auth, project_id)
        after = decode_cursor(cursor) if cursor else None
        rows, total = await self.repo.list_investments(
            auth.organization.id,
            project_id,
            kind=kind,
            date_from=date_from,
            date_to=date_to,
            voided=voided,
            after=after,
            limit=limit + 1,
        )
        page = rows[:limit]
        return InvestmentPage(
            items=[InvestmentRow.model_validate(dict(r._mapping)) for r in page],
            next_cursor=encode_cursor(page[-1].invested_on, page[-1].id)
            if len(rows) > limit
            else None,
            total_amount=money(total),
        )

    async def void_investments(
        self, auth: AuthContext, project_id: uuid.UUID, data: VoidAction, client: ClientInfo
    ) -> ActionResult:
        await self.project(auth, project_id)
        found = {
            i.id: i
            for i in await self.repo.investments_by_ids(auth.organization.id, project_id, data.ids)
        }
        changed = 0
        skipped: list[Skipped] = []
        for iid in data.ids:
            if iid not in found:
                skipped.append(Skipped(id=iid, reason="Not found."))
            elif found[iid].voided_at is not None:
                skipped.append(Skipped(id=iid, reason="Already void."))
            elif await self.guarded(
                lambda iid=iid: self.repo.void_investment(iid, auth.user.id, data.reason)
            ):
                changed += 1
        if changed:
            await self.audit(
                auth,
                client,
                "Voided investments",
                f"{changed} investment(s)",
                target_type="investment",
            )
        await self.commit()
        return ActionResult(
            action="void", changed=changed, skipped=len(skipped), skipped_items=skipped
        )

    # --- bank accounts and completion -------------------------------------------------------------

    async def list_bank_accounts(
        self, auth: AuthContext, project_id: uuid.UUID
    ) -> list[BankAccountOut]:
        await self.project(auth, project_id)
        return [
            BankAccountOut.model_validate(a, from_attributes=True)
            for a in await self.repo.bank_accounts(auth.organization.id, project_id)
        ]

    async def create_bank_account(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        data: BankAccountCreate,
        client: ClientInfo,
    ) -> BankAccountOut:
        await self.project(auth, project_id)
        account = await self.guarded(
            lambda: self.repo.add(
                BankAccount(
                    organization_id=auth.organization.id,
                    project_id=project_id,
                    name=data.name,
                    bank_name=data.bank_name,
                    account_last4=data.account_last4,
                    account_type=data.account_type,
                    opening_balance=data.opening_balance,
                    opening_date=data.opening_date,
                )
            )
        )
        await self.audit(
            auth,
            client,
            "Added bank account",
            f"{account.name} ending {account.account_last4}",
            target_type="bank_account",
            target_id=account.id,
        )
        await self.commit()
        await self.session.refresh(account)
        return BankAccountOut.model_validate(account, from_attributes=True)

    async def list_completions(
        self, auth: AuthContext, project_id: uuid.UUID
    ) -> list[CompletionOut]:
        await self.project(auth, project_id)
        return [
            CompletionOut.model_validate(c, from_attributes=True)
            for c in await self.repo.completions(auth.organization.id, project_id)
        ]

    async def create_completion(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        data: CompletionCreate,
        client: ClientInfo,
    ) -> CompletionOut:
        """How far construction has got as of a date: the recorded input to revenue recognition."""
        project = await self.project(auth, project_id)
        if data.as_of > project.today:
            raise UnprocessableError("The date cannot be in the future.")
        snapshot = await self.guarded(
            lambda: self.repo.add(
                CompletionSnapshot(
                    organization_id=auth.organization.id,
                    project_id=project_id,
                    as_of=data.as_of,
                    percent_complete=data.percent_complete,
                    note=data.note,
                    recorded_by=auth.user.id,
                )
            )
        )
        await self.audit(
            auth,
            client,
            "Recorded completion",
            f"{snapshot.percent_complete}% as of {snapshot.as_of}",
            target_type="completion",
            target_id=snapshot.id,
        )
        await self.commit()
        await self.session.refresh(snapshot)
        return CompletionOut.model_validate(snapshot, from_attributes=True)
