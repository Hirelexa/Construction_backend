"""Tenant-scoped queries for wage registers, invoices, payments and labour cost (never commits)."""

import uuid
from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from sqlalchemy import ColumnElement, and_, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.hrms.billing_models import (
    ContractorInvoice,
    ContractorInvoiceMusterRoll,
    ContractorPayment,
    WageRegister,
    WageRegisterLine,
)
from app.modules.hrms.labour_safety_models import MusterRoll
from app.modules.hrms.site_models import MusterRollLine
from app.modules.hrms.workforce_models import ContractorWorker


class BillingRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # ---- muster rolls --------------------------------------------------------------------------

    async def locked_rolls(
        self,
        org: uuid.UUID,
        *,
        contractor_id: uuid.UUID,
        project_id: uuid.UUID | None = None,
        start: date,
        end: date,
    ) -> Sequence[MusterRoll]:
        filters = [
            MusterRoll.organization_id == org,
            MusterRoll.source == "generated",
            MusterRoll.status == "locked",
            MusterRoll.contractor_id == contractor_id,
            MusterRoll.work_date >= start,
            MusterRoll.work_date <= end,
        ]
        if project_id is not None:
            filters.append(MusterRoll.project_id == project_id)
        rows = await self.session.scalars(
            select(MusterRoll).where(*filters).order_by(MusterRoll.work_date)
        )
        return rows.all()

    async def rolls_by_ids(self, org: uuid.UUID, ids: Sequence[uuid.UUID]) -> Sequence[MusterRoll]:
        rows = await self.session.scalars(
            select(MusterRoll).where(
                MusterRoll.organization_id == org,
                MusterRoll.id.in_(ids),
                MusterRoll.source == "generated",
            )
        )
        return rows.all()

    async def lines_of_rolls(
        self, org: uuid.UUID, roll_ids: Sequence[uuid.UUID]
    ) -> Sequence[MusterRollLine]:
        if not roll_ids:
            return []
        rows = await self.session.scalars(
            select(MusterRollLine).where(
                MusterRollLine.organization_id == org,
                MusterRollLine.muster_roll_id.in_(roll_ids),
            )
        )
        return rows.all()

    async def invoiced_roll_ids(
        self, org: uuid.UUID, roll_ids: Sequence[uuid.UUID]
    ) -> set[uuid.UUID]:
        rows = await self.session.scalars(
            select(ContractorInvoiceMusterRoll.muster_roll_id).where(
                ContractorInvoiceMusterRoll.organization_id == org,
                ContractorInvoiceMusterRoll.muster_roll_id.in_(roll_ids),
            )
        )
        return set(rows.all())

    # ---- wage registers ------------------------------------------------------------------------

    async def overlapping_register(
        self,
        org: uuid.UUID,
        contractor_id: uuid.UUID,
        project_id: uuid.UUID,
        start: date,
        end: date,
    ) -> WageRegister | None:
        return await self.session.scalar(
            select(WageRegister).where(
                WageRegister.organization_id == org,
                WageRegister.contractor_id == contractor_id,
                WageRegister.project_id == project_id,
                WageRegister.period_start <= end,
                WageRegister.period_end >= start,
            )
        )

    async def register_lines(
        self, org: uuid.UUID, register_id: uuid.UUID
    ) -> Sequence[tuple[WageRegisterLine, ContractorWorker]]:
        rows = await self.session.execute(
            select(WageRegisterLine, ContractorWorker)
            .join(
                ContractorWorker,
                and_(
                    ContractorWorker.id == WageRegisterLine.worker_id,
                    ContractorWorker.organization_id == WageRegisterLine.organization_id,
                ),
            )
            .where(
                WageRegisterLine.organization_id == org,
                WageRegisterLine.register_id == register_id,
            )
            .order_by(ContractorWorker.worker_code)
        )
        return [(line, worker) for line, worker in rows]

    async def register_totals(
        self, org: uuid.UUID, register_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, tuple[int, Decimal, Decimal, Decimal, Decimal]]:
        if not register_ids:
            return {}
        rows = await self.session.execute(
            select(
                WageRegisterLine.register_id,
                func.count(),
                func.coalesce(func.sum(WageRegisterLine.gross_wages), 0),
                func.coalesce(func.sum(WageRegisterLine.overtime_amount), 0),
                func.coalesce(func.sum(WageRegisterLine.lawful_deductions), 0),
                func.coalesce(func.sum(WageRegisterLine.net_wages), 0),
            )
            .where(
                WageRegisterLine.organization_id == org,
                WageRegisterLine.register_id.in_(register_ids),
            )
            .group_by(WageRegisterLine.register_id)
        )
        return {r[0]: (r[1], r[2], r[3], r[4], r[5]) for r in rows}

    # ---- invoices ------------------------------------------------------------------------------

    async def invoice_roll_ids(
        self, org: uuid.UUID, invoice_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, list[uuid.UUID]]:
        if not invoice_ids:
            return {}
        rows = await self.session.execute(
            select(
                ContractorInvoiceMusterRoll.invoice_id, ContractorInvoiceMusterRoll.muster_roll_id
            ).where(
                ContractorInvoiceMusterRoll.organization_id == org,
                ContractorInvoiceMusterRoll.invoice_id.in_(invoice_ids),
            )
        )
        result: dict[uuid.UUID, list[uuid.UUID]] = {}
        for invoice_id, roll_id in rows:
            result.setdefault(invoice_id, []).append(roll_id)
        return result

    async def paid_amounts(
        self, org: uuid.UUID, invoice_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, Decimal]:
        if not invoice_ids:
            return {}
        rows = await self.session.execute(
            select(ContractorPayment.invoice_id, func.sum(ContractorPayment.amount))
            .where(
                ContractorPayment.organization_id == org,
                ContractorPayment.invoice_id.in_(invoice_ids),
                ContractorPayment.status != "failed",
            )
            .group_by(ContractorPayment.invoice_id)
        )
        return {invoice_id: total for invoice_id, total in rows}

    async def release_rolls(self, org: uuid.UUID, invoice_id: uuid.UUID) -> None:
        await self.session.execute(
            delete(ContractorInvoiceMusterRoll).where(
                ContractorInvoiceMusterRoll.organization_id == org,
                ContractorInvoiceMusterRoll.invoice_id == invoice_id,
            )
        )

    async def invoice_filters(
        self,
        org: uuid.UUID,
        *,
        contractors: set[uuid.UUID] | None,
        work_order_ids: Sequence[uuid.UUID] | None,
        status: str | None,
    ) -> list[ColumnElement[bool]]:
        filters = [ContractorInvoice.organization_id == org]
        if contractors is not None:
            filters.append(ContractorInvoice.contractor_id.in_(contractors))
        if work_order_ids is not None:
            filters.append(ContractorInvoice.work_order_id.in_(work_order_ids))
        if status:
            filters.append(ContractorInvoice.status == status)
        return filters

    # ---- reconciliation ------------------------------------------------------------------------

    async def uninvoiced_locked_rolls(self, org: uuid.UUID, limit: int) -> Sequence[MusterRoll]:
        invoiced = select(ContractorInvoiceMusterRoll.muster_roll_id).where(
            ContractorInvoiceMusterRoll.organization_id == org
        )
        rows = await self.session.scalars(
            select(MusterRoll)
            .where(
                MusterRoll.organization_id == org,
                MusterRoll.source == "generated",
                MusterRoll.status == "locked",
                MusterRoll.id.not_in(invoiced),
            )
            .order_by(MusterRoll.work_date)
            .limit(limit)
        )
        return rows.all()

    async def mismatched_invoices(
        self, org: uuid.UUID
    ) -> Sequence[tuple[ContractorInvoice, Decimal]]:
        rows = await self.session.execute(
            select(ContractorInvoice, func.coalesce(func.sum(MusterRoll.total_wage), 0))
            .join(
                ContractorInvoiceMusterRoll,
                and_(
                    ContractorInvoiceMusterRoll.invoice_id == ContractorInvoice.id,
                    ContractorInvoiceMusterRoll.organization_id
                    == ContractorInvoice.organization_id,
                ),
            )
            .join(
                MusterRoll,
                and_(
                    MusterRoll.id == ContractorInvoiceMusterRoll.muster_roll_id,
                    MusterRoll.organization_id == ContractorInvoiceMusterRoll.organization_id,
                ),
            )
            .where(
                ContractorInvoice.organization_id == org,
                ContractorInvoice.status != "rejected",
            )
            .group_by(ContractorInvoice.id)
            .having(func.coalesce(func.sum(MusterRoll.total_wage), 0) != ContractorInvoice.amount)
        )
        return [(invoice, total) for invoice, total in rows]
