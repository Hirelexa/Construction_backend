"""Payment plans, milestones, invoices, payments, allocation and cancellation settlements.

The rules that matter most:
- Totals that are shown are never stored. The only stored running figures are an invoice's
  ``received_amount`` and a payment's ``allocated_amount``, and the database keeps both exact.
- An invoice or a payment is a record. A wrong invoice is voided (only while nothing is received
  against it) and a payment is bounced or voided (after its allocations are). Only an Administrator
  may correct an invoice, or delete one that never had a payment; both are in the audit log.
- Completing a milestone raises its invoice in the same transaction, and a milestone has at most one
  live invoice, so completing twice returns the same one.
- One allocation function is used by recording, allocating, deallocating and bouncing.
- A new invoice starts unpaid. What the buyer has already paid and no invoice has used is applied to
  it by a person; only the booking milestone's invoice uses the booking amount by itself.
"""

import uuid
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import func, update

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.files import FileStorage
from app.core.mailer import Email, EmailSender
from app.core.pdf import picture
from app.core.textpdf import make_pdf
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_system_audit
from app.modules.auth.interface import (
    SignatureOut,
    organization_logo,
    organization_signature,
)
from app.modules.finance import demand
from app.modules.finance.base import FinanceBase, check_key, request_hash
from app.modules.finance.common import (
    decode_cursor,
    encode_cursor,
    financial_year,
    invoice_number,
    money,
    need,
    receipt_number,
)
from app.modules.finance.models import (
    BookingMilestone,
    CancellationSettlement,
    Invoice,
    InvoiceReminder,
    Payment,
    PaymentAllocation,
    PaymentPlan,
    PaymentPlanMilestone,
)
from app.modules.finance.receipt import Paid, Receipt, receipt_pdf
from app.modules.finance.repository import InvoiceFilters, PaymentFilters
from app.modules.finance.schemas import (
    ActionResult,
    AllocationIn,
    ApplyPlan,
    BookingFinance,
    BookingMilestoneOut,
    BookingPaymentRow,
    BookingPick,
    InvoiceAction,
    InvoiceCreate,
    InvoiceDetail,
    InvoicePage,
    InvoiceRow,
    InvoiceStats,
    InvoiceUpdate,
    MilestoneAction,
    MilestoneOut,
    PaidInvoice,
    PaymentAction,
    PaymentCreate,
    PaymentPage,
    PaymentRow,
    PlanCreate,
    PlanOut,
    PlanUpdate,
    ReminderOut,
    SettlementCreate,
    SettlementOut,
    Skipped,
    StageComplete,
    TimelineEntry,
)
from app.modules.notifications.interface import format_rupees, notify_users_with_permission

BATCH = 200
_FIELDS = {  # how the audit log names what an Administrator corrected on an invoice
    "billed_to_name": "buyer",
    "milestone_name": "description",
    "taxable_amount": "amount",
    "tax_percent": "tax %",
    "due_date": "due date",
}


async def _managed(session: Any, org: uuid.UUID, ids: list[uuid.UUID]) -> set[uuid.UUID]:
    from app.modules.finance.rcv_billing import managed_milestones

    return await managed_milestones(session, org, ids)


def _account_missing(row: Any) -> bool:
    """Whether the project's collection account, as a demand letter prints it, is incomplete."""
    return not all(
        (
            row.collection_account_name,
            row.collection_account_no,
            row.collection_ifsc,
            row.collection_bank,
            row.collection_branch,
        )
    )


def _require_account(row: Any) -> None:
    if _account_missing(row):
        raise UnprocessableError(
            "Set the project's collection account (name, number, IFSC, bank and branch) in "
            "the project settings first."
        )


BOUNCING_MODES = ("cheque", "demand_draft")


