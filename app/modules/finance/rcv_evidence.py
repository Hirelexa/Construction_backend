# ruff: noqa: E501, S608 - long prose lines and fixed SQL fragments
"""Payment evidence: proof that money was paid, its verification and the bank's confirmation.

A submission is not a receipt and never makes one by itself. Verifying a proof records the receipt
once through the same service as ``POST /payments`` (the same limits, duplicate checks, receipt
numbers and allocations), with a key derived from the submission, so a retry finds the receipt it
already made. A submission may instead link a receipt that exists. The legacy payment statuses
(recorded, bounced, void) are mirrored, never remapped, and a legacy receipt is never assumed to be
cleared.
"""

import uuid
from decimal import Decimal
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import planning_contract as c
from app.core.config import Settings
from app.core.cursor import decode_cursor, encode_cursor
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.core.wording import past
from app.modules.auth.dependencies import ModuleCaller
from app.modules.finance.bank_lines import lock_free_line
from app.modules.finance.billing import BillingService
from app.modules.finance.interface import confirm_bank_match
from app.modules.finance.rcv_models import PaymentSubmission
from app.modules.finance.repository import RECON_STATE
from app.modules.finance.schemas import PaymentCreate
from app.modules.planhub.actions import close_action, open_action
from app.modules.planhub.files import claim_file
from app.modules.planhub.interface import (
    Idempotency,
    StaleVersionError,
    Stored,
    add_audit,
    require_project,
)
from app.modules.planhub.models import PlanningFile

SOURCE = "payment_submission"
_PAYMENT = text(
    "SELECT p.id, p.status, p.amount, p.allocated_amount, p.bank_account_id, "
    + RECON_STATE
    + " AS recon_state"
    " FROM payments p WHERE p.id = :i AND p.organization_id = :o"
)
STATE_ACTIONS = {
    "submitted": ("verify", "return", "reject"),
    "verified": ("confirm_clearance",),
}
ACTION_PERMISSION = {
    "verify": "payment_evidence:verify",
    "return": "payment_evidence:verify",
    "reject": "payment_evidence:verify",
    "confirm_clearance": "payment_evidence:confirm",
}


