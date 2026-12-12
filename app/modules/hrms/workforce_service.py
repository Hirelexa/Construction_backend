"""Rules and transaction boundaries for trades, workers, work orders, rates and allocations."""

import re
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, false, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.hrms.audit import Audit
from app.modules.hrms.labour_safety_models import LabourContractor, MusterRoll
from app.modules.hrms.scope import SiteScope
from app.modules.hrms.sealed import FieldVault, SealedError
from app.modules.hrms.site_models import ConstructionActivity, SiteLocation, WorkerAttendance
from app.modules.hrms.workforce_models import (
    ContractorWorker,
    ContractorWorkerDocument,
    ContractorWorkOrder,
    Trade,
    WorkerAllocation,
    WorkOrderRate,
)
from app.modules.hrms.workforce_repository import WorkforceRepository
from app.modules.hrms.workforce_schemas import (
    AllocationCreate,
    AllocationUpdate,
    DocumentCreate,
    InboxCounts,
    RateCreate,
    RateUpdate,
    TradeCreate,
    TradeUpdate,
    WorkerCreate,
    WorkerUpdate,
    WorkOrderCreate,
    WorkOrderUpdate,
)
from app.modules.projects.interface import project_exists

WORKER_TRANSITIONS: dict[str, tuple[tuple[str, ...], str, str]] = {
    # action: (allowed from, to, message)
    "block": (
        ("pending_verification", "active", "inactive"),
        "blocked",
        "This worker cannot be blocked.",
    ),
    "deactivate": (("active",), "inactive", "Only an active worker can be deactivated."),
    "reactivate": (("inactive",), "active", "Only an inactive worker can be reactivated."),
    "demobilise": (
        ("active", "inactive"),
        "demobilised",
        "Only an active or inactive worker can be demobilised.",
    ),
}
EXPIRY_WARNING_DAYS = 30


def worker_matches(search: str) -> ColumnElement[bool]:
    """A worker whose name or code contains ``search``, or whose mobile does when ``search`` looks
    like a phone number (typed with spaces or dashes is fine; a code like W-000012 is not one)."""
    like = f"%{search.strip()}%"
    matches = [ContractorWorker.full_name.ilike(like), ContractorWorker.worker_code.ilike(like)]
    digits = "".join(ch for ch in search if ch.isdigit())
    if len(digits) >= 4 and re.fullmatch(r"[\d\s+\-().]+", search.strip()):
        matches.append(ContractorWorker.mobile.like(f"%{digits}%"))
    return or_(*matches)


async def document_compliance(
    repo: WorkforceRepository, org: uuid.UUID, worker_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, str]:
    """Each worker's documents: ``missing``, ``expired``, ``pending`` (awaiting HR) or
    ``compliant``."""
    today = datetime.now(UTC).date()
    docs: dict[uuid.UUID, list[ContractorWorkerDocument]] = {}
    for doc in await repo.documents_of(org, worker_ids):
        docs.setdefault(doc.worker_id, []).append(doc)
    result: dict[uuid.UUID, str] = {}
    for worker_id in worker_ids:
        items = docs.get(worker_id, [])
        if not items:
            result[worker_id] = "missing"
        elif any(d.expiry_date is not None and d.expiry_date < today for d in items):
            result[worker_id] = "expired"
        elif any(d.verification_status != "verified" for d in items):
            result[worker_id] = "pending"
        else:
            result[worker_id] = "compliant"
    return result


