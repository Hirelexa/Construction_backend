"""Tenant-scoped queries for trades, workers, work orders, rates and allocations (never commits)."""

import uuid
from collections.abc import Sequence
from datetime import date
from typing import Any

from sqlalchemy import ColumnElement, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.hrms.labour_safety_models import LabourContractor
from app.modules.hrms.workforce_models import (
    ContractorWorker,
    ContractorWorkerDocument,
    ContractorWorkOrder,
    HrmsCounter,
    Trade,
    WorkerAllocation,
    WorkOrderRate,
)


class WorkforceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, row: Any) -> Any:
        self.session.add(row)
        await self.session.flush()
        return row

    async def get[T](
        self, model: type[T], organization_id: uuid.UUID, row_id: uuid.UUID
    ) -> T | None:
        statement: Any = select(model).where(
            model.id == row_id,  # type: ignore[attr-defined]
            model.organization_id == organization_id,  # type: ignore[attr-defined]
        )
        row: T | None = await self.session.scalar(statement)
        return row

    async def page[T](
        self,
        model: type[T],
        filters: Sequence[ColumnElement[bool]],
        order_by: Sequence[Any],
        limit: int,
        offset: int,
    ) -> tuple[Sequence[T], int]:
        total = (
            await self.session.scalar(select(func.count()).select_from(model).where(*filters)) or 0
        )
        rows = await self.session.scalars(
            select(model).where(*filters).order_by(*order_by).limit(limit).offset(offset)
        )
        return rows.all(), total

    async def contractor_users(
        self, organization_id: uuid.UUID, contractor_id: uuid.UUID
    ) -> list[dict[str, Any]]:
        rows = await self.session.execute(
            text(
                "SELECT cu.account_id, u.name, u.email, cu.role, cu.status "
                "FROM contractor_users cu JOIN users u "
                "ON u.account_id = cu.account_id AND u.organization_id = cu.organization_id "
                "WHERE cu.organization_id = :org AND cu.contractor_id = :contractor "
                "ORDER BY u.name"
            ),
            {"org": organization_id, "contractor": contractor_id},
        )
        return [dict(r._mapping) for r in rows]

    async def revoke_contractor_user(
        self, organization_id: uuid.UUID, contractor_id: uuid.UUID, account_id: uuid.UUID
    ) -> bool:
        result = await self.session.execute(
            text(
                "UPDATE contractor_users SET status = 'revoked' "
                "WHERE organization_id = :org AND contractor_id = :contractor "
                "AND account_id = :account AND status = 'active' RETURNING account_id"
            ),
            {"org": organization_id, "contractor": contractor_id, "account": account_id},
        )
        return result.first() is not None

    async def next_number(self, organization_id: uuid.UUID, kind: str) -> int:
        """Atomically take the next running number for ``kind`` (no gaps under concurrency)."""
        statement = (
            insert(HrmsCounter)
            .values(organization_id=organization_id, kind=kind, last_number=1)
            .on_conflict_do_update(
                index_elements=[HrmsCounter.organization_id, HrmsCounter.kind],
                set_={"last_number": HrmsCounter.last_number + 1},
            )
            .returning(HrmsCounter.last_number)
        )
        return int(await self.session.scalar(statement) or 1)

    async def contractor(
        self, organization_id: uuid.UUID, contractor_id: uuid.UUID
    ) -> LabourContractor | None:
        return await self.get(LabourContractor, organization_id, contractor_id)

    async def active_allocation_count(
        self, organization_id: uuid.UUID, work_order_id: uuid.UUID
    ) -> int:
        return (
            await self.session.scalar(
                select(func.count())
                .select_from(WorkerAllocation)
                .where(
                    WorkerAllocation.organization_id == organization_id,
                    WorkerAllocation.work_order_id == work_order_id,
                    WorkerAllocation.status == "active",
                )
            )
            or 0
        )

    async def allocation_counts(
        self, organization_id: uuid.UUID, work_order_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, int]:
        if not work_order_ids:
            return {}
        rows = await self.session.execute(
            select(WorkerAllocation.work_order_id, func.count())
            .where(
                WorkerAllocation.organization_id == organization_id,
                WorkerAllocation.work_order_id.in_(work_order_ids),
                WorkerAllocation.status == "active",
            )
            .group_by(WorkerAllocation.work_order_id)
        )
        return {work_order_id: count for work_order_id, count in rows}

    async def rate_on(
        self,
        organization_id: uuid.UUID,
        work_order_id: uuid.UUID,
        trade_id: uuid.UUID,
        skill_level: str,
        on: date,
    ) -> WorkOrderRate | None:
        """The rate in force on ``on``: the worker's skill level first, else the trade default."""
        rows = await self.session.scalars(
            select(WorkOrderRate)
            .where(
                WorkOrderRate.organization_id == organization_id,
                WorkOrderRate.work_order_id == work_order_id,
                WorkOrderRate.trade_id == trade_id,
                WorkOrderRate.skill_level.in_((skill_level, "")),
                WorkOrderRate.effective_from <= on,
                (WorkOrderRate.effective_to.is_(None)) | (WorkOrderRate.effective_to >= on),
            )
            .order_by(WorkOrderRate.skill_level.desc())
        )
        return rows.first()

    async def allocation_on(
        self, organization_id: uuid.UUID, worker_id: uuid.UUID, on: date
    ) -> WorkerAllocation | None:
        return await self.session.scalar(
            select(WorkerAllocation).where(
                WorkerAllocation.organization_id == organization_id,
                WorkerAllocation.worker_id == worker_id,
                WorkerAllocation.status == "active",
                WorkerAllocation.start_date <= on,
                (WorkerAllocation.end_date.is_(None)) | (WorkerAllocation.end_date >= on),
            )
        )

    async def worker_by_id_hash(
        self, organization_id: uuid.UUID, digest: str
    ) -> ContractorWorker | None:
        return await self.session.scalar(
            select(ContractorWorker).where(
                ContractorWorker.organization_id == organization_id,
                ContractorWorker.id_hash == digest,
            )
        )

    async def active_allocations_of(
        self, organization_id: uuid.UUID, worker_id: uuid.UUID
    ) -> Sequence[WorkerAllocation]:
        rows = await self.session.scalars(
            select(WorkerAllocation).where(
                WorkerAllocation.organization_id == organization_id,
                WorkerAllocation.worker_id == worker_id,
                WorkerAllocation.status == "active",
            )
        )
        return rows.all()

    async def documents_of(
        self, organization_id: uuid.UUID, worker_ids: Sequence[uuid.UUID]
    ) -> Sequence[ContractorWorkerDocument]:
        if not worker_ids:
            return []
        rows = await self.session.scalars(
            select(ContractorWorkerDocument)
            .where(
                ContractorWorkerDocument.organization_id == organization_id,
                ContractorWorkerDocument.worker_id.in_(worker_ids),
            )
            .order_by(ContractorWorkerDocument.created_at)
        )
        return rows.all()

    async def worker_by_mobile(
        self, organization_id: uuid.UUID, mobile: str
    ) -> ContractorWorker | None:
        return await self.session.scalar(
            select(ContractorWorker).where(
                ContractorWorker.organization_id == organization_id,
                ContractorWorker.mobile == mobile,
            )
        )


__all__ = ["ContractorWorkOrder", "Trade", "WorkforceRepository"]
