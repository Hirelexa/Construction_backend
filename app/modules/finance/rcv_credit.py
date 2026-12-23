# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Customer loans, disbursement requests and refund requests.

A sanction is a promise and a disbursement request is a request: neither is a receipt. Money counts
as received only when a payment already recorded through the receipt service is linked to the
disbursement. A refund is a separate outflow with its own approval; it never edits the receipt it
repays, and without an approval workflow it cannot be approved at all.
"""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import planning_contract as c
from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.core.wording import past
from app.modules.auth.dependencies import AuthContext, ClientInfo, ModuleCaller
from app.modules.finance.rcv_models import CustomerLoan, LoanDisbursement, RefundRequest
from app.modules.planhub.actions import close_action, open_action
from app.modules.planhub.files import claim_file
from app.modules.planhub.interface import (
    ApprovalUnavailableError,
    Idempotency,
    StaleVersionError,
    Stored,
    add_audit,
    has_workflow,
    project_today,
    register_applier,
    request_approval,
    require_project,
    route_decision,
)
from app.modules.planhub.models import PlanningApprovalBinding
from app.modules.workflows.interface import SubjectType

CENT = Decimal("0.01")
LOAN = "customer_loan"
REFUND = "refund_request"
LOAN_ACTIONS = {
    "applied": ("review", "request_documents", "reject"),
    "review": ("sanction", "request_documents", "reject"),
    "documentation": ("review", "sanction", "reject"),
    "sanctioned": ("request_documents", "close"),
    "requested": ("close",),
    "partial": ("close",),
    "disbursed": ("close",),
}
OPEN_FOR_DISBURSEMENT = ("sanctioned", "requested", "processing", "partial")
REFUND_ACTIONS = {
    "requested": ("approve", "reject"),
    "approved": ("record_settlement",),
    "settled": ("reconcile",),
}
REFUND_PERMISSION = {
    "approve": "refunds:approve",
    "reject": "refunds:approve",
    "record_settlement": "refunds:action",
    "reconcile": "refunds:action",
}


def _uniq(items: list[Any]) -> bool:
    return len(set(items)) == len(items)


class LoanService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.idem = Idempotency(session)

    async def _disbursements(self, loan_id: uuid.UUID) -> list[LoanDisbursement]:
        rows = await self.session.scalars(
            select(LoanDisbursement)
            .where(LoanDisbursement.loan_id == loan_id)
            .order_by(LoanDisbursement.created_at, LoanDisbursement.id)
        )
        return list(rows)

    @staticmethod
    def _disbursement_dto(d: LoanDisbursement) -> c.Disbursement:
        return c.Disbursement(
            id=d.id,
            project_id=d.project_id,
            version=d.version,
            amount=d.amount,
            expected_on=d.expected_on,
            splits=[c.Allocation.model_validate(s) for s in d.splits],
            evidence_id=d.evidence_id,
            payment_id=d.payment_id,
            loan_id=d.loan_id,
            status=d.status,
        )

    async def dto(self, row: CustomerLoan) -> c.Loan:
        ds = await self._disbursements(row.id)
        received = sum((d.amount for d in ds if d.status == "received"), Decimal(0))
        return c.Loan(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            booking_id=row.booking_id,
            bank=row.bank,
            currency=row.currency,
            application_reference=row.application_reference,
            sanction_amount=row.sanction_amount,
            sanction_on=row.sanction_on,
            status=row.status,
            disbursed=received,
            remaining=(row.sanction_amount - received) if row.sanction_amount is not None else None,
            requests=[self._disbursement_dto(d) for d in ds],
        )

    async def _row(
        self, org: uuid.UUID, project_id: uuid.UUID, lid: uuid.UUID, *, lock: bool = False
    ) -> CustomerLoan:
        stmt = select(CustomerLoan).where(
            CustomerLoan.id == lid,
            CustomerLoan.organization_id == org,
            CustomerLoan.project_id == project_id,
        )
        if lock:
            stmt = stmt.with_for_update()
        row = await self.session.scalar(stmt)
        if row is None:
            raise NotFoundError("Loan not found.")
        return row

    async def list_loans(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        booking_id: uuid.UUID | None,
    ) -> c.LoanPage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        stmt = select(CustomerLoan).where(
            CustomerLoan.organization_id == org, CustomerLoan.project_id == project_id
        )
        if booking_id:
            stmt = stmt.where(CustomerLoan.booking_id == booking_id)
        after = decode_cursor(cursor, 1)
        if after:
            try:
                stmt = stmt.where(CustomerLoan.id > uuid.UUID(after[0]))
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
        rows = list(await self.session.scalars(stmt.order_by(CustomerLoan.id).limit(limit + 1)))
        page = rows[:limit]
        return c.LoanPage(
            items=[await self.dto(r) for r in page],
            next_cursor=encode_cursor(page[-1].id) if len(rows) > limit else None,
        )

    async def get(self, caller: ModuleCaller, project_id: uuid.UUID, lid: uuid.UUID) -> c.Loan:
        await require_project(self.session, caller.organization_id, project_id)
        return await self.dto(await self._row(caller.organization_id, project_id, lid))

    async def create(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: c.LoanCreate, key: str | None
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Loan]:
            booking = await self.session.scalar(
                text(
                    "SELECT status FROM bookings WHERE id = :b AND project_id = :p"
                    " AND organization_id = :o"
                ),
                {"b": body.booking_id, "p": project_id, "o": org},
            )
            if booking is None:
                raise NotFoundError("Booking not found.")
            if booking == "cancelled":
                raise ConflictError("A cancelled booking takes no loan.")
            if body.sanction_amount is not None or body.sanction_on is not None:
                raise UnprocessableError(
                    "A loan is opened as applied. Record the sanction afterwards, "
                    "with the bank's sanction letter."
                )
            row = CustomerLoan(
                organization_id=org,
                project_id=project_id,
                booking_id=body.booking_id,
                bank=body.bank,
                currency=body.currency,
                application_reference=body.application_reference,
                sanction_amount=body.sanction_amount,
                sanction_on=body.sanction_on,
                status="applied",
                created_by=caller.context.actor_id,
            )
            self.session.add(row)
            await self.session.flush()
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type=LOAN,
                source_id=row.id,
                source_version=row.version,
                action="opened",
                detail={"bank": body.bank},
            )
            return 201, await self.dto(row)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="customer_loan.create",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def act(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        lid: uuid.UUID,
        body: c.LoanAction,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Loan]:
            row = await self._row(org, project_id, lid, lock=True)
            if row.version != body.expected_version:
                raise StaleVersionError
            if body.action not in LOAN_ACTIONS.get(row.status, ()):
                raise ConflictError(f"A {row.status} loan cannot be {past(body.action)}.")
            if body.action in ("reject", "request_documents", "close") and not body.reason:
                raise UnprocessableError("Give a reason.")
            if body.action == "sanction":
                if body.sanction_amount is None or body.sanction_on is None:
                    raise UnprocessableError("Give the sanction amount and date.")
                if body.evidence_id is None:
                    raise UnprocessableError("Attach the bank's sanction letter.")
                if body.sanction_on > await project_today(self.session, org, project_id):
                    raise UnprocessableError("The sanction date cannot be in the future.")
                agreed = await self.session.scalar(
                    text(
                        "SELECT agreement_value FROM bookings WHERE id = :b AND project_id = :p"
                        " AND organization_id = :o"
                    ),
                    {"b": row.booking_id, "p": project_id, "o": org},
                )
                if agreed is not None and body.sanction_amount > agreed:
                    raise UnprocessableError(
                        "The sanctioned amount cannot be more than the agreement value "
                        f"({agreed:,.2f})."
                    )
                row.sanction_amount, row.sanction_on = body.sanction_amount, body.sanction_on
                row.status = "sanctioned"
            else:
                row.status = {
                    "review": "review",
                    "request_documents": "documentation",
                    "reject": "rejected",
                    "close": "closed",
                }[body.action]
            if body.evidence_id is not None:
                await claim_file(
                    self.session,
                    org,
                    project_id,
                    body.evidence_id,
                    ("settlement_evidence",),
                    resource_type=LOAN,
                    resource_id=row.id,
                )
            row.version += 1
            await self.session.flush()
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type=LOAN,
                source_id=row.id,
                source_version=row.version,
                action=body.action,
                reason=body.reason,
            )
            return 200, await self.dto(row)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"customer_loan.act.{lid}",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def disburse(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        lid: uuid.UUID,
        body: c.DisbursementCreate,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Disbursement]:
            row = await self._row(org, project_id, lid, lock=True)
            if row.version != body.expected_version:
                raise StaleVersionError
            if row.status not in OPEN_FOR_DISBURSEMENT or row.sanction_amount is None:
                raise ConflictError("Only a sanctioned loan can be asked to disburse.")
            existing = await self._disbursements(row.id)
            committed = sum((d.amount for d in existing if d.status != "rejected"), Decimal(0))
            if committed + body.amount > row.sanction_amount:
                raise UnprocessableError("The requests would exceed the sanctioned amount.")
            if sum((s.amount for s in body.splits), Decimal(0)) != body.amount:
                raise UnprocessableError("The splits must add up to the amount.")
            if not _uniq([s.invoice_id for s in body.splits]):
                raise UnprocessableError("An invoice appears twice in the splits.")
            for s in body.splits:
                inv = (
                    await self.session.execute(
                        text(
                            "SELECT total_amount - received_amount AS due FROM invoices WHERE id = :i"
                            " AND booking_id = :b AND organization_id = :o AND voided_at IS NULL"
                        ),
                        {"i": s.invoice_id, "b": row.booking_id, "o": org},
                    )
                ).first()
                if inv is None:
                    raise UnprocessableError("An invoice is not this booking's.")
                if s.amount > inv.due:
                    raise UnprocessableError("A split is more than the invoice still owes.")
            status = "requested"
            if body.payment_id is not None:
                pay = (
                    await self.session.execute(
                        text(
                            "SELECT booking_id, amount, status FROM payments WHERE id = :i"
                            " AND project_id = :p AND organization_id = :o"
                        ),
                        {"i": body.payment_id, "p": project_id, "o": org},
                    )
                ).first()
                if pay is None or pay.booking_id != row.booking_id:
                    raise UnprocessableError("The payment is not this booking's.")
                if pay.status != "recorded" or pay.amount != body.amount:
                    raise UnprocessableError(
                        "The payment must be a recorded receipt of this amount."
                    )
                taken = await self.session.scalar(
                    select(LoanDisbursement.id).where(
                        LoanDisbursement.payment_id == body.payment_id
                    )
                )
                if taken is not None:
                    raise ConflictError("That payment already settles a disbursement.")
                status = "received"
            d = LoanDisbursement(
                organization_id=org,
                project_id=project_id,
                loan_id=row.id,
                amount=body.amount,
                expected_on=body.expected_on,
                splits=[s.model_dump(mode="json") for s in body.splits],
                evidence_id=body.evidence_id,
                payment_id=body.payment_id,
                status=status,
                created_by=caller.context.actor_id,
            )
            self.session.add(d)
            await self.session.flush()
            if body.evidence_id is not None:
                await claim_file(
                    self.session,
                    org,
                    project_id,
                    body.evidence_id,
                    ("settlement_evidence",),
                    resource_type=LOAN,
                    resource_id=row.id,
                )
            received = sum((x.amount for x in [*existing, d] if x.status == "received"), Decimal(0))
            row.status = (
                "disbursed"
                if received >= row.sanction_amount
                else "partial"
                if received > 0
                else "requested"
            )
            row.version += 1
            await self.session.flush()
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type=LOAN,
                source_id=row.id,
                source_version=row.version,
                action="disbursement_requested"
                if status == "requested"
                else "disbursement_received",
                detail={"amount": str(body.amount)},
            )
            return 201, self._disbursement_dto(d)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"customer_loan.disburse.{lid}",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )


class RefundService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.idem = Idempotency(session)

    def allowed(self, row: RefundRequest, caller: ModuleCaller) -> list[str]:
        out = []
        for action in REFUND_ACTIONS.get(row.status, ()):
            if not caller.can(REFUND_PERMISSION[action]):
                continue
            if action in ("approve", "reject") and row.created_by == caller.context.actor_id:
                continue
            out.append(action)
        return out

    def dto(self, row: RefundRequest, caller: ModuleCaller) -> c.Refund:
        return c.Refund(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            settlement_id=row.settlement_id,
            payment_id=row.payment_id,
            currency=row.currency,
            amount=row.amount,
            reason=row.reason,
            status=row.status,
            evidence_id=row.evidence_id,
            approval_request_id=row.approval_request_id,
        )

    async def _row(
        self, org: uuid.UUID, project_id: uuid.UUID, rid: uuid.UUID, *, lock: bool = False
    ) -> RefundRequest:
        stmt = select(RefundRequest).where(
            RefundRequest.id == rid,
            RefundRequest.organization_id == org,
            RefundRequest.project_id == project_id,
        )
        if lock:
            stmt = stmt.with_for_update()
        row = await self.session.scalar(stmt)
        if row is None:
            raise NotFoundError("Refund request not found.")
        return row

    async def list_refunds(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        payment_id: uuid.UUID | None,
    ) -> c.RefundPage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        stmt = select(RefundRequest).where(
            RefundRequest.organization_id == org, RefundRequest.project_id == project_id
        )
        if payment_id:
            stmt = stmt.where(RefundRequest.payment_id == payment_id)
        after = decode_cursor(cursor, 1)
        if after:
            try:
                stmt = stmt.where(RefundRequest.id > uuid.UUID(after[0]))
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
        rows = list(await self.session.scalars(stmt.order_by(RefundRequest.id).limit(limit + 1)))
        page = rows[:limit]
        return c.RefundPage(
            items=[self.dto(r, caller) for r in page],
            next_cursor=encode_cursor(page[-1].id) if len(rows) > limit else None,
        )

    async def get(self, caller: ModuleCaller, project_id: uuid.UUID, rid: uuid.UUID) -> c.Refund:
        await require_project(self.session, caller.organization_id, project_id)
        return self.dto(await self._row(caller.organization_id, project_id, rid), caller)

    async def create(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: c.RefundCreate, key: str | None
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Refund]:
            settlement = (
                await self.session.execute(
                    text(
                        "SELECT id, booking_id, refund_amount FROM cancellation_settlements WHERE id = :i"
                        " AND project_id = :p AND organization_id = :o FOR UPDATE"
                    ),
                    {"i": body.settlement_id, "p": project_id, "o": org},
                )
            ).first()
            if settlement is None:
                raise NotFoundError("Cancellation settlement not found.")
            pay = (
                await self.session.execute(
                    text(
                        "SELECT booking_id, amount, status FROM payments WHERE id = :i"
                        " AND project_id = :p AND organization_id = :o"
                    ),
                    {"i": body.payment_id, "p": project_id, "o": org},
                )
            ).first()
            if pay is None or pay.booking_id != settlement.booking_id:
                raise UnprocessableError("The payment is not part of this cancellation.")
            if pay.status != "recorded":
                raise UnprocessableError("Only a recorded receipt can be refunded.")
            taken_settlement = await self.session.scalar(
                text(
                    "SELECT coalesce(sum(amount), 0) FROM refund_requests WHERE settlement_id = :s"
                    " AND status <> 'rejected'"
                ),
                {"s": body.settlement_id},
            )
            taken_payment = await self.session.scalar(
                text(
                    "SELECT coalesce(sum(amount), 0) FROM refund_requests WHERE payment_id = :s"
                    " AND status <> 'rejected'"
                ),
                {"s": body.payment_id},
            )
            if body.amount > Decimal(settlement.refund_amount) - Decimal(taken_settlement or 0):
                raise UnprocessableError("The refund is more than the settlement still owes.")
            if body.amount > Decimal(pay.amount) - Decimal(taken_payment or 0):
                raise UnprocessableError("The refund is more than this receipt still holds.")
            row = RefundRequest(
                organization_id=org,
                project_id=project_id,
                settlement_id=body.settlement_id,
                payment_id=body.payment_id,
                currency=body.currency,
                amount=body.amount,
                reason=body.reason,
                created_by=caller.context.actor_id,
            )
            self.session.add(row)
            await self.session.flush()
            if await has_workflow(self.session, org, project_id, SubjectType.REFUND_REQUEST):
                row.approval_request_id = await request_approval(
                    self.session,
                    caller.context,
                    caller.client,
                    project_id,
                    subject=SubjectType.REFUND_REQUEST,
                    source_type=REFUND,
                    source_id=row.id,
                    source_version=row.version,
                    reference=f"Refund {row.currency} {row.amount}",
                    note=body.reason[:300],
                )
            await open_action(
                self.session,
                organization_id=org,
                project_id=project_id,
                kind="refund_approval",
                source_type=REFUND,
                source_id=row.id,
                message=f"Decide the refund request of {row.currency} {row.amount}.",
                requested_by=caller.context.actor_id,
            )
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type=REFUND,
                source_id=row.id,
                source_version=row.version,
                action="requested",
                detail={"amount": str(row.amount)},
            )
            return 201, self.dto(row, caller)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="refund.create",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def act(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        rid: uuid.UUID,
        body: c.RefundAction,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Refund]:
            row = await self._row(org, project_id, rid, lock=True)
            if not caller.can(REFUND_PERMISSION[body.action]):
                raise ForbiddenError
            if row.version != body.expected_version:
                raise StaleVersionError
            if body.action not in REFUND_ACTIONS.get(row.status, ()):
                raise ConflictError(f"A {row.status} refund cannot be {past(body.action)}.")
            if body.action == "reject" and not body.reason:
                raise UnprocessableError("Give a reason for this decision.")
            if body.action in ("approve", "reject"):
                if row.approval_request_id is None:
                    raise ApprovalUnavailableError
                await route_decision(
                    self.session,
                    caller,
                    project_id=project_id,
                    source_type=REFUND,
                    source_id=row.id,
                    version=row.version,
                    approval_request_id=row.approval_request_id,
                    submitted_by=row.created_by,
                    kind=body.action,
                    body_request_id=body.approval_request_id,
                    reason=body.reason,
                )
                await self.session.refresh(row)
                return 200, self.dto(row, caller)
            if body.action == "record_settlement":
                if body.evidence_id is None:
                    raise UnprocessableError("Attach the evidence that the refund was paid.")
                await claim_file(
                    self.session,
                    org,
                    project_id,
                    body.evidence_id,
                    ("settlement_evidence",),
                    resource_type=REFUND,
                    resource_id=row.id,
                )
                row.evidence_id, row.status = body.evidence_id, "settled"
            else:  # reconcile
                if body.bank_transaction_id is None:
                    raise UnprocessableError("Name the bank statement line that shows the refund.")
                line = await self.session.scalar(
                    text(
                        "SELECT 1 FROM bank_statement_lines l JOIN bank_accounts a"
                        " ON a.id = l.bank_account_id AND a.organization_id = l.organization_id"
                        " WHERE l.id = :i AND l.organization_id = :o AND a.project_id = :p"
                        " AND l.debit > 0"
                    ),
                    {"i": body.bank_transaction_id, "o": org, "p": project_id},
                )
                if line is None:
                    raise UnprocessableError(
                        "That bank statement line is not a debit of this project."
                    )
                row.bank_transaction_id, row.status = body.bank_transaction_id, "reconciled"
            row.version += 1
            await self.session.flush()
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type=REFUND,
                source_id=row.id,
                source_version=row.version,
                action=body.action,
                reason=body.reason,
            )
            return 200, self.dto(row, caller)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"refund.act.{rid}",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )


async def _apply_refund_decision(
    session: AsyncSession,
    auth: AuthContext,
    client: ClientInfo,
    binding: PlanningApprovalBinding,
    outcome: str,
    comment: str | None,
) -> None:
    row = await session.scalar(
        select(RefundRequest)
        .where(
            RefundRequest.id == binding.source_id,
            RefundRequest.organization_id == binding.organization_id,
        )
        .with_for_update()
    )
    if row is None or row.status != "requested" or row.version != binding.source_version:
        raise ConflictError("The refund changed after it was submitted for approval.")
    # A refund has nothing to correct, so a return ends it like a rejection.
    row.status = "approved" if outcome == "approved" else "rejected"
    await close_action(
        session,
        organization_id=row.organization_id,
        project_id=row.project_id,
        kind="refund_approval",
        source_id=row.id,
        actor_id=auth.actor_id,
    )
    row.version += 1
    binding.applied_at = datetime.now(UTC)
    await session.flush()
    add_audit(
        session,
        auth,
        client,
        project_id=row.project_id,
        source_type=REFUND,
        source_id=row.id,
        source_version=row.version,
        action=f"approval_{outcome}",
        reason=comment,
    )


register_applier(REFUND, _apply_refund_decision)
_ = date