class WorkforceService:
    def __init__(self, session: AsyncSession, vault: FieldVault | None = None) -> None:
        self.session = session
        self.repo = WorkforceRepository(session)
        self.vault = vault

    # ---- trades --------------------------------------------------------------------------------

    async def create_trade(self, org: uuid.UUID, data: TradeCreate, audit: Audit) -> Trade:
        row = Trade(organization_id=org, **data.model_dump())
        try:
            await self.repo.add(row)
            await audit("Trade added", row.name, row.id, "trade")
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("A trade with this code already exists.") from exc
        return row

    async def update_trade(
        self, org: uuid.UUID, trade_id: uuid.UUID, data: TradeUpdate, audit: Audit
    ) -> Trade:
        row = await self.repo.get(Trade, org, trade_id)
        if row is None:
            raise NotFoundError("Trade not found.")
        for field, value in data.model_dump(exclude_unset=True).items():
            setattr(row, field, value)
        await audit("Trade updated", row.name, row.id, "trade")
        await self.session.commit()
        return row

    async def list_trades(
        self, org: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[Sequence[Trade], int]:
        return await self.repo.page(
            Trade,
            [Trade.organization_id == org],
            [Trade.status, Trade.name],
            limit,
            offset,
        )

    async def list_contractor_options(
        self,
        org: uuid.UUID,
        *,
        contractor_ids: set[uuid.UUID] | None,
        contractor_status: str | None = None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[LabourContractor], int]:
        filters: list[ColumnElement[bool]] = [LabourContractor.organization_id == org]
        if contractor_ids is not None:
            filters.append(LabourContractor.id.in_(contractor_ids) if contractor_ids else false())
        if contractor_status is not None:
            filters.append(LabourContractor.status == contractor_status)
        return await self.repo.page(
            LabourContractor,
            filters,
            [LabourContractor.status, LabourContractor.name],
            limit,
            offset,
        )

    # ---- workers -------------------------------------------------------------------------------

    async def create_worker(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        data: WorkerCreate,
        audit: Audit,
        *,
        by_contractor: bool,
    ) -> ContractorWorker:
        if await self.repo.contractor(org, data.contractor_id) is None:
            raise NotFoundError("Contractor not found.")
        if data.trade_id is not None and await self.repo.get(Trade, org, data.trade_id) is None:
            raise NotFoundError("Trade not found.")
        if data.mobile and await self.repo.worker_by_mobile(org, data.mobile):
            raise ConflictError("A worker with this mobile number already exists.")
        fields = data.model_dump(exclude={"id_number"})
        sealed_columns: dict[str, Any] = {}
        if data.id_number is not None:
            if self.vault is None:
                raise UnprocessableError("Sealed fields are not available.")
            try:
                sealed = self.vault.seal("worker.id_number", data.id_number)
            except SealedError as exc:
                raise UnprocessableError(str(exc), details=[{"field": "id_number"}]) from exc
            if await self.repo.worker_by_id_hash(org, sealed.digest):
                raise ConflictError("A worker with this ID already exists.")
            sealed_columns = {
                "id_encrypted": sealed.encrypted,
                "id_key_id": sealed.key_id,
                "id_hash": sealed.digest,
                "id_last4": sealed.last4,
            }
        number = await self.repo.next_number(org, "worker")
        row = ContractorWorker(
            organization_id=org,
            worker_code=f"W-{number:06d}",
            initiated_by=None if by_contractor else account_id,
            submitted_by_account=account_id if by_contractor else None,
            **fields,
            **sealed_columns,
        )
        try:
            await self.repo.add(row)
            await audit("Worker registered", f"{row.worker_code} {row.full_name}", row.id, "worker")
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("This worker already exists.") from exc
        return row

    async def get_worker(self, org: uuid.UUID, worker_id: uuid.UUID) -> ContractorWorker:
        row = await self.repo.get(ContractorWorker, org, worker_id)
        if row is None:
            raise NotFoundError("Worker not found.")
        return row

    async def update_worker(
        self,
        org: uuid.UUID,
        worker_id: uuid.UUID,
        data: WorkerUpdate,
        audit: Audit,
        *,
        contractors: set[uuid.UUID] | None,
    ) -> ContractorWorker:
        row = await self.get_worker(org, worker_id)
        if contractors is not None and row.contractor_id not in contractors:
            raise NotFoundError("Worker not found.")
        if contractors is not None and row.status not in ("pending_verification", "active"):
            raise ConflictError("This worker's details can no longer be changed.")
        changes = data.model_dump(exclude_unset=True)
        if changes.get("custom_trade_name") is not None:
            row.trade_id = None
            row.custom_trade_name = " ".join(changes["custom_trade_name"].split())
            changes.pop("trade_id", None)
            changes.pop("custom_trade_name")
        elif "trade_id" in changes:
            trade_id = changes.pop("trade_id")
            if trade_id is None or await self.repo.get(Trade, org, trade_id) is None:
                raise NotFoundError("Trade not found.")
            row.trade_id = trade_id
            row.custom_trade_name = None
            changes.pop("custom_trade_name", None)
        if (
            changes.get("mobile")
            and changes["mobile"] != row.mobile
            and await self.repo.worker_by_mobile(org, changes["mobile"])
        ):
            raise ConflictError("A worker with this mobile number already exists.")
        for field, value in changes.items():
            setattr(row, field, value)
        await audit("Worker updated", row.worker_code, row.id, "worker")
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("This worker already exists.") from exc
        return row

    async def worker_transition(
        self,
        org: uuid.UUID,
        worker_id: uuid.UUID,
        action: str,
        reason: str,
        audit: Audit,
    ) -> ContractorWorker:
        allowed_from, to_status, message = WORKER_TRANSITIONS[action]
        row = await self.get_worker(org, worker_id)
        if row.status not in allowed_from:
            raise ConflictError(message)
        row.status = to_status
        if action in ("block", "demobilise"):
            today = datetime.now(UTC).date()
            for allocation in await self.repo.active_allocations_of(org, row.id):
                allocation.status = "ended"
                allocation.end_date = max(today, allocation.start_date)
        await audit(f"Worker {to_status}", f"{row.worker_code}: {reason}", row.id, "worker")
        await self.session.commit()
        return row

    async def compliance(
        self, org: uuid.UUID, worker_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, str]:
        """``missing``, ``expired``, ``pending`` (awaiting HR) or ``compliant``."""
        return await document_compliance(self.repo, org, worker_ids)

    async def add_document(
        self,
        org: uuid.UUID,
        worker_id: uuid.UUID,
        data: DocumentCreate,
        audit: Audit,
        *,
        contractors: set[uuid.UUID] | None,
    ) -> ContractorWorkerDocument:
        worker = await self.get_worker(org, worker_id)
        if contractors is not None and worker.contractor_id not in contractors:
            raise NotFoundError("Worker not found.")
        row = ContractorWorkerDocument(
            organization_id=org, worker_id=worker.id, **data.model_dump()
        )
        await self.repo.add(row)
        await audit(
            "Worker document added",
            f"{worker.worker_code} {data.document_type}",
            row.id,
            "worker_document",
        )
        await self.session.commit()
        return row

    async def list_documents(
        self, org: uuid.UUID, worker_id: uuid.UUID, *, contractors: set[uuid.UUID] | None
    ) -> Sequence[ContractorWorkerDocument]:
        worker = await self.get_worker(org, worker_id)
        if contractors is not None and worker.contractor_id not in contractors:
            raise NotFoundError("Worker not found.")
        return await self.repo.documents_of(org, [worker.id])

    async def decide_document(
        self,
        org: uuid.UUID,
        worker_id: uuid.UUID,
        document_id: uuid.UUID,
        account_id: uuid.UUID,
        *,
        approve: bool,
        audit: Audit,
    ) -> ContractorWorkerDocument:
        doc = await self.repo.get(ContractorWorkerDocument, org, document_id)
        if doc is None or doc.worker_id != worker_id:
            raise NotFoundError("Document not found.")
        if doc.verification_status != "pending":
            raise ConflictError("This document has already been decided.")
        doc.verification_status = "verified" if approve else "rejected"
        doc.verified_by = account_id
        doc.verified_at = datetime.now(UTC)
        await audit(
            "Worker document verified" if approve else "Worker document rejected",
            doc.document_type,
            doc.id,
            "worker_document",
        )
        await self.session.commit()
        return doc

    async def list_workers(
        self,
        org: uuid.UUID,
        *,
        contractor_id: uuid.UUID | None,
        contractor_ids: set[uuid.UUID] | None = None,
        status: str | None,
        search: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[ContractorWorker], int]:
        filters = [ContractorWorker.organization_id == org]
        if contractor_ids is not None:
            filters.append(ContractorWorker.contractor_id.in_(contractor_ids))
        if contractor_id:
            filters.append(ContractorWorker.contractor_id == contractor_id)
        if status:
            filters.append(ContractorWorker.status == status)
        if search and search.strip():
            filters.append(worker_matches(search))
        return await self.repo.page(
            ContractorWorker, filters, [ContractorWorker.worker_code.desc()], limit, offset
        )

    async def decide_worker(
        self,
        org: uuid.UUID,
        worker_id: uuid.UUID,
        account_id: uuid.UUID,
        audit: Audit,
        *,
        approve: bool,
    ) -> ContractorWorker:
        row = await self.get_worker(org, worker_id)
        if row.status != "pending_verification":
            raise ConflictError("Only a worker pending verification can be verified or rejected.")
        proposed_trade = row.custom_trade_name
        if approve and row.trade_id is None:
            if proposed_trade is None:
                raise ConflictError("A trade must be assigned before the worker can be verified.")
            row.trade_id = (await self._approve_custom_trade(org, proposed_trade)).id
            row.custom_trade_name = None
        row.status = "active" if approve else "blocked"
        row.verified_by = account_id
        row.verified_at = datetime.now(UTC)
        await audit(
            "Worker verified" if approve else "Worker rejected",
            (
                f"{row.worker_code}; approved custom trade: {proposed_trade}"
                if approve and proposed_trade
                else row.worker_code
            ),
            row.id,
            "worker",
        )
        await self.session.commit()
        return row

    async def _approve_custom_trade(self, org: uuid.UUID, name: str) -> Trade:
        normalized_name = " ".join(name.split())
        trade = await self.session.scalar(
            select(Trade).where(
                Trade.organization_id == org,
                func.lower(func.trim(Trade.name)) == normalized_name.casefold(),
                Trade.status == "active",
            )
        )
        if trade is not None:
            return trade
        trade = await self.session.scalar(
            select(Trade).where(
                Trade.organization_id == org,
                func.lower(func.trim(Trade.name)) == normalized_name.casefold(),
            )
        )
        if trade is not None:
            trade.status = "active"
            return trade
        trade = Trade(
            organization_id=org,
            code=f"CUSTOM-{uuid.uuid4().hex[:12].upper()}",
            name=normalized_name,
        )
        self.session.add(trade)
        await self.session.flush()
        return trade

    # ---- work orders and rates -----------------------------------------------------------------

    async def create_work_order(
        self, org: uuid.UUID, data: WorkOrderCreate, audit: Audit
    ) -> ContractorWorkOrder:
        if not await project_exists(self.session, org, data.project_id):
            raise NotFoundError("Project not found.")
        if await self.repo.contractor(org, data.contractor_id) is None:
            raise NotFoundError("Contractor not found.")
        row = ContractorWorkOrder(organization_id=org, **data.model_dump())
        try:
            await self.repo.add(row)
            await audit("Work order created", row.work_order_no, row.id, "work_order")
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("A work order with this number already exists.") from exc
        return row

    async def get_work_order(self, org: uuid.UUID, work_order_id: uuid.UUID) -> ContractorWorkOrder:
        row = await self.repo.get(ContractorWorkOrder, org, work_order_id)
        if row is None:
            raise NotFoundError("Work order not found.")
        return row

    async def list_work_orders(
        self,
        org: uuid.UUID,
        *,
        contractor_id: uuid.UUID | None,
        project_ids: set[uuid.UUID] | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[ContractorWorkOrder], dict[uuid.UUID, int], int]:
        filters = [ContractorWorkOrder.organization_id == org]
        if contractor_id:
            filters.append(ContractorWorkOrder.contractor_id == contractor_id)
        if project_ids is not None:
            filters.append(ContractorWorkOrder.project_id.in_(project_ids))
        if status:
            filters.append(ContractorWorkOrder.status == status)
        rows, total = await self.repo.page(
            ContractorWorkOrder, filters, [ContractorWorkOrder.work_order_no], limit, offset
        )
        counts = await self.repo.allocation_counts(org, [r.id for r in rows])
        return rows, counts, total

    async def update_work_order(
        self, org: uuid.UUID, work_order_id: uuid.UUID, data: WorkOrderUpdate, audit: Audit
    ) -> ContractorWorkOrder:
        row = await self.get_work_order(org, work_order_id)
        if row.status == "closed":
            raise ConflictError("A closed work order cannot be changed.")
        changes = data.model_dump(exclude_unset=True)
        if (
            "end_date" in changes
            and changes["end_date"] is not None
            and changes["end_date"] < row.start_date
        ):
            raise UnprocessableError("The end date cannot be before the start date.")
        manpower = changes.get("authorised_manpower")
        if (
            manpower is not None
            and manpower
            and manpower < await self.repo.active_allocation_count(org, row.id)
        ):
            raise UnprocessableError("Authorised manpower is below the workers already allocated.")
        for field, value in changes.items():
            setattr(row, field, value)
        await audit("Work order updated", row.work_order_no, row.id, "work_order")
        await self.session.commit()
        return row

    async def activate_work_order(
        self, org: uuid.UUID, work_order_id: uuid.UUID, audit: Audit
    ) -> ContractorWorkOrder:
        row = await self.get_work_order(org, work_order_id)
        if row.status != "draft":
            raise ConflictError("Only a draft work order can be activated.")
        row.status = "active"
        await audit("Work order activated", row.work_order_no, row.id, "work_order")
        await self.session.commit()
        return row

    async def close_work_order(
        self, org: uuid.UUID, work_order_id: uuid.UUID, audit: Audit
    ) -> ContractorWorkOrder:
        row = await self.get_work_order(org, work_order_id)
        if row.status != "active":
            raise ConflictError("Only an active work order can be closed.")
        if await self.repo.active_allocation_count(org, row.id):
            raise ConflictError("End the active allocations before closing this work order.")
        row.status = "closed"
        await audit("Work order closed", row.work_order_no, row.id, "work_order")
        await self.session.commit()
        return row

    async def add_rate(
        self, org: uuid.UUID, work_order_id: uuid.UUID, data: RateCreate, audit: Audit
    ) -> WorkOrderRate:
        await self.get_work_order(org, work_order_id)
        if await self.repo.get(Trade, org, data.trade_id) is None:
            raise NotFoundError("Trade not found.")
        row = WorkOrderRate(organization_id=org, work_order_id=work_order_id, **data.model_dump())
        try:
            await self.repo.add(row)
            await audit(
                "Wage rate added",
                f"{data.daily_rate} / OT {data.overtime_rate} from {data.effective_from}",
                work_order_id,
                "work_order",
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(
                "A rate for this trade and skill level already covers part of this period."
            ) from exc
        return row

    async def update_rate(
        self,
        org: uuid.UUID,
        work_order_id: uuid.UUID,
        rate_id: uuid.UUID,
        data: RateUpdate,
        audit: Audit,
    ) -> WorkOrderRate:
        await self.get_work_order(org, work_order_id)
        row = await self.repo.get(WorkOrderRate, org, rate_id)
        if row is None or row.work_order_id != work_order_id:
            raise NotFoundError("Rate not found.")
        changes = data.model_dump(exclude_unset=True)
        end = changes.get("effective_to", row.effective_to)
        if end is not None and end < row.effective_from:
            raise UnprocessableError("effective_to cannot be before effective_from.")
        for field, value in changes.items():
            setattr(row, field, value)
        try:
            await audit("Wage rate changed", str(changes), work_order_id, "work_order")
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(
                "A rate for this trade and skill level already covers part of this period."
            ) from exc
        return row

    async def list_rates(
        self, org: uuid.UUID, work_order_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[Sequence[WorkOrderRate], int]:
        await self.get_work_order(org, work_order_id)
        return await self.repo.page(
            WorkOrderRate,
            [WorkOrderRate.organization_id == org, WorkOrderRate.work_order_id == work_order_id],
            [WorkOrderRate.effective_from.desc()],
            limit,
            offset,
        )

    # ---- allocations ---------------------------------------------------------------------------

    async def allocate(
        self,
        org: uuid.UUID,
        data: AllocationCreate,
        audit: Audit,
        *,
        can_override: bool = False,
    ) -> tuple[WorkerAllocation, ContractorWorkOrder]:
        worker = await self.get_worker(org, data.worker_id)
        work_order = await self.get_work_order(org, data.work_order_id)
        if worker.status != "active":
            raise UnprocessableError("Only a verified, active worker can be allocated.")
        if work_order.status != "active":
            raise UnprocessableError("Workers can be allocated only to an active work order.")
        if worker.contractor_id != work_order.contractor_id:
            raise UnprocessableError("The worker does not belong to this work order's contractor.")
        if data.start_date < work_order.start_date or (
            work_order.end_date is not None and data.start_date > work_order.end_date
        ):
            raise UnprocessableError("The allocation starts outside the work order's dates.")
        await self._validate_allocation_defaults(
            org,
            project_id=work_order.project_id,
            work_site_id=data.work_site_id,
            activity_id=data.default_activity_id,
            location_id=data.default_location_id,
        )
        overridden = False
        if work_order.authorised_manpower and (
            await self.repo.active_allocation_count(org, work_order.id)
            >= work_order.authorised_manpower
        ):
            if not (can_override and data.override_reason):
                raise UnprocessableError(
                    "The work order's authorised manpower is already allocated."
                )
            overridden = True
        row = WorkerAllocation(
            organization_id=org,
            project_id=work_order.project_id,
            **data.model_dump(exclude={"override_reason"}),
        )
        try:
            await self.repo.add(row)
            await audit(
                "Worker allocated beyond authorised manpower" if overridden else "Worker allocated",
                f"{worker.worker_code} to {work_order.work_order_no}"
                + (f": {data.override_reason}" if overridden else ""),
                row.id,
                "allocation",
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(
                "This worker is already allocated for part of this period."
            ) from exc
        return row, work_order

    async def end_allocation(
        self,
        org: uuid.UUID,
        allocation_id: uuid.UUID,
        end_date: date,
        audit: Audit,
        *,
        scope: SiteScope,
    ) -> WorkerAllocation:
        row = await self.repo.get(WorkerAllocation, org, allocation_id)
        if row is None or not scope.allows(row.project_id):
            raise NotFoundError("Allocation not found.")
        if row.status != "active":
            raise ConflictError("This allocation has already ended.")
        if end_date < row.start_date:
            raise UnprocessableError("The end date cannot be before the start date.")
        row.end_date = end_date
        row.status = "ended"
        await audit("Allocation ended", str(end_date), row.id, "allocation")
        await self.session.commit()
        return row

    async def _validate_allocation_defaults(
        self,
        org: uuid.UUID,
        *,
        project_id: uuid.UUID,
        work_site_id: uuid.UUID | None,
        activity_id: uuid.UUID | None,
        location_id: uuid.UUID | None,
    ) -> None:
        if activity_id is not None:
            activity = await self.session.scalar(
                select(ConstructionActivity).where(
                    ConstructionActivity.id == activity_id,
                    ConstructionActivity.organization_id == org,
                    ConstructionActivity.project_id == project_id,
                    ConstructionActivity.status == "active",
                )
            )
            if activity is None:
                raise UnprocessableError(
                    "The selected activity is not active for this work order's project."
                )
        if location_id is not None:
            location = await self.session.scalar(
                select(SiteLocation).where(
                    SiteLocation.id == location_id,
                    SiteLocation.organization_id == org,
                )
            )
            if location is None or (
                work_site_id is not None and location.work_site_id != work_site_id
            ):
                raise UnprocessableError(
                    "The selected location does not belong to the deployment's work site."
                )

    async def update_allocation_defaults(
        self,
        org: uuid.UUID,
        allocation_id: uuid.UUID,
        data: AllocationUpdate,
        audit: Audit,
        *,
        scope: SiteScope,
    ) -> WorkerAllocation:
        row = await self.repo.get(WorkerAllocation, org, allocation_id)
        if row is None or not scope.allows(row.project_id, row.work_site_id):
            raise NotFoundError("Allocation not found.")
        if row.status != "active":
            raise ConflictError("Only active deployments can be updated.")
        changes = data.model_dump(exclude_unset=True)
        activity_id = changes.get("default_activity_id", row.default_activity_id)
        location_id = changes.get("default_location_id", row.default_location_id)
        await self._validate_allocation_defaults(
            org,
            project_id=row.project_id,
            work_site_id=row.work_site_id,
            activity_id=activity_id,
            location_id=location_id,
        )
        for field, value in changes.items():
            setattr(row, field, value)
        await audit("Deployment activity updated", str(row.id), row.id, "allocation")
        await self.session.commit()
        return row

    async def list_allocations(
        self,
        org: uuid.UUID,
        *,
        work_order_id: uuid.UUID | None,
        worker_id: uuid.UUID | None,
        project_ids: set[uuid.UUID] | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[WorkerAllocation], int]:
        filters = [WorkerAllocation.organization_id == org]
        if work_order_id:
            filters.append(WorkerAllocation.work_order_id == work_order_id)
        if worker_id:
            filters.append(WorkerAllocation.worker_id == worker_id)
        if project_ids is not None:
            filters.append(WorkerAllocation.project_id.in_(project_ids))
        return await self.repo.page(
            WorkerAllocation, filters, [WorkerAllocation.start_date.desc()], limit, offset
        )

    async def list_contractor_users(
        self, org: uuid.UUID, contractor_id: uuid.UUID
    ) -> list[dict[str, Any]]:
        if await self.repo.contractor(org, contractor_id) is None:
            raise NotFoundError("Contractor not found.")
        return await self.repo.contractor_users(org, contractor_id)

    async def revoke_contractor_user(
        self, org: uuid.UUID, contractor_id: uuid.UUID, account_id: uuid.UUID, audit: Audit
    ) -> None:
        """Takes effect on the person's next request: their contractor scope is read every time."""
        if not await self.repo.revoke_contractor_user(org, contractor_id, account_id):
            raise NotFoundError("This contractor user was not found.")
        await audit("Contractor user removed", str(account_id), contractor_id, "contractor")
        await self.session.commit()

    async def allocation_of_worker(
        self, org: uuid.UUID, worker_id: uuid.UUID, on: date
    ) -> WorkerAllocation:
        await self.get_worker(org, worker_id)
        row = await self.repo.allocation_on(org, worker_id, on)
        if row is None:
            raise NotFoundError("The worker is not allocated on this date.")
        return row

    async def inbox_counts(
        self,
        org: uuid.UUID,
        *,
        workers: bool,
        muster: bool,
        overtime: bool,
        invoices: bool,
    ) -> InboxCounts:
        from app.modules.hrms.billing_models import ContractorInvoice

        async def count(model: Any, *filters: Any) -> int:
            return (
                await self.session.scalar(
                    select(func.count())
                    .select_from(model)
                    .where(model.organization_id == org, *filters)
                )
                or 0
            )

        today = datetime.now(UTC).date()
        return InboxCounts(
            workers_to_verify=await count(
                ContractorWorker, ContractorWorker.status == "pending_verification"
            )
            if workers
            else 0,
            muster_rolls_to_verify=await count(
                MusterRoll, MusterRoll.source == "generated", MusterRoll.status == "submitted"
            )
            if muster
            else 0,
            overtime_to_verify=await count(
                WorkerAttendance,
                WorkerAttendance.overtime_state == "approved",
                WorkerAttendance.state != "recorded",
            )
            if overtime
            else 0,
            documents_expiring=await count(
                ContractorWorkerDocument,
                ContractorWorkerDocument.expiry_date.is_not(None),
                ContractorWorkerDocument.expiry_date >= today,
                ContractorWorkerDocument.expiry_date <= today + timedelta(days=EXPIRY_WARNING_DAYS),
            )
            if workers
            else 0,
            invoices_to_verify=await count(
                ContractorInvoice, ContractorInvoice.status == "manpower_verified"
            )
            if invoices
            else 0,
        )
