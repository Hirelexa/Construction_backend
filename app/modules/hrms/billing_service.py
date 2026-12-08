"""Rules and transaction boundaries for wage registers, invoices, payments and labour cost.

A wage register and an invoice are built from **locked** muster rolls only. A muster roll can be on
one invoice at most (a unique key in the database). An invoice moves ``submitted`` ->
``manpower_verified`` -> ``records_verified`` -> ``approved`` -> ``paid``, or is ``rejected`` with a
reason, which frees its muster rolls.
"""

import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.hrms.audit import Audit
from app.modules.hrms.billing_models import (
    ContractorInvoice,
    ContractorInvoiceMusterRoll,
    ContractorPayment,
    LabourCostEntry,
    WageRegister,
    WageRegisterLine,
)
from app.modules.hrms.billing_repository import BillingRepository
from app.modules.hrms.billing_schemas import (
    InvoiceCreate,
    InvoiceMismatch,
    PaymentCreate,
    Reconciliation,
    UninvoicedRoll,
    WageRegisterCreate,
)
from app.modules.hrms.scope import SiteScope
from app.modules.hrms.workforce_models import ContractorWorkOrder
from app.modules.hrms.workforce_repository import WorkforceRepository

CENT = Decimal("0.01")
ZERO = Decimal("0")


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT)