class BillingService(FinanceBase):
    def __init__(
        self,
        session: Any,
        *,
        cash_limit: Decimal = Decimal(200000),
        default_tax: Decimal = Decimal(0),
    ) -> None:
        super().__init__(session)
        self.cash_limit = cash_limit
        self.default_tax = default_tax

    # --- payment plans ----------------------------------------------------------------------------

    async def _plans_out(self, auth: AuthContext, plans: list[PaymentPlan]) -> list[PlanOut]:
        rows = await self.repo.plan_milestones(auth.organization.id, [p.id for p in plans])
        by_plan: dict[uuid.UUID, list[MilestoneOut]] = {p.id: [] for p in plans}
        for m in rows:
            by_plan[m.plan_id].append(MilestoneOut.model_validate(m, from_attributes=True))
        return [
            PlanOut(
                id=p.id,
                name=p.name,
                is_default=p.is_default,
                is_active=p.is_active,
                tower_id=p.tower_id,
                milestones=by_plan[p.id],
            )
            for p in plans
        ]

    async def list_plans(self, auth: AuthContext, project_id: uuid.UUID) -> list[PlanOut]:
        await self.project(auth, project_id)
        return await self._plans_out(auth, await self.repo.plans(auth.organization.id, project_id))

    async def create_plan(
        self, auth: AuthContext, project_id: uuid.UUID, data: PlanCreate, client: ClientInfo
    ) -> PlanOut:
        await self.project(auth, project_id)
        org = auth.organization.id
        await self._check_tower(org, project_id, data.tower_id)
        if data.is_default:
            await self.repo.clear_default(org, project_id)
        plan = await self.guarded(
            lambda: self.repo.add(
                PaymentPlan(
                    organization_id=org,
                    project_id=project_id,
                    name=data.name,
                    is_default=data.is_default,
                    tower_id=data.tower_id,
                )
            )
        )
        await self._write_milestones(org, plan.id, data)
        await self.audit(
            auth,
            client,
            "Created payment plan",
            plan.name,
            target_type="payment_plan",
            target_id=plan.id,
        )
        await self.commit()
        return (await self._plans_out(auth, [plan]))[0]

    async def _check_tower(
        self, org: uuid.UUID, project_id: uuid.UUID, tower_id: uuid.UUID | None
    ) -> None:
        if tower_id is not None and not await self.repo.tower_in_project(org, project_id, tower_id):
            raise UnprocessableError("The tower was not found in this project.")

    async def _write_milestones(
        self,
        org: uuid.UUID,
        plan_id: uuid.UUID,
        data: Any,
        completed: dict[str, date] | None = None,
    ) -> None:
        """Write the plan's milestones. A stage already completed (by name) stays completed."""
        done = completed or {}
        for seq, m in enumerate(data.milestones, start=1):
            await self.guarded(
                lambda m=m, seq=seq: self.repo.add(
                    PaymentPlanMilestone(
                        organization_id=org,
                        plan_id=plan_id,
                        seq=seq,
                        name=m.name,
                        percent=m.percent,
                        trigger=m.trigger,
                        due_in_days=m.due_in_days,
                        expected_on=m.expected_on,
                        completed_on=done.get(m.name.lower()) if m.trigger == "on_stage" else None,
                    )
                )
            )

    async def update_plan(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        plan_id: uuid.UUID,
        data: PlanUpdate,
        client: ClientInfo,
    ) -> PlanOut:
        await self.project(auth, project_id)
        org = auth.organization.id
        plan = await self.repo.plan(org, project_id, plan_id)
        if plan is None:
            raise NotFoundError("Payment plan not found.")
        if "tower_id" in data.model_fields_set:
            await self._check_tower(org, project_id, data.tower_id)
        if data.is_default:
            await self.repo.clear_default(org, project_id)
        # A later change to the plan never changes a booking's own schedule.
        for field in ("name", "is_default", "is_active", "tower_id"):
            if field in data.model_fields_set:
                setattr(plan, field, getattr(data, field))
        await self.guarded(self.session.flush)
        if data.milestones is not None:
            old = await self.repo.plan_milestones(org, [plan.id])
            completed = {m.name.lower(): m.completed_on for m in old if m.completed_on}
            await self.repo.delete_plan_milestones(plan.id)
            await self._write_milestones(org, plan.id, data, completed)
        await self.audit(
            auth,
            client,
            "Changed payment plan",
            plan.name,
            target_type="payment_plan",
            target_id=plan.id,
        )
        await self.commit()
        return (await self._plans_out(auth, [plan]))[0]

    # --- a booking's schedule ---------------------------------------------------------------------

    async def _schedule_out(
        self,
        auth: AuthContext,
        booking_id: uuid.UUID,
        today: date,
        invoices: list[Any] | None = None,
    ) -> list[BookingMilestoneOut]:
        org = auth.organization.id
        milestones = await self.repo.booking_milestones(org, booking_id)
        if invoices is None:
            invoices = await self.repo.booking_invoices(org, booking_id, today)
        live = {i.milestone_id: i.id for i in invoices if i.status != "void" and i.milestone_id}
        return [
            BookingMilestoneOut(
                id=m.id,
                seq=m.seq,
                name=m.name,
                percent=m.percent,
                amount=m.amount,
                trigger=m.trigger,
                due_in_days=m.due_in_days,
                due_date=m.due_date,
                completed_at=m.completed_at,
                invoice_id=live.get(m.id),
                expected_on=m.expected_on,
            )
            for m in milestones
        ]

    async def schedule(
        self, auth: AuthContext, project_id: uuid.UUID, booking_id: uuid.UUID
    ) -> list[BookingMilestoneOut]:
        project = await self.project(auth, project_id)
        if await self.repo.booking(auth.organization.id, project_id, booking_id) is None:
            raise NotFoundError("Booking not found.")
        return await self._schedule_out(auth, booking_id, project.today)

    async def apply_plan(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        booking_id: uuid.UUID,
        data: ApplyPlan,
        client: ClientInfo,
    ) -> list[BookingMilestoneOut]:
        """Copy a plan onto a booking, with the amounts worked out from its agreement value (the
        last
        milestone takes the rounding remainder, so they add up exactly). Also the way to rewrite the
        schedule after a repricing. Refused once any milestone has a live invoice."""
        project = await self.project(auth, project_id)
        org = auth.organization.id
        booking = await self.repo.booking(org, project_id, booking_id)
        if booking is None:
            raise NotFoundError("Booking not found.")
        if booking.status == "cancelled":
            raise ConflictError("A cancelled booking has no payment schedule.")
        if await self.repo.invoice_count(booking_id) > 0:
            raise ConflictError(
                "This booking's schedule is locked: invoices (even void ones) point at its "
                "milestones, and an invoice is a record."
            )
        if data.plan_id:
            plan = await self.repo.plan(org, project_id, data.plan_id)
        else:  # the plan of the flat's tower, or else the project's default
            plan = await self.repo.tower_plan(
                org, project_id, booking.tower_id
            ) or await self.repo.default_plan(org, project_id)
        if plan is None:
            raise NotFoundError(
                "Payment plan not found."
                if data.plan_id
                else "The flat's tower has no plan and the project has no default plan."
            )
        if not plan.is_active:
            raise UnprocessableError("This payment plan is turned off.")
        items = await self.repo.plan_milestones(org, [plan.id])
        dates = {d.seq: d.due_date for d in data.dates}
        for m in items:
            if m.trigger == "on_date" and m.seq not in dates:
                raise UnprocessableError(f"Milestone {m.seq} ({m.name}) needs a date.")

        await self.repo.delete_booking_milestones(booking_id)
        # The stages are shares of the price before GST: the GST in the agreement value (its
        # "GST (...)" charge line) is added back on each invoice at the booking's rate.
        agreed = Decimal(booking.agreement_value) - Decimal(booking.gst_in_value or 0)
        running = Decimal(0)
        reached: list[BookingMilestone] = []  # stages the plan has already completed
        for index, m in enumerate(items):
            last = index == len(items) - 1
            amount = agreed - running if last else money(agreed * m.percent / 100)
            running += amount
            if amount <= 0:
                raise UnprocessableError("A milestone amount works out to zero or less.")
            row = await self.guarded(
                lambda m=m, amount=amount: self.repo.add(
                    BookingMilestone(
                        organization_id=org,
                        project_id=project_id,
                        booking_id=booking_id,
                        seq=m.seq,
                        name=m.name,
                        percent=m.percent,
                        amount=amount,
                        trigger=m.trigger,
                        due_in_days=m.due_in_days,
                        due_date=dates.get(m.seq),
                        plan_id=plan.id,
                        expected_on=m.expected_on,
                    )
                )
            )
            if m.trigger == "on_stage" and m.completed_on is not None:
                reached.append(row)
        await self.audit(
            auth,
            client,
            "Applied payment plan",
            f"{plan.name} to booking {booking.booking_number}",
            target_type="booking",
            target_id=booking_id,
        )
        # A flat booked after a stage was reached is billed for that stage at once.
        for row in reached:
            await self._complete_and_invoice(
                org, project_id, row, by=auth.user.id, tax_percent=None
            )
        await self.complete_due(
            project_id=project_id, booking_id=booking_id, auth=auth, client=client
        )
        await self.commit()
        return await self._schedule_out(auth, booking_id, project.today)

    async def complete_stage(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        plan_id: uuid.UUID,
        seq: int,
        data: StageComplete,
        client: ClientInfo,
    ) -> ActionResult:
        """A construction stage is reached (for a tower's plan: the tower's stage). It is recorded
        on the plan, so bookings made later are billed for it at once, and every live booking
        still waiting for it is completed now, each raising its invoice (its demand)."""
        project = await self.project(auth, project_id)
        org = auth.organization.id
        plan = await self.repo.plan(org, project_id, plan_id)
        if plan is None:
            raise NotFoundError("Payment plan not found.")
        stage = next(
            (m for m in await self.repo.plan_milestones(org, [plan.id]) if m.seq == seq), None
        )
        if stage is None:
            raise NotFoundError("The plan has no such stage.")
        if stage.trigger != "on_stage":
            raise UnprocessableError(
                "Only a construction stage is completed by hand; this one completes by itself."
            )
        when = data.completed_on or project.today
        if when > project.today:
            raise UnprocessableError("A stage cannot be completed in the future.")
        if stage.completed_on is None:
            stage.completed_on = when
            await self.guarded(self.session.flush)
        changed = 0
        for milestone in await self.repo.waiting_on_stage(org, plan.id, stage.name):
            invoice = await self._complete_and_invoice(
                org, project_id, milestone, by=auth.user.id, tax_percent=data.tax_percent
            )
            if invoice is not None:
                changed += 1
        await self.audit(
            auth,
            client,
            "Completed construction stage",
            f"{plan.name}: {stage.name} ({changed} booking(s) billed)",
            target_type="payment_plan",
            target_id=plan.id,
        )
        await self.commit()
        return ActionResult(action="complete", changed=changed, skipped=0, skipped_items=[])

    # --- completing milestones raises invoices ----------------------------------------------------

    async def complete_due(
        self,
        *,
        project_id: uuid.UUID | None = None,
        booking_id: uuid.UUID | None = None,
        batch: int = BATCH,
        auth: AuthContext | None = None,
        client: ClientInfo | None = None,
    ) -> int:
        """Complete the milestones that have reached their point (booked, agreement dated,
        registered,
        the fixed date). One bounded batch, safe to run twice: completing is a conditional update,
        so a
        second run finds nothing to do. Returns how many were completed."""
        due = await self.repo.due_milestones(
            project_id=project_id, booking_id=booking_id, limit=batch
        )
        done = 0
        for row in due:
            milestone = (
                await self.repo.milestones_by_ids(row.organization_id, row.project_id, [row.id])
            )[0]
            invoice = await self._complete_and_invoice(
                row.organization_id,
                row.project_id,
                milestone,
                by=auth.user.id if auth else None,
                tax_percent=None,
            )
            if invoice is not None:
                done += 1
                detail = f"{milestone.name}: {invoice.invoice_number}"
                if auth is not None and client is not None:
                    await self.audit(
                        auth, client, "Completed milestone", detail,
                        target_type="milestone", target_id=milestone.id,
                    )  # fmt: skip
                else:
                    await record_system_audit(
                        self.session,
                        row.organization_id,
                        label="system:milestones",
                        category="Finance",
                        action="Completed milestone",
                        detail=detail,
                        target_type="milestone",
                        target_id=milestone.id,
                    )
        return done

    async def _complete_and_invoice(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        milestone: BookingMilestone,
        *,
        by: uuid.UUID | None,
        tax_percent: Decimal | None,
    ) -> Invoice | None:
        """Complete the milestone and raise its invoice in the same transaction. If it was completed
        already, return its live invoice (the same one), and raise nothing. ``tax_percent`` None
        uses the booking's GST rate (the booking form's), or the default rate without one."""
        from app.modules.finance.rcv_billing import managed_milestones

        if milestone.id in await managed_milestones(self.session, org, [milestone.id]):
            return None  # a payment rule governs it: it is billed only through a billing batch
        completed = await self.repo.complete_milestone(milestone.id, by)
        existing = await self.repo.live_invoice_for_milestone(milestone.id)
        if existing is not None:
            return existing
        if not completed:
            return None  # completed earlier and its invoice was voided: not raised again by itself
        project = await self.repo.project(org, project_id)
        booking = await self.repo.booking(org, project_id, milestone.booking_id)
        if project is None or booking is None:
            return None
        issued = project.today
        if tax_percent is None:
            tax_percent = (
                Decimal(booking.gst_rate) if booking.gst_rate is not None else self.default_tax
            )
        return await self._new_invoice(
            org,
            project_id,
            booking,
            milestone=milestone,
            taxable=milestone.amount,
            milestone_name=milestone.name,
            share=milestone.percent,
            issued_on=issued,
            due_date=issued + timedelta(days=milestone.due_in_days),
            tax_percent=tax_percent,
            created_by=by,
        )

    async def complete_milestones(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        data: MilestoneAction,
        client: ClientInfo,
    ) -> ActionResult:
        """A person completes the milestones that wait for a construction stage."""
        await self.project(auth, project_id)
        org = auth.organization.id
        found = {
            m.id: m for m in await self.repo.milestones_by_ids(org, project_id, data.milestone_ids)
        }
        changed = 0
        skipped: list[Skipped] = []
        for mid in data.milestone_ids:
            m = found.get(mid)
            if m is None:
                skipped.append(Skipped(id=mid, reason="Not found."))
            elif m.trigger != "on_stage":
                skipped.append(Skipped(id=mid, reason="This milestone completes by itself."))
            elif m.completed_at is not None:
                skipped.append(Skipped(id=mid, reason="Already completed."))
            elif m.id in await _managed(self.session, org, [m.id]):
                skipped.append(
                    Skipped(
                        id=mid, reason="A payment rule governs it: bill it through a billing batch."
                    )
                )
            else:
                booking = await self.repo.booking(org, project_id, m.booking_id)
                if booking is None or booking.status == "cancelled":
                    skipped.append(Skipped(id=mid, reason="The booking is cancelled."))
                    continue
                invoice = await self._complete_and_invoice(
                    org,
                    project_id,
                    m,
                    by=auth.user.id,
                    tax_percent=data.tax_percent,
                )
                if invoice is None:
                    skipped.append(Skipped(id=mid, reason="Already completed."))
                else:
                    changed += 1
        if changed:
            await self.audit(
                auth,
                client,
                "Completed milestones",
                f"{changed} milestone(s)",
                target_type="milestone",
            )
        await self.commit()
        return ActionResult(
            action=data.action, changed=changed, skipped=len(skipped), skipped_items=skipped
        )

    # --- invoices ---------------------------------------------------------------------------------

    async def _new_invoice(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        booking: Any,
        *,
        milestone: BookingMilestone | None,
        taxable: Decimal,
        milestone_name: str | None,
        share: Decimal | None,
        issued_on: date,
        due_date: date,
        tax_percent: Decimal,
        created_by: uuid.UUID | None,
    ) -> Invoice:
        """Build an invoice for a milestone that completed by itself (no client, so no key). It
        copies the buyer's name and address and the agreement
        value from the booking, so the paper never changes later. The totals are generated by the
        database, and the number comes from an atomic counter."""
        series = financial_year(issued_on)
        seq = await self.repo.next_number(org, project_id, "invoice", series)
        invoice = Invoice(
            organization_id=org,
            project_id=project_id,
            booking_id=booking.id,
            milestone_id=milestone.id if milestone else None,
            series=series,
            seq=seq,
            invoice_number=invoice_number(series, seq),
            billed_to_name=booking.buyer_name,
            billed_to_address=booking.address or None,
            agreement_value=booking.agreement_value,
            milestone_name=milestone_name,
            share_percent=share,
            taxable_amount=taxable,
            tax_percent=tax_percent,
            issued_on=issued_on,
            due_date=due_date,
            created_by=created_by,
        )
        invoice = await self.guarded(lambda: self.repo.add(invoice))
        if milestone is not None and milestone.trigger == "on_booking":
            # The booking form takes the booking amount before this invoice exists: it is not asked
            # for again. Every other invoice starts unpaid, whatever advance the buyer has.
            await self._apply_advances(invoice, by=created_by)
        return invoice

    async def _apply_advances(self, invoice: Invoice, *, by: uuid.UUID | None) -> Decimal:
        """Pay an invoice from the booking's payments that no invoice has used: the recorded ones,
        oldest first, up to the balance. What is left stays an advance. Returns the amount
        applied."""
        payments = await self.repo.advances(invoice.organization_id, invoice.booking_id)
        # Read after the payments are locked, so two people applying at once see each other's work.
        await self.session.refresh(invoice, with_for_update=True)
        balance = left = invoice.total_amount - invoice.received_amount
        for payment in payments:
            take = min(left, payment.amount - payment.allocated_amount)
            if take <= 0:
                break
            await self._allocate(
                invoice.organization_id,
                payment,
                [AllocationIn(invoice_id=invoice.id, amount=take)],
                auto=False,
                by=by,
            )
            left -= take
        return balance - left

    async def apply_advance(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        invoice_id: uuid.UUID,
        client: ClientInfo,
    ) -> InvoiceDetail:
        """A person pays an invoice from the money the buyer has already paid."""
        await self.project(auth, project_id)
        invoice = await self.repo.invoice(auth.organization.id, project_id, invoice_id)
        if invoice is None:
            raise NotFoundError("Invoice not found.")
        if invoice.voided_at is not None:
            raise ConflictError(f"Invoice {invoice.invoice_number} is void.")
        applied = await self._apply_advances(invoice, by=auth.user.id)
        if applied <= 0:
            raise ConflictError("There is no advance to apply to this invoice.")
        await self.audit(
            auth,
            client,
            "Applied advance",
            f"{applied} to {invoice.invoice_number}",
            target_type="invoice",
            target_id=invoice.id,
        )
        await self.commit()
        return await self.invoice_detail(auth, project_id, invoice_id)

    async def create_invoice(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        data: InvoiceCreate,
        key: str,
        client: ClientInfo,
    ) -> tuple[InvoiceDetail, bool]:
        """Raise an invoice from a milestone or an ad hoc amount. The client sends the booking, the
        milestone or amount, the due date and a tax percentage, never a total. It starts unpaid: an
        advance the buyer has is applied by a person (``apply_advance``), never by raising."""
        project = await self.project(auth, project_id)
        org = auth.organization.id
        fingerprint = request_hash(str(project_id), data.model_dump(mode="json"))
        earlier = await self.replay(self.repo.invoice_by_key, auth, key, fingerprint)
        if earlier is not None:
            return await self.invoice_detail(auth, project_id, earlier.id), False
        booking = await self.repo.booking(org, project_id, data.booking_id)
        if booking is None:
            raise NotFoundError("Booking not found.")
        if booking.status == "cancelled":
            raise ConflictError("A cancelled booking cannot be invoiced.")
        issued = project.today
        milestone: BookingMilestone | None = None
        name: str | None
        share: Decimal | None
        if data.milestone_id is not None:
            found = await self.repo.milestones_by_ids(org, project_id, [data.milestone_id])
            if not found or found[0].booking_id != booking.id:
                raise NotFoundError("Milestone not found on this booking.")
            milestone = found[0]
            if await self.repo.live_invoice_for_milestone(milestone.id) is not None:
                raise ConflictError("This milestone already has an invoice.")
            taxable, name, share = milestone.amount, milestone.name, milestone.percent
            due = data.due_date or issued + timedelta(days=milestone.due_in_days)
        else:
            taxable, name, share, due = (
                need(data.amount, "The amount"),
                data.description,
                None,
                need(data.due_date, "The due date"),
            )
        if due < issued:
            raise UnprocessableError("The due date cannot be before today.")
        series = financial_year(issued)
        seq = await self.repo.next_number(org, project_id, "invoice", series)
        invoice = Invoice(
            organization_id=org,
            project_id=project_id,
            booking_id=booking.id,
            milestone_id=milestone.id if milestone else None,
            series=series,
            seq=seq,
            invoice_number=invoice_number(series, seq),
            billed_to_name=booking.buyer_name,
            billed_to_address=booking.address or None,
            agreement_value=booking.agreement_value,
            milestone_name=name,
            share_percent=share,
            taxable_amount=taxable,
            tax_percent=data.tax_percent,
            issued_on=issued,
            due_date=due,
            idempotency_key=key,
            request_hash=fingerprint,
            created_by=auth.user.id,
        )
        invoice, created = await self.insert_idempotent(
            invoice, self.repo.invoice_by_key, auth, key, fingerprint
        )
        if created:
            if milestone is not None:
                await self.repo.complete_milestone(milestone.id, auth.user.id)
            await self.audit(
                auth,
                client,
                "Raised invoice",
                f"{invoice.invoice_number} for booking {booking.booking_number}",
                target_type="invoice",
                target_id=invoice.id,
            )
        await self.commit()
        return await self.invoice_detail(auth, project_id, invoice.id), created

    async def edit_invoice(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        invoice_id: uuid.UUID,
        data: InvoiceUpdate,
        client: ClientInfo,
    ) -> InvoiceDetail:
        """Correct an invoice (Administrators). Its number, issue date, booking and milestone stay,
        and its total never goes below what is already received. The audit entry says what changed
        from what."""
        await self.project(auth, project_id)
        org = auth.organization.id
        invoice = await self.repo.invoice(org, project_id, invoice_id, lock=True)
        if invoice is None:
            raise NotFoundError("Invoice not found.")
        if invoice.voided_at is not None:
            raise ConflictError("A void invoice cannot be edited.")
        sent = data.model_dump(exclude_unset=True)
        names = {"description": "milestone_name", "amount": "taxable_amount"}
        new = {names.get(field, field): value for field, value in sent.items()}
        if "billed_to_address" in new:
            new["billed_to_address"] = new["billed_to_address"] or None
        new = {field: value for field, value in new.items() if getattr(invoice, field) != value}
        if "milestone_name" in new and invoice.milestone_id is not None:
            raise UnprocessableError("This invoice carries its milestone's name.")
        if new.get("due_date", invoice.due_date) < invoice.issued_on:
            raise UnprocessableError("The due date cannot be before the invoice date.")
        taxable = new.get("taxable_amount", invoice.taxable_amount)
        tax = new.get("tax_percent", invoice.tax_percent)
        total = taxable + (taxable * tax / 100).quantize(Decimal("0.01"), ROUND_HALF_UP)
        if total < invoice.received_amount:
            raise ConflictError(
                f"{format_rupees(invoice.received_amount)} is already received against this "
                "invoice, so its total cannot be less than that."
            )
        if not new:
            return await self.invoice_detail(auth, project_id, invoice_id)
        changes = ", ".join(
            "address changed"  # personal, so not copied into the log
            if field == "billed_to_address"
            else f"{_FIELDS[field]} {getattr(invoice, field)} -> {value}"
            for field, value in new.items()
        )
        if "taxable_amount" in new and invoice.milestone_id is not None:
            # The share is printed beside the amount, so it stays only while the two agree.
            [milestone] = await self.repo.milestones_by_ids(org, project_id, [invoice.milestone_id])
            new["share_percent"] = milestone.percent if taxable == milestone.amount else None

        async def write() -> None:
            for field, value in new.items():
                setattr(invoice, field, value)
            await self.session.flush()

        await self.guarded(write)
        await self.audit(
            auth, client, "Edited invoice", f"{invoice.invoice_number}: {changes}",
            target_type="invoice", target_id=invoice_id,
        )  # fmt: skip
        await self.commit()
        return await self.invoice_detail(auth, project_id, invoice_id)

    async def delete_invoice(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        invoice_id: uuid.UUID,
        reason: str,
        client: ClientInfo,
    ) -> None:
        """Delete an invoice that never had a payment (Administrators). Its number is not used
        again. The audit entry keeps what it was."""
        await self.project(auth, project_id)
        org = auth.organization.id
        invoice = await self.repo.invoice(org, project_id, invoice_id, lock=True)
        if invoice is None:
            raise NotFoundError("Invoice not found.")
        if await self.repo.was_paid(org, invoice_id):
            raise ConflictError(
                "A payment was recorded against this invoice, so it cannot be deleted."
            )
        was = (
            f"{invoice.invoice_number} to {invoice.billed_to_name}, "
            f"{format_rupees(invoice.total_amount)}, issued {invoice.issued_on}. Reason: {reason}"
        )
        await self.guarded(lambda: self.repo.delete_invoice(org, invoice_id))
        await self.audit(
            auth, client, "Deleted invoice", was, target_type="invoice", target_id=invoice_id
        )
        await self.commit()

    async def invoice_action(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        data: InvoiceAction,
        client: ClientInfo,
    ) -> ActionResult:
        """Void (with a reason, only while nothing is received) or send a reminder, for one invoice
        or
        many, through the same code. One audit entry per call."""
        await self.project(auth, project_id)
        org = auth.organization.id
        found = {
            i.id: i for i in await self.repo.invoices_by_ids(org, project_id, data.invoice_ids)
        }
        changed = 0
        skipped: list[Skipped] = []
        for iid in data.invoice_ids:
            inv = found.get(iid)
            if inv is None:
                skipped.append(Skipped(id=iid, reason="Not found."))
            elif inv.voided_at is not None:
                skipped.append(Skipped(id=iid, reason="Already void."))
            elif data.action == "void":
                reason = need(data.reason, "The reason")
                if inv.received_amount > 0:
                    skipped.append(Skipped(id=iid, reason="Money is received against it."))
                elif await self.guarded(
                    lambda inv=inv, reason=reason: self.repo.void_invoice(
                        inv.id, auth.user.id, reason
                    )
                ):
                    changed += 1
                else:
                    skipped.append(Skipped(id=iid, reason="Money is received against it."))
            elif inv.received_amount >= inv.total_amount:
                skipped.append(Skipped(id=iid, reason="Already paid."))
            else:
                self.session.add(
                    InvoiceReminder(
                        organization_id=org,
                        invoice_id=inv.id,
                        channel=data.channel,
                        sent_by=auth.user.id,
                        note=data.note,
                    )
                )
                changed += 1
        if changed:
            label = "Voided invoices" if data.action == "void" else "Sent invoice reminders"
            await self.audit(auth, client, label, f"{changed} invoice(s)", target_type="invoice")
        await self.commit()
        return ActionResult(
            action=data.action, changed=changed, skipped=len(skipped), skipped_items=skipped
        )

    async def list_invoices(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        f: InvoiceFilters,
        *,
        cursor: str | None,
        limit: int,
    ) -> InvoicePage:
        project = await self.project(auth, project_id)
        after = decode_cursor(cursor) if cursor else None
        rows = await self.repo.list_invoices(
            auth.organization.id, project_id, f, project.today, after=after, limit=limit + 1
        )
        page = rows[:limit]
        return InvoicePage(
            items=[InvoiceRow.model_validate(dict(r._mapping)) for r in page],
            next_cursor=encode_cursor(page[-1].issued_on, page[-1].id)
            if len(rows) > limit
            else None,
        )

    async def invoice_stats(
        self, auth: AuthContext, project_id: uuid.UUID, f: InvoiceFilters
    ) -> InvoiceStats:
        project = await self.project(auth, project_id)
        row = await self.repo.invoice_stats(auth.organization.id, project_id, f, project.today)
        return InvoiceStats(
            invoiced=money(row.invoiced),
            received=money(row.received),
            pending=money(row.pending),
            overdue=money(row.overdue),
            invoice_count=row.invoice_count,
            overdue_count=row.overdue_count,
        )

    async def invoice_detail(
        self, auth: AuthContext, project_id: uuid.UUID, invoice_id: uuid.UUID
    ) -> InvoiceDetail:
        project = await self.project(auth, project_id)
        org = auth.organization.id
        row = await self.repo.invoice_row(org, project_id, invoice_id, project.today)
        if row is None:
            raise NotFoundError("Invoice not found.")
        timeline = await self.repo.invoice_timeline(org, invoice_id)
        reminders = await self.repo.reminders(org, invoice_id)
        return InvoiceDetail(
            **dict(row._mapping),
            advance_available=money(await self.repo.advance_left(org, row.booking_id)),
            timeline=[TimelineEntry.model_validate(dict(t._mapping)) for t in timeline],
            reminders=[ReminderOut.model_validate(r, from_attributes=True) for r in reminders],
        )

    async def demand_letter(
        self, auth: AuthContext, project_id: uuid.UUID, invoice_id: uuid.UUID
    ) -> tuple[str, bytes]:
        """The demand letter for one invoice, as a PDF, with its file name."""
        row, model = await self._demand_model(auth, project_id, invoice_id)
        _require_account(row)
        text = demand.letter(model)
        name = f"Demand letter {row.unit_number} {row.issued_on:%d-%m-%Y}.pdf"
        return name, make_pdf(text, labelled=False)

    async def _demand_model(
        self, auth: AuthContext, project_id: uuid.UUID, invoice_id: uuid.UUID
    ) -> tuple[Any, demand.Demand]:
        await self.project(auth, project_id)
        row = await self.repo.demand_context(auth.organization.id, project_id, invoice_id)
        if row is None:
            raise NotFoundError("Invoice not found.")
        if row.voided_at is not None:
            raise ConflictError("A voided invoice has no demand letter.")
        account = demand.Account(
            row.collection_account_name or auth.organization.name,
            row.collection_account_no or "To be updated in project settings",
            row.collection_ifsc or "—",
            row.collection_bank or "—",
            row.collection_branch or "—",
        )
        model = demand.Demand(
            issued_on=row.issued_on,
            due_date=row.due_date,
            buyers=[row.buyers or row.billed_to_name.upper()],
            unit=row.unit_number,
            floor=row.floor,
            project=row.project_name,
            stage=row.milestone_name,
            construction_stage=row.milestone_trigger == "on_stage",
            base=Decimal(row.taxable_amount),
            gst=Decimal(row.tax_amount),
            total=Decimal(row.total_amount),
            account=account,
        )
        return row, model

    async def document_signature(
        self, auth: AuthContext, project_id: uuid.UUID, storage: FileStorage
    ) -> SignatureOut | None:
        await self.project(auth, project_id)
        return await organization_signature(self.session, storage, auth.organization.id)

    async def demand_letter_html(
        self, auth: AuthContext, project_id: uuid.UUID, invoice_id: uuid.UUID
    ) -> dict[str, str | bool | None]:
        row, model = await self._demand_model(auth, project_id, invoice_id)
        html = demand.letter_html(model, company_name=auth.organization.name)
        return {
            "html": html,
            "word_filename": f"Demand-letter-{row.unit_number}-{row.issued_on:%d-%m-%Y}.doc",
            "buyer_email": row.billed_to_email,
            "subject": demand.SUBJECT,
            "account_missing": _account_missing(row),
        }

    async def send_demand_letter_email(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        invoice_id: uuid.UUID,
        mailer: EmailSender,
        to_email: str | None = None,
    ) -> dict[str, str]:
        row, model = await self._demand_model(auth, project_id, invoice_id)
        _require_account(row)
        recipient = (to_email or row.billed_to_email or "").strip()
        if not recipient or "@" not in recipient:
            raise UnprocessableError("Buyer email is required to send the demand letter.")
        plain = demand.letter(model)
        html = demand.letter_html(model, company_name=auth.organization.name)
        await mailer.send(
            Email(
                to=recipient,
                subject=f"{demand.SUBJECT} — Flat {row.unit_number} ({row.project_name})",
                text=plain,
                html=html,
            )
        )
        return {"sent_to": recipient}

    # --- payments ---------------------------------------------------------------------------------

    async def record_payment(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        data: PaymentCreate,
        key: str,
        client: ClientInfo,
        *,
        commit: bool = True,
    ) -> tuple[PaymentRow, bool]:
        """Record money received from a buyer, as a receipt, with optional allocations. The same
        cheque or UTR cannot be recorded twice for a project, and cash is limited per booking per
        day. ``commit=False`` leaves the transaction open for the caller (the booking form records
        the booking amount in the same transaction as the booking)."""
        project = await self.project(auth, project_id)
        org = auth.organization.id
        fingerprint = request_hash(str(project_id), data.model_dump(mode="json"))
        earlier = await self.replay(self.repo.payment_by_key, auth, key, fingerprint)
        if earlier is not None:
            return await self._payment_row(auth, project_id, earlier.id), False
        booking = await self.repo.booking(org, project_id, data.booking_id)
        if booking is None:
            raise NotFoundError("Booking not found.")
        if booking.status == "cancelled":
            raise ConflictError("A cancelled booking cannot receive payments. Record a settlement.")
        if data.received_on > project.today:
            raise UnprocessableError("The received date cannot be in the future.")
        if data.bank_account_id is not None and (
            await self.repo.bank_account(org, project_id, data.bank_account_id) is None
        ):
            raise NotFoundError("Bank account not found.")
        if data.mode == "cash" and self.cash_limit > 0:
            already = await self.repo.cash_received_on(org, data.booking_id, data.received_on)
            if already + data.amount >= self.cash_limit:
                raise UnprocessableError(
                    f"Cash of {self.cash_limit:,.0f} or more from one person in a day cannot be "
                    "received. Take the rest by bank transfer, cheque or UPI."
                )
        series = financial_year(data.received_on)
        seq = await self.repo.next_number(org, project_id, "receipt", series)
        payment = Payment(
            organization_id=org,
            project_id=project_id,
            booking_id=data.booking_id,
            receipt_series=series,
            receipt_seq=seq,
            receipt_number=receipt_number(series, seq),
            payer_name=data.payer_name or booking.buyer_name,
            amount=data.amount,
            mode=data.mode,
            reference=data.reference,
            instrument_date=data.instrument_date,
            received_on=data.received_on,
            drawee_bank=data.drawee_bank,
            bank_account_id=data.bank_account_id,
            note=data.note,
            idempotency_key=key,
            request_hash=fingerprint,
            created_by=auth.user.id,
        )
        payment, created = await self.insert_idempotent(
            payment, self.repo.payment_by_key, auth, key, fingerprint
        )
        if created:
            if data.allocations or data.auto_allocate:
                await self._allocate(
                    org, payment, data.allocations, auto=data.auto_allocate, by=auth.user.id
                )
            await self.audit(
                auth,
                client,
                "Recorded payment",
                f"{payment.receipt_number}: {payment.amount} for booking {booking.booking_number}",
                target_type="payment",
                target_id=payment.id,
            )
            await notify_users_with_permission(
                self.session,
                organization_id=org,
                permission="finance:view",
                kind="payment_received",
                title="Payment received",
                body=f"{format_rupees(payment.amount)} from {payment.payer_name} "
                f"(receipt {payment.receipt_number})",
                link="/finance/invoices",
                project_id=project_id,
                dedupe_key=f"payment:{payment.id}",
                actor_id=auth.user.id,
            )
            from app.modules.partners.service import accrue_partner_commission

            await accrue_partner_commission(self.session, org, project_id, booking.id)
        if commit:
            await self.commit()
        return await self._payment_row(auth, project_id, payment.id), created

    async def _allocate(
        self,
        org: uuid.UUID,
        payment: Payment,
        items: list[Any],
        *,
        auto: bool,
        by: uuid.UUID | None,
    ) -> Decimal:
        """The one allocation function. Spread a payment over invoices of the same booking, either
        as
        asked or oldest due first. The database also refuses an over-allocation and an allocation
        across bookings, and keeps the running totals exact. The payment is locked first, so the
        same money is never given out twice. Returns the amount allocated."""
        await self.session.refresh(payment, with_for_update=True)
        if payment.status != "recorded":
            raise ConflictError(f"A {payment.status} payment cannot be allocated.")
        free = payment.amount - payment.allocated_amount
        plan: list[tuple[Invoice, Decimal]] = []
        if auto:
            for invoice in await self.repo.open_invoices(org, payment.booking_id):
                if free <= 0:
                    break
                take = min(free, invoice.total_amount - invoice.received_amount)
                if take > 0:
                    plan.append((invoice, take))
                    free -= take
        else:
            wanted = {i.invoice_id for i in items}
            found = {
                i.id: i
                for i in await self.repo.invoices_by_ids(org, payment.project_id, list(wanted))
            }
            used: dict[uuid.UUID, Decimal] = {}
            for item in items:
                target = found.get(item.invoice_id)
                if target is None:
                    raise NotFoundError("Invoice not found.")
                invoice = target
                if invoice.booking_id != payment.booking_id:
                    raise UnprocessableError(
                        "An invoice of another booking cannot be paid by this payment."
                    )
                if invoice.voided_at is not None:
                    raise ConflictError(f"Invoice {invoice.invoice_number} is void.")
                used[invoice.id] = used.get(invoice.id, Decimal(0)) + item.amount
                if used[invoice.id] > invoice.total_amount - invoice.received_amount:
                    raise UnprocessableError(
                        f"{invoice.invoice_number} has only "
                        f"{invoice.total_amount - invoice.received_amount} left to pay."
                    )
                plan.append((invoice, item.amount))
            free -= sum((a for _, a in plan), Decimal(0))
            if free < 0:
                raise UnprocessableError("The allocations are more than the payment amount.")
        total = Decimal(0)
        for invoice, amount in plan:
            await self.guarded(
                lambda invoice=invoice, amount=amount: self.repo.add(
                    PaymentAllocation(
                        organization_id=org,
                        booking_id=payment.booking_id,
                        payment_id=payment.id,
                        invoice_id=invoice.id,
                        amount=amount,
                        created_by=by,
                    )
                )
            )
            total += amount
        await self.session.refresh(payment)
        return total

    async def new_receipt(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        booking: Any,
        *,
        amount: Decimal,
        reference: str,
        received_on: date,
        bank_account_id: uuid.UUID,
        payer_name: str | None,
        note: str | None,
    ) -> Payment:
        """A bank transfer received into an account, entered from its statement line: the receipt
        number, the booking's buyer as payer, same date and amount as the line. The caller confirms
        the
        match in the same transaction."""
        org = auth.organization.id
        series = financial_year(received_on)
        seq = await self.repo.next_number(org, project_id, "receipt", series)
        return await self.guarded(
            lambda: self.repo.add(
                Payment(
                    organization_id=org,
                    project_id=project_id,
                    booking_id=booking.id,
                    receipt_series=series,
                    receipt_seq=seq,
                    receipt_number=receipt_number(series, seq),
                    payer_name=payer_name or booking.buyer_name,
                    amount=amount,
                    mode="bank_transfer",
                    reference=reference,
                    received_on=received_on,
                    bank_account_id=bank_account_id,
                    note=note,
                    created_by=auth.user.id,
                )
            )
        )

    async def payment_action(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        data: PaymentAction,
        client: ClientInfo,
    ) -> PaymentRow:
        """Allocate, deallocate, bounce or void a payment. Bouncing or voiding first voids its
        allocations, so the invoices it paid reopen, all in one transaction."""
        await self.project(auth, project_id)
        org = auth.organization.id
        payment = await self.repo.payment(org, project_id, data.payment_id)
        if payment is None:
            raise NotFoundError("Payment not found.")
        if data.action == "allocate":
            amount = await self._allocate(
                org, payment, data.allocations, auto=data.auto_allocate, by=auth.user.id
            )
            await self.audit(
                auth, client, "Allocated payment", f"{payment.receipt_number}: {amount}",
                target_type="payment", target_id=payment.id,
            )  # fmt: skip
        elif data.action == "deallocate":
            reason = need(data.reason, "The reason")
            voided = await self.guarded(
                lambda: self.repo.void_allocations(payment.id, reason, data.invoice_id)
            )
            if voided == 0:
                raise ConflictError("There is nothing to deallocate.")
            await self.audit(
                auth,
                client,
                "Deallocated payment",
                f"{payment.receipt_number}: {voided} allocation(s)",
                target_type="payment",
                target_id=payment.id,
            )
        else:
            reason = need(data.reason, "The reason")
            status = "bounced" if data.action == "bounce" else "void"
            if payment.status != "recorded":
                raise ConflictError(f"This payment is already {payment.status}.")
            if status == "bounced" and payment.mode not in BOUNCING_MODES:
                raise UnprocessableError(
                    "Only a cheque or a demand draft can bounce. Void this payment instead."
                )
            await self.guarded(
                lambda: self.repo.void_allocations(payment.id, f"Payment {status}: {reason}")
            )
            changed = await self.guarded(
                lambda: self.repo.set_payment_status(payment.id, status, reason, auth.user.id)
            )
            if not changed:
                raise ConflictError(f"This payment is already {payment.status}.")
            await self.audit(
                auth,
                client,
                "Bounced payment" if status == "bounced" else "Voided payment",
                f"{payment.receipt_number}: {payment.amount}",
                target_type="payment",
                target_id=payment.id,
            )
        await self.commit()
        return await self._payment_row(auth, project_id, payment.id)

    async def set_payment_account(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        payment_id: uuid.UUID,
        bank_account_id: uuid.UUID,
        client: ClientInfo,
    ) -> PaymentRow:
        """Add the bank account a receipt was paid into, when it was recorded without one, so that
        it can be reconciled. An account that is already there is never changed."""
        await self.project(auth, project_id)
        org = auth.organization.id
        payment = await self.repo.payment(org, project_id, payment_id)
        if payment is None:
            raise NotFoundError("Payment not found.")
        if payment.status != "recorded":
            raise ConflictError(f"This payment is already {payment.status}.")
        account = await self.repo.bank_account(org, project_id, bank_account_id)
        if account is None:
            raise NotFoundError("Bank account not found.")
        done = await self.session.scalars(
            update(Payment)
            .where(
                Payment.id == payment_id,
                Payment.status == "recorded",
                Payment.bank_account_id.is_(None),
            )
            .values(bank_account_id=account.id, updated_at=func.now())
            .returning(Payment.id)
            .execution_options(synchronize_session=False)
        )
        if done.first() is None:
            raise ConflictError("This payment already has a bank account.")
        await self.audit(
            auth,
            client,
            "Added payment bank account",
            f"{payment.receipt_number}: {account.name}",
            target_type="payment",
            target_id=payment.id,
        )
        await self.commit()
        return await self._payment_row(auth, project_id, payment.id)

    async def payment_receipt(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        payment_id: uuid.UUID,
        storage: FileStorage,
    ) -> tuple[str, bytes]:
        """The receipt for one payment, as a PDF, with its file name."""
        await self.project(auth, project_id)
        org = auth.organization.id
        row = await self.repo.receipt_context(org, project_id, payment_id)
        if row is None:
            raise NotFoundError("Payment not found.")
        if row.status != "recorded":
            raise ConflictError(f"A {row.status} payment has no receipt.")
        lines = await self.repo.receipt_lines(org, payment_id)
        logo = await organization_logo(self.session, storage, org)
        pdf = receipt_pdf(
            Receipt(
                company=auth.organization.name,
                project=row.project_name,
                number=row.receipt_number,
                received_on=row.received_on,
                payer=row.payer_name,
                buyer=row.buyer_name,
                address=row.address or None,
                unit=row.unit_number,
                booking=row.booking_number,
                amount=Decimal(row.amount),
                mode=row.mode,
                reference=row.reference,
                instrument_date=row.instrument_date,
                drawee_bank=row.drawee_bank,
                paid=[
                    Paid(i.invoice_number, i.milestone_name or "Invoice", Decimal(i.amount))
                    for i in lines
                ],
                advance=Decimal(row.unallocated),
            ),
            picture(*logo) if logo else None,
        )
        return f"Receipt {row.receipt_number.replace('/', '-')}.pdf", pdf

    async def _payment_row(
        self, auth: AuthContext, project_id: uuid.UUID, payment_id: uuid.UUID
    ) -> PaymentRow:
        row = await self.repo.payment_row(auth.organization.id, project_id, payment_id)
        if row is None:
            raise NotFoundError("Payment not found.")
        return PaymentRow.model_validate(dict(row._mapping))

    async def list_payments(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        f: PaymentFilters,
        *,
        cursor: str | None,
        limit: int,
    ) -> PaymentPage:
        await self.project(auth, project_id)
        after = decode_cursor(cursor) if cursor else None
        rows = await self.repo.list_payments(
            auth.organization.id, project_id, f, after=after, limit=limit + 1
        )
        page = rows[:limit]
        return PaymentPage(
            items=[PaymentRow.model_validate(dict(r._mapping)) for r in page],
            next_cursor=encode_cursor(page[-1].received_on, page[-1].id)
            if len(rows) > limit
            else None,
        )

    async def search_bookings(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        *,
        q: str | None,
        include_cancelled: bool,
        limit: int,
    ) -> list[BookingPick]:
        await self.project(auth, project_id)
        rows = await self.repo.search_bookings(
            auth.organization.id,
            project_id,
            q=q,
            include_cancelled=include_cancelled,
            limit=limit,
        )
        return [BookingPick.model_validate(dict(r._mapping)) for r in rows]

    # --- one booking's money ----------------------------------------------------------------------

    async def booking_finance(
        self, auth: AuthContext, project_id: uuid.UUID, booking_id: uuid.UUID
    ) -> BookingFinance:
        """A booking's schedule, invoices, payments and balance in one response."""
        project = await self.project(auth, project_id)
        org = auth.organization.id
        booking = await self.repo.booking(org, project_id, booking_id)
        if booking is None:
            raise NotFoundError("Booking not found.")
        invoices = await self.repo.booking_invoices(org, booking_id, project.today)
        payments = await self.repo.booking_payments(org, booking_id)
        paid: dict[uuid.UUID, list[PaidInvoice]] = {}
        for line in await self.repo.booking_paid_invoices(org, booking_id):
            paid.setdefault(line.payment_id, []).append(
                PaidInvoice.model_validate(dict(line._mapping))
            )
        live = [i for i in invoices if i.status != "void"]
        recorded = [p for p in payments if p.status == "recorded"]
        settlement = await self.repo.settlement(org, booking_id)
        return BookingFinance(
            booking_id=booking.id,
            booking_number=booking.booking_number,
            buyer_name=booking.buyer_name,
            status=booking.status,
            agreement_value=booking.agreement_value,
            invoiced=money(sum((i.total_amount for i in live), Decimal(0))),
            received=money(sum((p.amount for p in recorded), Decimal(0))),
            pending=money(sum((i.balance for i in live), Decimal(0))),
            overdue=money(sum((i.balance for i in live if i.status == "overdue"), Decimal(0))),
            advance=money(sum((p.unallocated for p in recorded), Decimal(0))),
            milestones=await self._schedule_out(auth, booking_id, project.today, invoices),
            invoices=[InvoiceRow.model_validate(dict(i._mapping)) for i in invoices],
            payments=[
                BookingPaymentRow.model_validate({**p._mapping, "paid": paid.get(p.id, [])})
                for p in payments
            ],
            settlement=await self._settlement_out(org, settlement) if settlement else None,
        )

    # --- cancellation settlements -----------------------------------------------------------------

    async def _settlement_out(self, org: uuid.UUID, s: CancellationSettlement) -> SettlementOut:
        return SettlementOut(
            id=s.id,
            booking_id=s.booking_id,
            received_amount=s.received_amount,
            forfeited_amount=s.forfeited_amount,
            refund_amount=s.refund_amount,
            refunded_amount=await self.repo.refunded_total(org, s.id),
            reason=s.reason,
            decided_at=s.decided_at,
        )

    async def create_settlement(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        booking_id: uuid.UUID,
        data: SettlementCreate,
        client: ClientInfo,
    ) -> SettlementOut:
        """Record what happens to the money received on a booking that is cancelled: how much is
        kept
        and how much is refunded. Open invoices with nothing received are voided. Refunds are
        expenses
        linked to this settlement."""
        await self.project(auth, project_id)
        org = auth.organization.id
        booking = await self.repo.booking(org, project_id, booking_id)
        if booking is None:
            raise NotFoundError("Booking not found.")
        if booking.status != "cancelled":
            raise ConflictError("Cancel the booking first. Only a cancelled booking is settled.")
        if await self.repo.settlement(org, booking_id) is not None:
            raise ConflictError("This booking already has a settlement.")
        received = await self.repo.recorded_total(org, booking_id)
        if data.forfeited_amount > received:
            raise UnprocessableError(
                "The forfeited amount cannot be more than the amount received."
            )
        settlement = await self.guarded(
            lambda: self.repo.add(
                CancellationSettlement(
                    organization_id=org,
                    project_id=project_id,
                    booking_id=booking_id,
                    received_amount=received,
                    forfeited_amount=data.forfeited_amount,
                    reason=data.reason,
                    decided_by=auth.user.id,
                )
            )
        )
        for invoice in await self.repo.open_invoices(org, booking_id):
            if invoice.received_amount == 0:
                await self.guarded(
                    lambda invoice=invoice: self.repo.void_invoice(
                        invoice.id, auth.user.id, "Booking cancelled"
                    )
                )
        await self.audit(
            auth,
            client,
            "Recorded cancellation settlement",
            f"booking {booking.booking_number}: received {received}, "
            f"forfeited {data.forfeited_amount}",
            target_type="booking",
            target_id=booking_id,
        )
        await self.commit()
        await self.session.refresh(settlement)
        return await self._settlement_out(org, settlement)

    async def settlement_for(
        self, auth: AuthContext, project_id: uuid.UUID, booking_id: uuid.UUID
    ) -> SettlementOut:
        await self.project(auth, project_id)
        settlement = await self.repo.settlement(auth.organization.id, booking_id)
        if settlement is None:
            raise NotFoundError("This booking has no settlement.")
        return await self._settlement_out(auth.organization.id, settlement)


__all__ = ["BillingService", "check_key"]