class EvidenceService:
    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self.idem = Idempotency(session)

    def _billing(self) -> BillingService:
        return BillingService(
            self.session,
            cash_limit=self.settings.finance_cash_receipt_limit,
            default_tax=self.settings.finance_default_tax_percent,
        )

    # --- reading -----------------------------------------------------------------------------

    async def _payment(self, org: uuid.UUID, payment_id: uuid.UUID | None) -> Any:
        if payment_id is None:
            return None
        return (
            await self.session.execute(
                _PAYMENT,
                {"i": payment_id, "o": org},
            )
        ).first()

    def allowed(self, row: PaymentSubmission, caller: ModuleCaller) -> list[str]:
        out = []
        for action in STATE_ACTIONS.get(row.verification, ()):
            if not caller.can(ACTION_PERMISSION[action]):
                continue
            if action == "confirm_clearance" and row.settlement not in ("pending", "failed"):
                continue
            if action == "verify" and row.payment_id is None and not caller.can("finance:payments"):
                continue
            out.append(action)
        return out

    async def dto(self, row: PaymentSubmission, caller: ModuleCaller) -> c.Submission:
        pay = await self._payment(row.organization_id, row.payment_id)
        settlement = row.settlement
        if pay is not None and pay.status == "bounced":
            settlement = "bounced"
        elif pay is not None and pay.status == "void":
            settlement = "reversed"
        allocated = Decimal(pay.allocated_amount) if pay is not None else Decimal(0)
        amount = Decimal(pay.amount) if pay is not None else row.amount
        return c.Submission(
            id=row.id,
            project_id=row.project_id,
            version=row.version,
            booking_id=row.booking_id,
            currency=row.currency,
            amount=amount,
            proof_id=row.proof_id,
            payment_id=row.payment_id,
            bank_evidence_id=row.bank_evidence_id,
            verification=row.verification,
            settlement=settlement,
            allocated=allocated,
            reconciliation=pay.recon_state if pay is not None else "unmatched",
            allowed_actions=self.allowed(row, caller),
            unallocated=amount - allocated,
            payment_status=pay.status if pay is not None else None,
        )

    async def _row(
        self, org: uuid.UUID, project_id: uuid.UUID, sid: uuid.UUID, *, lock: bool = False
    ) -> PaymentSubmission:
        stmt = select(PaymentSubmission).where(
            PaymentSubmission.id == sid,
            PaymentSubmission.organization_id == org,
            PaymentSubmission.project_id == project_id,
        )
        if lock:
            stmt = stmt.with_for_update()
        row = await self.session.scalar(stmt)
        if row is None:
            raise NotFoundError("Payment submission not found.")
        return row

    async def get(
        self, caller: ModuleCaller, project_id: uuid.UUID, sid: uuid.UUID
    ) -> c.Submission:
        await require_project(self.session, caller.organization_id, project_id)
        return await self.dto(await self._row(caller.organization_id, project_id, sid), caller)

    async def list_submissions(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        *,
        cursor: str | None,
        limit: int,
        booking_id: uuid.UUID | None,
        payment_id: uuid.UUID | None,
    ) -> c.SubmissionPage:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        stmt = select(PaymentSubmission).where(
            PaymentSubmission.organization_id == org, PaymentSubmission.project_id == project_id
        )
        if booking_id:
            stmt = stmt.where(PaymentSubmission.booking_id == booking_id)
        if payment_id:
            stmt = stmt.where(PaymentSubmission.payment_id == payment_id)
        after = decode_cursor(cursor, 2)
        if after:
            from datetime import datetime

            try:
                key = (datetime.fromisoformat(after[0]), uuid.UUID(after[1]))
            except ValueError as exc:
                raise UnprocessableError("The cursor is not valid.") from exc
            stmt = stmt.where(
                (PaymentSubmission.created_at < key[0])
                | ((PaymentSubmission.created_at == key[0]) & (PaymentSubmission.id < key[1]))
            )
        rows = list(
            await self.session.scalars(
                stmt.order_by(
                    PaymentSubmission.created_at.desc(), PaymentSubmission.id.desc()
                ).limit(limit + 1)
            )
        )
        page = rows[:limit]
        nxt = (
            encode_cursor(page[-1].created_at.isoformat(), page[-1].id)
            if len(rows) > limit
            else None
        )
        return c.SubmissionPage(items=[await self.dto(r, caller) for r in page], next_cursor=nxt)

    async def evidence(
        self, caller: ModuleCaller, project_id: uuid.UUID, sid: uuid.UUID
    ) -> c.Document:
        org = caller.organization_id
        await require_project(self.session, org, project_id)
        row = await self._row(org, project_id, sid)
        wanted = row.proof_id or row.bank_evidence_id
        if wanted is None:
            raise NotFoundError("No evidence was attached.")
        file = await self.session.scalar(
            select(PlanningFile).where(
                PlanningFile.id == wanted,
                PlanningFile.organization_id == org,
                PlanningFile.project_id == project_id,
            )
        )
        if file is None:
            raise NotFoundError("The file is not available.")
        return c.Document(document_id=file.id, file_name=file.file_name, media_type=file.media_type)

    # --- writing -----------------------------------------------------------------------------

    async def create(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        body: c.PaymentProof | c.LinkedPayment,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Submission]:
            if isinstance(body, c.LinkedPayment):
                row = await self._link(caller, project_id, body)
            else:
                row = await self._proof(caller, project_id, body)
            try:
                async with self.session.begin_nested():
                    self.session.add(row)
                    await self.session.flush()
            except IntegrityError as exc:
                # Two requests with the same proof, reference or payment: the database lets one in.
                raise ConflictError(
                    "This proof, reference or payment is already submitted."
                ) from exc
            await open_action(
                self.session,
                organization_id=org,
                project_id=project_id,
                kind="payment_verification",
                source_type=SOURCE,
                source_id=row.id,
                message=f"Verify the payment proof for {row.amount} on booking {row.booking_id}.",
                requested_by=caller.context.actor_id,
            )
            if row.proof_id is not None:
                await claim_file(
                    self.session,
                    org,
                    project_id,
                    row.proof_id,
                    ("payment_proof",),
                    resource_type=SOURCE,
                    resource_id=row.id,
                )
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type=SOURCE,
                source_id=row.id,
                source_version=row.version,
                action="submitted",
                detail={"amount": str(row.amount), "mode": row.mode or "linked"},
            )
            return 201, await self.dto(row, caller)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope="payment_submission.create",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def _currency(self, org: uuid.UUID, project_id: uuid.UUID) -> str:
        found = await self.session.scalar(
            text(
                "SELECT currency FROM planning_configurations WHERE project_id = :p"
                " AND organization_id = :o"
            ),
            {"p": project_id, "o": org},
        )
        return str(found or "INR")

    async def _link(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: c.LinkedPayment
    ) -> PaymentSubmission:
        org = caller.organization_id
        pay = (
            await self.session.execute(
                text(
                    "SELECT id, booking_id, amount, mode, reference, received_on, status, payer_name,"
                    " instrument_date, drawee_bank, bank_account_id FROM payments WHERE id = :i"
                    " AND project_id = :p AND organization_id = :o"
                ),
                {"i": body.payment_id, "p": project_id, "o": org},
            )
        ).first()
        if pay is None:
            raise NotFoundError("Payment not found.")
        taken = await self.session.scalar(
            select(PaymentSubmission.id).where(PaymentSubmission.payment_id == pay.id)
        )
        if taken is not None:
            raise ConflictError("A submission already covers this payment.")
        return PaymentSubmission(
            organization_id=org,
            project_id=project_id,
            booking_id=pay.booking_id,
            currency=await self._currency(org, project_id),
            amount=pay.amount,
            payer_name=pay.payer_name,
            mode=pay.mode,
            reference=pay.reference,
            instrument_date=pay.instrument_date,
            received_on=pay.received_on,
            drawee_bank=pay.drawee_bank,
            bank_account_id=pay.bank_account_id,
            proof_id=body.proof_id,
            payment_id=pay.id,
            created_by=caller.context.actor_id,
        )

    async def _proof(
        self, caller: ModuleCaller, project_id: uuid.UUID, body: c.PaymentProof
    ) -> PaymentSubmission:
        org = caller.organization_id
        # The same checks as a receipt: the reference rules, the instrument date, one way to allocate.
        try:
            PaymentCreate.model_validate(
                body.model_dump(mode="json", exclude={"proof_id"}, exclude_none=True)
            )
        except ValidationError as exc:
            raise UnprocessableError(
                "The payment details are not valid.",
                details=[
                    {"field": ".".join(map(str, e["loc"])), "message": e["msg"]}
                    for e in exc.errors()
                ],
            ) from exc
        booking = (
            await self.session.execute(
                text(
                    "SELECT id, status FROM bookings WHERE id = :b AND project_id = :p"
                    " AND organization_id = :o"
                ),
                {"b": body.booking_id, "p": project_id, "o": org},
            )
        ).first()
        if booking is None:
            raise NotFoundError("Booking not found.")
        if booking.status == "cancelled":
            raise ConflictError("A cancelled booking cannot receive payments.")
        taken = await self.session.scalar(
            select(PaymentSubmission.id).where(
                PaymentSubmission.proof_id == body.proof_id,
                PaymentSubmission.organization_id == org,
            )
        )
        if taken is not None:
            raise ConflictError("This proof was already submitted.")
        if body.reference:
            twin = await self.session.scalar(
                select(PaymentSubmission.id).where(
                    PaymentSubmission.project_id == project_id,
                    PaymentSubmission.reference == body.reference,
                    PaymentSubmission.mode == body.mode,
                    PaymentSubmission.amount == body.amount,
                    PaymentSubmission.verification.in_(("submitted", "verified")),
                )
            )
            if twin is not None:
                raise ConflictError("A submission with this reference and amount already exists.")
        return PaymentSubmission(
            organization_id=org,
            project_id=project_id,
            booking_id=body.booking_id,
            currency=await self._currency(org, project_id),
            amount=body.amount,
            payer_name=body.payer_name,
            mode=body.mode,
            reference=body.reference,
            instrument_date=body.instrument_date,
            received_on=body.received_on,
            drawee_bank=body.drawee_bank,
            bank_account_id=body.bank_account_id,
            note=body.note,
            allocations=[a.model_dump(mode="json") for a in body.allocations or []],
            auto_allocate=bool(body.auto_allocate),
            proof_id=body.proof_id,
            created_by=caller.context.actor_id,
        )

    async def act(
        self,
        caller: ModuleCaller,
        project_id: uuid.UUID,
        sid: uuid.UUID,
        body: c.SubmissionAction,
        key: str | None,
    ) -> Stored:
        org = caller.organization_id
        await require_project(self.session, org, project_id)

        async def work() -> tuple[int, c.Submission]:
            row = await self._row(org, project_id, sid, lock=True)
            if not caller.can(ACTION_PERMISSION[body.action]):
                raise ForbiddenError
            if row.version != body.expected_version:
                raise StaleVersionError
            if body.action not in STATE_ACTIONS.get(row.verification, ()):
                raise ConflictError(
                    f"A {row.verification} submission cannot be {past(body.action)}."
                )
            if body.action in ("return", "reject") and not body.reason:
                raise UnprocessableError("Give a reason for this decision.")
            await getattr(self, f"_do_{body.action}")(caller, row, body)
            row.version += 1
            if row.verification != "submitted":
                await close_action(
                    self.session,
                    organization_id=org,
                    project_id=project_id,
                    kind="payment_verification",
                    source_id=row.id,
                    actor_id=caller.context.actor_id,
                )
            await self.session.flush()
            add_audit(
                self.session,
                caller.context,
                caller.client,
                project_id=project_id,
                source_type=SOURCE,
                source_id=row.id,
                source_version=row.version,
                action=body.action,
                reason=body.reason,
                detail={"verification": row.verification, "settlement": row.settlement},
            )
            return 200, await self.dto(row, caller)

        return await self.idem.run(
            organization_id=org,
            project_id=project_id,
            actor_id=caller.context.actor_id,
            scope=f"payment_submission.act.{sid}",
            key=key,
            payload=body.model_dump(mode="json"),
            work=work,
        )

    async def _do_verify(
        self, caller: ModuleCaller, row: PaymentSubmission, body: c.SubmissionAction
    ) -> None:
        if row.created_by == caller.context.actor_id:
            raise ForbiddenError("Someone else verifies a proof you submitted.")
        if row.payment_id is None:
            if not caller.can("finance:payments"):
                raise ForbiddenError
            data = PaymentCreate.model_validate(
                {
                    "booking_id": str(row.booking_id),
                    "payer_name": row.payer_name,
                    "amount": str(row.amount),
                    "mode": row.mode,
                    "reference": row.reference,
                    "instrument_date": row.instrument_date.isoformat()
                    if row.instrument_date
                    else None,
                    "received_on": row.received_on.isoformat() if row.received_on else None,
                    "drawee_bank": row.drawee_bank,
                    "bank_account_id": str(row.bank_account_id) if row.bank_account_id else None,
                    "note": row.note,
                    "allocations": row.allocations,
                    "auto_allocate": row.auto_allocate,
                }
            )
            # A stable key: verifying twice (a retry, a lost answer) finds the receipt already made.
            payment, _ = await self._billing().record_payment(
                caller.context,
                row.project_id,
                data,
                f"sub-{row.id.hex}",
                caller.client,
                commit=False,
            )
            row.payment_id = payment.id
        row.verification = "verified"
        row.verified_by, row.verified_at = caller.context.actor_id, _now()

    async def _do_return(
        self, caller: ModuleCaller, row: PaymentSubmission, body: c.SubmissionAction
    ) -> None:
        row.verification = "returned"

    async def _do_reject(
        self, caller: ModuleCaller, row: PaymentSubmission, body: c.SubmissionAction
    ) -> None:
        row.verification = "rejected"

    async def _do_confirm_clearance(
        self, caller: ModuleCaller, row: PaymentSubmission, body: c.SubmissionAction
    ) -> None:
        """The bank's word that the money arrived: a scanned statement or a line of a bank statement
        already in the books. Without one, nothing is cleared."""
        org = row.organization_id
        if row.payment_id is None:
            raise ConflictError("There is no receipt to clear.")
        pay = await self._payment(org, row.payment_id)
        if pay is None or pay.status != "recorded":
            raise ConflictError("Only a recorded receipt can be cleared.")
        if body.evidence_id is None and body.bank_transaction_id is None:
            raise UnprocessableError("Give the bank evidence or the bank statement line.")
        if body.evidence_id is not None:
            await claim_file(
                self.session,
                org,
                row.project_id,
                body.evidence_id,
                ("settlement_evidence",),
                resource_type=SOURCE,
                resource_id=row.id,
            )
            row.bank_evidence_id = body.evidence_id
        if body.bank_transaction_id is not None:
            line = await lock_free_line(
                self.session,
                org,
                row.project_id,
                body.bank_transaction_id,
                side="credit",
                amount=Decimal(pay.amount),
                except_submission=row.id,
                except_payment=pay.id,
            )
            if pay.bank_account_id is not None:
                if pay.bank_account_id != line.bank_account_id:
                    raise UnprocessableError(
                        "That bank statement line is in a different account from this receipt."
                    )
                # The match on the reconciliation screen, so the line shows as taken there too.
                await confirm_bank_match(
                    self.session, org, line.id, "payment", pay.id, caller.context.actor_id
                )
            row.bank_transaction_id = body.bank_transaction_id
        row.settlement = "cleared"


def _now() -> Any:
    from datetime import UTC, datetime

    return datetime.now(UTC)