class BillingService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = BillingRepository(session)
        self.base = WorkforceRepository(session)

    # ---- wage registers ------------------------------------------------------------------------

    async def create_register(
        self, org: uuid.UUID, data: WageRegisterCreate, audit: Audit
    ) -> WageRegister:
        if await self.base.contractor(org, data.contractor_id) is None:
            raise NotFoundError("Contractor not found.")
        if await self.repo.overlapping_register(
            org, data.contractor_id, data.project_id, data.period_start, data.period_end
        ):
            raise ConflictError("A wage register already covers part of this period.")
        rolls = await self.repo.locked_rolls(
            org,
            contractor_id=data.contractor_id,
            project_id=data.project_id,
            start=data.period_start,
            end=data.period_end,
        )
        if not rolls:
            raise UnprocessableError(
                "There are no locked muster rolls for this contractor, project and period."
            )
        lines = await self.repo.lines_of_rolls(org, [r.id for r in rolls])
        register = WageRegister(organization_id=org, **data.model_dump())
        try:
            await self.base.add(register)
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("A wage register already exists for this period.") from exc

        per_worker: dict[uuid.UUID, dict[str, Decimal | None]] = {}
        for line in sorted(lines, key=lambda x: x.worker_code):
            row = per_worker.setdefault(
                line.worker_id,
                {
                    "days": ZERO,
                    "hours": ZERO,
                    "overtime_hours": ZERO,
                    "gross": ZERO,
                    "overtime": ZERO,
                    "rate": None,
                },
            )
            row["days"] = (row["days"] or ZERO) + line.payable_days
            row["hours"] = (row["hours"] or ZERO) + line.regular_hours
            row["overtime_hours"] = (row["overtime_hours"] or ZERO) + line.overtime_hours
            row["gross"] = (row["gross"] or ZERO) + (line.regular_amount or ZERO)
            row["overtime"] = (row["overtime"] or ZERO) + (line.overtime_amount or ZERO)
            if line.daily_rate is not None:
                row["rate"] = line.daily_rate
        for worker_id, row in per_worker.items():
            gross, overtime = money(row["gross"] or ZERO), money(row["overtime"] or ZERO)
            self.session.add(
                WageRegisterLine(
                    organization_id=org,
                    register_id=register.id,
                    worker_id=worker_id,
                    approved_days=row["days"] or ZERO,
                    approved_hours=row["hours"] or ZERO,
                    overtime_hours=row["overtime_hours"] or ZERO,
                    daily_rate=row["rate"],
                    gross_wages=gross,
                    overtime_amount=overtime,
                    lawful_deductions=ZERO,
                    net_wages=gross + overtime,
                )
            )
        await audit(
            "Wage register created",
            f"{data.period_start} to {data.period_end}, {len(rolls)} muster rolls",
            register.id,
            "wage_register",
        )
        await self.session.commit()
        return register

    async def get_register(self, org: uuid.UUID, register_id: uuid.UUID) -> WageRegister:
        row = await self.base.get(WageRegister, org, register_id)
        if row is None:
            raise NotFoundError("Wage register not found.")
        return row

    async def list_registers(
        self,
        org: uuid.UUID,
        *,
        contractor_id: uuid.UUID | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[WageRegister], int]:
        filters = [WageRegister.organization_id == org]
        if contractor_id:
            filters.append(WageRegister.contractor_id == contractor_id)
        if status:
            filters.append(WageRegister.status == status)
        return await self.base.page(
            WageRegister, filters, [WageRegister.period_start.desc()], limit, offset
        )

    async def update_line(
        self,
        org: uuid.UUID,
        register_id: uuid.UUID,
        line_id: uuid.UUID,
        deductions: Decimal,
        reason: str,
        audit: Audit,
    ) -> WageRegisterLine:
        register = await self.get_register(org, register_id)
        if register.status != "draft":
            raise ConflictError("An approved wage register can no longer be changed.")
        line = await self.base.get(WageRegisterLine, org, line_id)
        if line is None or line.register_id != register.id:
            raise NotFoundError("Wage register line not found.")
        gross_total = line.gross_wages + line.overtime_amount
        if deductions > gross_total:
            raise UnprocessableError("Deductions cannot be more than the gross wages.")
        line.lawful_deductions = money(deductions)
        line.net_wages = money(gross_total - deductions)
        await audit("Wage deduction changed", f"{deductions}: {reason}", line.id, "wage_line")
        await self.session.commit()
        return line

    async def approve_register(
        self, org: uuid.UUID, register_id: uuid.UUID, account_id: uuid.UUID, audit: Audit
    ) -> WageRegister:
        register = await self.get_register(org, register_id)
        if register.status != "draft":
            raise ConflictError("Only a draft wage register can be approved.")
        register.status = "approved"
        register.approved_by = account_id
        register.approved_at = datetime.now(UTC)
        await audit(
            "Wage register approved", str(register.period_end), register.id, "wage_register"
        )
        await self.session.commit()
        return register

    # ---- invoices ------------------------------------------------------------------------------

    async def create_invoice(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        data: InvoiceCreate,
        contractors: set[uuid.UUID] | None,
        audit: Audit,
    ) -> ContractorInvoice:
        work_order = await self.base.get(ContractorWorkOrder, org, data.work_order_id)
        if work_order is None or (
            contractors is not None and work_order.contractor_id not in contractors
        ):
            raise NotFoundError("Work order not found.")
        rolls = await self.repo.rolls_by_ids(org, data.muster_roll_ids)
        if len(rolls) != len(data.muster_roll_ids):
            raise NotFoundError("A muster roll was not found.")
        for roll in rolls:
            if roll.work_order_id != work_order.id:
                raise UnprocessableError(
                    "Every muster roll must belong to the invoice's work order."
                )
            if roll.status != "locked":
                raise UnprocessableError("Only locked muster rolls can be invoiced.")
        if await self.repo.invoiced_roll_ids(org, [r.id for r in rolls]):
            raise ConflictError("A muster roll is already on another invoice.")

        amount = money(sum((r.total_wage for r in rolls), ZERO))
        if data.declared_amount is not None and money(data.declared_amount) != amount:
            raise UnprocessableError(
                f"The amount does not match the muster rolls (they total {amount})."
            )
        net = money(amount + data.tax - data.retention - data.deductions)
        if net < 0:
            raise UnprocessableError("Retention and deductions are more than the invoice amount.")
        invoice = ContractorInvoice(
            organization_id=org,
            invoice_no=data.invoice_no,
            contractor_id=work_order.contractor_id,
            work_order_id=work_order.id,
            period_start=min(r.work_date for r in rolls),
            period_end=max(r.work_date for r in rolls),
            amount=amount,
            tax=data.tax,
            retention=data.retention,
            deductions=data.deductions,
            net_amount=net,
            status="submitted",
            submitted_by_account=account_id,
            documents=list(data.documents),
        )
        try:
            await self.base.add(invoice)
            for roll in rolls:
                self.session.add(
                    ContractorInvoiceMusterRoll(
                        organization_id=org, invoice_id=invoice.id, muster_roll_id=roll.id
                    )
                )
            await audit("Invoice submitted", f"{invoice.invoice_no} {net}", invoice.id, "invoice")
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(
                "This invoice number is already used, or a muster roll is already invoiced."
            ) from exc
        return invoice

    async def get_invoice(
        self,
        org: uuid.UUID,
        invoice_id: uuid.UUID,
        contractors: set[uuid.UUID] | None,
        site: SiteScope,
    ) -> ContractorInvoice:
        row = await self.base.get(ContractorInvoice, org, invoice_id)
        if row is None or (contractors is not None and row.contractor_id not in contractors):
            raise NotFoundError("Invoice not found.")
        work_order = await self.base.get(ContractorWorkOrder, org, row.work_order_id)
        if work_order is None or not site.allows(work_order.project_id):
            raise NotFoundError("Invoice not found.")
        return row

    async def list_invoices(
        self,
        org: uuid.UUID,
        *,
        contractors: set[uuid.UUID] | None,
        site: SiteScope,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[ContractorInvoice], int]:
        work_order_ids = None
        if (projects := site.project_ids()) is not None:
            rows = await self.session.scalars(
                select(ContractorWorkOrder.id).where(
                    ContractorWorkOrder.organization_id == org,
                    ContractorWorkOrder.project_id.in_(projects),
                )
            )
            work_order_ids = rows.all()
        filters = await self.repo.invoice_filters(
            org, contractors=contractors, work_order_ids=work_order_ids, status=status
        )
        return await self.base.page(
            ContractorInvoice, filters, [ContractorInvoice.created_at.desc()], limit, offset
        )

    async def invoice_extras(
        self, org: uuid.UUID, invoices: Sequence[ContractorInvoice]
    ) -> tuple[dict[uuid.UUID, list[uuid.UUID]], dict[uuid.UUID, Decimal]]:
        ids = [i.id for i in invoices]
        return await self.repo.invoice_roll_ids(org, ids), await self.repo.paid_amounts(org, ids)

    async def _advance(
        self,
        invoice: ContractorInvoice,
        *,
        allowed_from: tuple[str, ...],
        to_status: str,
        message: str,
    ) -> None:
        if invoice.status not in allowed_from:
            raise ConflictError(message)
        invoice.status = to_status

    async def verify_manpower(
        self,
        org: uuid.UUID,
        invoice_id: uuid.UUID,
        account_id: uuid.UUID,
        site: SiteScope,
        audit: Audit,
    ) -> ContractorInvoice:
        invoice = await self.get_invoice(org, invoice_id, None, site)
        await self._advance(
            invoice,
            allowed_from=("submitted",),
            to_status="manpower_verified",
            message="Only a submitted invoice can have its manpower verified.",
        )
        invoice.verified_manpower_by = account_id
        invoice.verified_manpower_at = datetime.now(UTC)
        await audit("Invoice manpower verified", invoice.invoice_no, invoice.id, "invoice")
        await self.session.commit()
        return invoice

    async def verify_records(
        self, org: uuid.UUID, invoice_id: uuid.UUID, account_id: uuid.UUID, audit: Audit
    ) -> ContractorInvoice:
        invoice = await self.get_invoice(org, invoice_id, None, SiteScope(None))
        await self._advance(
            invoice,
            allowed_from=("manpower_verified",),
            to_status="records_verified",
            message="Manpower must be verified first.",
        )
        invoice.verified_records_by = account_id
        invoice.verified_records_at = datetime.now(UTC)
        await audit("Invoice records verified", invoice.invoice_no, invoice.id, "invoice")
        await self.session.commit()
        return invoice

    async def approve_invoice(
        self, org: uuid.UUID, invoice_id: uuid.UUID, audit: Audit
    ) -> ContractorInvoice:
        invoice = await self.get_invoice(org, invoice_id, None, SiteScope(None))
        await self._advance(
            invoice,
            allowed_from=("records_verified",),
            to_status="approved",
            message="Records must be verified first.",
        )
        await audit("Invoice approved", invoice.invoice_no, invoice.id, "invoice")
        await self.session.commit()
        return invoice

    async def reject_invoice(
        self,
        org: uuid.UUID,
        invoice_id: uuid.UUID,
        reason: str,
        site: SiteScope,
        audit: Audit,
    ) -> ContractorInvoice:
        invoice = await self.get_invoice(org, invoice_id, None, site)
        await self._advance(
            invoice,
            allowed_from=("submitted", "manpower_verified", "records_verified"),
            to_status="rejected",
            message="Only an invoice that is not yet approved can be rejected.",
        )
        invoice.decision_note = reason
        await self.repo.release_rolls(org, invoice.id)
        await audit("Invoice rejected", f"{invoice.invoice_no}: {reason}", invoice.id, "invoice")
        await self.session.commit()
        return invoice

    # ---- payments ------------------------------------------------------------------------------

    async def add_payment(
        self,
        org: uuid.UUID,
        invoice_id: uuid.UUID,
        account_id: uuid.UUID,
        data: PaymentCreate,
        audit: Audit,
    ) -> tuple[ContractorPayment, ContractorInvoice]:
        invoice = await self.get_invoice(org, invoice_id, None, SiteScope(None))
        if invoice.status != "approved":
            raise ConflictError("Payments can be recorded only for an approved invoice.")
        paid = (await self.repo.paid_amounts(org, [invoice.id])).get(invoice.id, ZERO)
        balance = invoice.net_amount - paid
        if data.amount > balance:
            raise UnprocessableError(f"The payment is more than the balance of {money(balance)}.")
        payment = ContractorPayment(
            organization_id=org,
            invoice_id=invoice.id,
            amount=data.amount,
            paid_on=data.paid_on,
            mode=data.mode,
            reference=data.reference,
            status="processed",
            recorded_by=account_id,
        )
        await self.base.add(payment)
        if data.amount == balance:
            invoice.status = "paid"
        await audit(
            "Payment recorded", f"{invoice.invoice_no} {data.amount}", payment.id, "payment"
        )
        await self.session.commit()
        return payment, invoice

    async def list_payments(
        self,
        org: uuid.UUID,
        *,
        invoice_id: uuid.UUID | None,
        contractors: set[uuid.UUID] | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[ContractorPayment], int]:
        filters = [ContractorPayment.organization_id == org]
        if invoice_id:
            filters.append(ContractorPayment.invoice_id == invoice_id)
        if contractors is not None:
            own = select(ContractorInvoice.id).where(
                ContractorInvoice.organization_id == org,
                ContractorInvoice.contractor_id.in_(contractors),
            )
            filters.append(ContractorPayment.invoice_id.in_(own))
        return await self.base.page(
            ContractorPayment, filters, [ContractorPayment.created_at.desc()], limit, offset
        )

    # ---- reconciliation and labour cost --------------------------------------------------------

    async def reconciliation(self, org: uuid.UUID) -> Reconciliation:
        uninvoiced = await self.repo.uninvoiced_locked_rolls(org, 200)
        mismatched = await self.repo.mismatched_invoices(org)
        return Reconciliation(
            uninvoiced_rolls=[
                UninvoicedRoll(
                    muster_roll_id=r.id,
                    contractor_id=r.contractor_id,
                    work_order_id=r.work_order_id,
                    work_date=r.work_date,
                    total_wage=r.total_wage,
                )
                for r in uninvoiced
            ],
            uninvoiced_total=money(sum((r.total_wage for r in uninvoiced), ZERO)),
            mismatched_invoices=[
                InvoiceMismatch(
                    invoice_id=i.id,
                    invoice_no=i.invoice_no,
                    invoice_amount=i.amount,
                    rolls_total=money(total),
                )
                for i, total in mismatched
            ],
        )

    async def labour_cost(
        self,
        org: uuid.UUID,
        *,
        project_id: uuid.UUID | None,
        start: date | None,
        end: date | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[LabourCostEntry], int, tuple[Decimal, Decimal, Decimal]]:
        filters = [LabourCostEntry.organization_id == org]
        if project_id:
            filters.append(LabourCostEntry.project_id == project_id)
        if start:
            filters.append(LabourCostEntry.period >= start)
        if end:
            filters.append(LabourCostEntry.period <= end)
        rows, total = await self.base.page(
            LabourCostEntry, filters, [LabourCostEntry.period.desc()], limit, offset
        )
        sums = (
            await self.session.execute(
                select(
                    func.coalesce(func.sum(LabourCostEntry.regular_wages), 0),
                    func.coalesce(func.sum(LabourCostEntry.overtime_wages), 0),
                    func.coalesce(func.sum(LabourCostEntry.total), 0),
                ).where(*filters)
            )
        ).one()
        return rows, total, (sums[0], sums[1], sums[2])
