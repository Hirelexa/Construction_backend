"""Safety clearances, worker gate passes and zone safety checklists.

Readiness is worked out, not stored: a worker is ``cleared`` on a project when their documents are
compliant, their induction passed, their medical certificate is fit and still valid, and their PPE
is issued. Anything else is a warning shown as a badge. It never blocks allocating a worker or
recording their attendance, so workers already on site keep working while the records catch up.
"""

import secrets
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, and_, false, func, or_, select, true, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.models import User
from app.modules.hrms.attendance import today
from app.modules.hrms.audit import Audit
from app.modules.hrms.clearance_models import (
    SiteSafetyChecklist,
    WorkerGatePass,
    WorkerSafetyClearance,
)
from app.modules.hrms.clearance_schemas import (
    ChecklistCreate,
    ChecklistItem,
    ChecklistRead,
    ClearancePage,
    ClearanceRead,
    ClearanceUpdate,
    GatePassBrief,
    GatePassCreate,
    GatePassRead,
)
from app.modules.hrms.labour_safety_models import LabourContractor
from app.modules.hrms.models import WorkSite
from app.modules.hrms.scope import SiteScope
from app.modules.hrms.site_models import SiteLocation
from app.modules.hrms.workforce_models import (
    ContractorWorker,
    ContractorWorkerDocument,
    Trade,
    WorkerAllocation,
)
from app.modules.hrms.workforce_repository import WorkforceRepository
from app.modules.hrms.workforce_service import document_compliance, worker_matches
from app.modules.projects.models import Project

MAX_PASS_DAYS = 366


def scope_filter(
    scope: SiteScope, project: Any, work_site: Any | None = None
) -> ColumnElement[bool]:
    """The rows a scoped caller may see, as SQL. A grant without a site covers the whole project;
    a grant for one site also covers rows that name no site."""
    if scope.grants is None:
        return true()
    if not scope.grants:
        return false()
    conditions: list[ColumnElement[bool]] = []
    for project_id, site_id in scope.grants:
        if site_id is None or work_site is None:
            conditions.append(project == project_id)
        else:
            conditions.append(
                and_(project == project_id, or_(work_site.is_(None), work_site == site_id))
            )
    return or_(*conditions)


def effective_medical(row: WorkerSafetyClearance | None, on: date) -> str:
    if row is None:
        return "pending"
    if (
        row.medical_fitness == "fit"
        and row.medical_valid_to is not None
        and row.medical_valid_to < on
    ):
        return "expired"
    return row.medical_fitness


def effective_pass_status(row: WorkerGatePass, on: date) -> str:
    if row.status in ("active", "suspended") and row.valid_to < on:
        return "expired"
    return row.status


def readiness_warnings(documents: str, row: WorkerSafetyClearance | None, on: date) -> list[str]:
    warnings: list[str] = []
    if documents != "compliant":
        warnings.append(f"documents_{documents}")
    induction = row.induction_status if row else "pending"
    if induction != "passed":
        warnings.append(f"induction_{induction}")
    medical = effective_medical(row, on)
    if medical != "fit":
        warnings.append(f"medical_{medical}")
    if not (row and row.ppe_issued):
        warnings.append("ppe_not_issued")
    return warnings


@dataclass(frozen=True)
class _Names:
    projects: dict[uuid.UUID, str]
    contractors: dict[uuid.UUID, str]
    sites: dict[uuid.UUID, str]


class ClearanceService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = WorkforceRepository(session)

    # ---- lookups --------------------------------------------------------------------------------

    async def _worker(
        self, org: uuid.UUID, worker_id: uuid.UUID, contractors: set[uuid.UUID] | None = None
    ) -> ContractorWorker:
        row = await self.repo.get(ContractorWorker, org, worker_id)
        if row is None or (contractors is not None and row.contractor_id not in contractors):
            raise NotFoundError("Worker not found.")
        return row

    async def _names(
        self,
        org: uuid.UUID,
        projects: Iterable[uuid.UUID],
        contractors: Iterable[uuid.UUID],
        sites: Iterable[uuid.UUID | None] = (),
    ) -> _Names:
        return _Names(
            projects=await self._lookup(org, Project, set(projects)),
            contractors=await self._lookup(org, LabourContractor, set(contractors)),
            sites=await self._lookup(org, WorkSite, {s for s in sites if s is not None}),
        )

    async def _lookup(
        self, org: uuid.UUID, model: Any, ids: set[uuid.UUID]
    ) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        rows = await self.session.execute(
            select(model.id, model.name).where(model.organization_id == org, model.id.in_(ids))
        )
        return {row_id: name for row_id, name in rows}

    async def _current_allocation(
        self, org: uuid.UUID, worker_id: uuid.UUID, project_id: uuid.UUID | None, on: date
    ) -> WorkerAllocation | None:
        filters = [
            WorkerAllocation.organization_id == org,
            WorkerAllocation.worker_id == worker_id,
            WorkerAllocation.status == "active",
            WorkerAllocation.start_date <= on,
            or_(WorkerAllocation.end_date.is_(None), WorkerAllocation.end_date >= on),
        ]
        if project_id is not None:
            filters.append(WorkerAllocation.project_id == project_id)
        row: WorkerAllocation | None = await self.session.scalar(
            select(WorkerAllocation).where(*filters).order_by(WorkerAllocation.start_date.desc())
        )
        return row

    async def _ever_on_project(
        self, org: uuid.UUID, worker_id: uuid.UUID, project_id: uuid.UUID
    ) -> bool:
        found = await self.session.scalar(
            select(WorkerAllocation.id)
            .where(
                WorkerAllocation.organization_id == org,
                WorkerAllocation.worker_id == worker_id,
                WorkerAllocation.project_id == project_id,
            )
            .limit(1)
        )
        return found is not None

    async def _require_in_scope(
        self, org: uuid.UUID, worker_id: uuid.UUID, project_id: uuid.UUID, scope: SiteScope
    ) -> None:
        """A site-scoped caller may see or change a worker's clearance only when one of the
        worker's allocations on the project is at a site they hold. HR is not limited."""
        scope.require(project_id)
        if scope.unrestricted:
            return
        sites = (
            await self.session.scalars(
                select(WorkerAllocation.work_site_id).where(
                    WorkerAllocation.organization_id == org,
                    WorkerAllocation.worker_id == worker_id,
                    WorkerAllocation.project_id == project_id,
                )
            )
        ).all()
        if not any(scope.allows(project_id, site) for site in sites):
            raise ForbiddenError

    async def _project_for(
        self, org: uuid.UUID, worker_id: uuid.UUID, project_id: uuid.UUID | None
    ) -> uuid.UUID:
        if project_id is not None:
            return project_id
        allocation = await self._current_allocation(org, worker_id, None, today())
        if allocation is None:
            raise UnprocessableError("This worker is not deployed anywhere today; pick a project.")
        return allocation.project_id

    # ---- readiness ------------------------------------------------------------------------------

    async def _readiness(
        self, org: uuid.UUID, pairs: Sequence[tuple[ContractorWorker, uuid.UUID]]
    ) -> list[ClearanceRead]:
        """The combined clearance of each (worker, project) pair, in the order given."""
        if not pairs:
            return []
        on = today()
        worker_ids = list({w.id for w, _ in pairs})
        documents = await document_compliance(self.repo, org, worker_ids)
        keys = {(w.id, p) for w, p in pairs}
        clearances = {
            (r.worker_id, r.project_id): r
            for r in await self.session.scalars(
                select(WorkerSafetyClearance).where(
                    WorkerSafetyClearance.organization_id == org,
                    WorkerSafetyClearance.worker_id.in_(worker_ids),
                )
            )
            if (r.worker_id, r.project_id) in keys
        }
        passes: dict[tuple[uuid.UUID, uuid.UUID], WorkerGatePass] = {}
        for gate_pass in await self.session.scalars(
            select(WorkerGatePass)
            .where(
                WorkerGatePass.organization_id == org,
                WorkerGatePass.worker_id.in_(worker_ids),
            )
            .order_by(WorkerGatePass.created_at)
        ):
            key = (gate_pass.worker_id, gate_pass.project_id)
            if key in keys:
                passes[key] = gate_pass  # the latest pass wins
        names = await self._names(org, {p for _, p in pairs}, {w.contractor_id for w, _ in pairs})
        result = []
        for worker, project_id in pairs:
            row = clearances.get((worker.id, project_id))
            warnings = readiness_warnings(documents[worker.id], row, on)
            latest = passes.get((worker.id, project_id))
            result.append(
                ClearanceRead(
                    worker_id=worker.id,
                    worker_code=worker.worker_code,
                    worker_name=worker.full_name,
                    contractor_id=worker.contractor_id,
                    contractor_name=names.contractors.get(worker.contractor_id),
                    project_id=project_id,
                    project_name=names.projects.get(project_id),
                    document_compliance=documents[worker.id],
                    induction_status=row.induction_status if row else "pending",
                    induction_date=row.induction_date if row else None,
                    medical_fitness=effective_medical(row, on),
                    medical_valid_to=row.medical_valid_to if row else None,
                    ppe_issued=row.ppe_issued if row else False,
                    ppe_items=list(row.ppe_items) if row else [],
                    ppe_issued_at=row.ppe_issued_at if row else None,
                    verified_by=row.verified_by if row else None,
                    verified_at=row.verified_at if row else None,
                    readiness="warning" if warnings else "cleared",
                    warnings=warnings,
                    gate_pass=(
                        GatePassBrief(
                            id=latest.id,
                            pass_number=latest.pass_number,
                            valid_from=latest.valid_from,
                            valid_to=latest.valid_to,
                            status=effective_pass_status(latest, on),
                        )
                        if latest is not None
                        else None
                    ),
                )
            )
        return result

    async def clearance(
        self,
        org: uuid.UUID,
        worker_id: uuid.UUID,
        project_id: uuid.UUID | None,
        scope: SiteScope,
        contractors: set[uuid.UUID] | None,
    ) -> ClearanceRead:
        worker = await self._worker(org, worker_id, contractors)
        project = await self._project_for(org, worker.id, project_id)
        await self._require_in_scope(org, worker.id, project, scope)
        return (await self._readiness(org, [(worker, project)]))[0]

    async def update_clearance(
        self,
        org: uuid.UUID,
        worker_id: uuid.UUID,
        data: ClearanceUpdate,
        scope: SiteScope,
        account_id: uuid.UUID,
        audit: Audit,
    ) -> ClearanceRead:
        worker = await self._worker(org, worker_id)
        scope.require(data.project_id)
        if not await self._ever_on_project(org, worker.id, data.project_id):
            raise UnprocessableError("This worker has never been allocated to that project.")
        await self._require_in_scope(org, worker.id, data.project_id, scope)
        row = await self.session.scalar(
            select(WorkerSafetyClearance).where(
                WorkerSafetyClearance.organization_id == org,
                WorkerSafetyClearance.worker_id == worker.id,
                WorkerSafetyClearance.project_id == data.project_id,
            )
        )
        if row is None:
            row = WorkerSafetyClearance(
                organization_id=org,
                worker_id=worker.id,
                project_id=data.project_id,
                induction_status="pending",
                medical_fitness="pending",
                ppe_issued=False,
                ppe_items=[],
            )
            self.session.add(row)
        changes = data.model_dump(exclude_unset=True, exclude={"project_id"})
        was_issued, old_items = row.ppe_issued, list(row.ppe_items or [])
        for key, value in changes.items():
            setattr(row, key, value)
        on = today()
        if row.induction_status == "passed" and row.induction_date is None:
            raise UnprocessableError("A passed induction needs its date.")
        if row.induction_date is not None and row.induction_date > on:
            raise UnprocessableError("The induction date cannot be in the future.")
        if row.medical_fitness in ("pending", "unfit"):
            # Only a fit (or since expired) certificate has a valid-to date.
            row.medical_valid_to = None
        if row.medical_fitness == "fit":
            if row.medical_valid_to is None:
                raise UnprocessableError("A fit medical certificate needs a valid-to date.")
            if row.medical_valid_to < on:
                raise UnprocessableError("That medical certificate has already expired.")
        if row.ppe_issued:
            if not row.ppe_items:
                raise UnprocessableError("List the PPE items issued.")
            if not was_issued or list(row.ppe_items) != old_items:
                row.ppe_issued_at = datetime.now(UTC)
        else:
            row.ppe_items, row.ppe_issued_at = [], None
        row.verified_by, row.verified_at = account_id, datetime.now(UTC)
        await self.session.flush()
        await audit(
            "Safety clearance updated",
            f"{worker.worker_code}: " + ", ".join(sorted(changes)),
            worker.id,
            "worker",
        )
        await self.session.commit()
        return (await self._readiness(org, [(worker, data.project_id)]))[0]

    def _cleared_sql(
        self, org: uuid.UUID, worker: Any, project: Any, on: date
    ) -> ColumnElement[bool]:
        """``readiness_warnings`` as SQL: true when the worker is cleared on the project. Documents
        all verified and in date, induction passed, medical fit and in date, PPE issued."""
        doc = ContractorWorkerDocument
        # Document expiry is judged on the UTC date, as ``document_compliance`` does.
        docs_today = datetime.now(UTC).date()
        has_documents = (
            select(doc.id).where(doc.organization_id == org, doc.worker_id == worker).exists()
        )
        bad_documents = (
            select(doc.id)
            .where(
                doc.organization_id == org,
                doc.worker_id == worker,
                or_(doc.expiry_date < docs_today, doc.verification_status != "verified"),
            )
            .exists()
        )
        c = WorkerSafetyClearance
        ready = (
            select(c.id)
            .where(
                c.organization_id == org,
                c.worker_id == worker,
                c.project_id == project,
                c.induction_status == "passed",
                c.medical_fitness == "fit",
                or_(c.medical_valid_to.is_(None), c.medical_valid_to >= on),
                c.ppe_issued.is_(True),
            )
            .exists()
        )
        return and_(has_documents, ~bad_documents, ready)

    async def readiness_matrix(
        self,
        org: uuid.UUID,
        scope: SiteScope,
        *,
        project_id: uuid.UUID | None,
        contractor_id: uuid.UUID | None,
        contractors: set[uuid.UUID] | None,
        only_warnings: bool,
        limit: int,
        offset: int,
        search: str | None = None,
    ) -> ClearancePage:
        """The workers deployed today, one row per worker and project, with their readiness.
        Filtering, counting and paging all happen in SQL; only the page is read in full.
        ``deployed`` and ``cleared`` count everyone in view, whatever ``only_warnings`` is."""
        on = today()
        filters: list[ColumnElement[bool]] = [
            WorkerAllocation.organization_id == org,
            WorkerAllocation.status == "active",
            WorkerAllocation.start_date <= on,
            or_(WorkerAllocation.end_date.is_(None), WorkerAllocation.end_date >= on),
            scope_filter(scope, WorkerAllocation.project_id, WorkerAllocation.work_site_id),
        ]
        if project_id is not None:
            filters.append(WorkerAllocation.project_id == project_id)
        if contractor_id is not None:
            filters.append(ContractorWorker.contractor_id == contractor_id)
        if contractors is not None:
            filters.append(ContractorWorker.contractor_id.in_(contractors))
        if search and search.strip():
            filters.append(worker_matches(search))
        pairs = (
            select(
                WorkerAllocation.worker_id.label("worker_id"),
                WorkerAllocation.project_id.label("project_id"),
            )
            .join(
                ContractorWorker,
                and_(
                    ContractorWorker.id == WorkerAllocation.worker_id,
                    ContractorWorker.organization_id == WorkerAllocation.organization_id,
                ),
            )
            .where(*filters)
            .distinct()
            .subquery()
        )
        cleared_sql = self._cleared_sql(org, pairs.c.worker_id, pairs.c.project_id, on)
        deployed, cleared = (
            await self.session.execute(
                select(func.count(), func.count().filter(cleared_sql)).select_from(pairs)
            )
        ).one()
        statement = (
            select(ContractorWorker, pairs.c.project_id)
            .join(pairs, pairs.c.worker_id == ContractorWorker.id)
            .where(ContractorWorker.organization_id == org)
        )
        if only_warnings:
            statement = statement.where(~cleared_sql)
        rows = (
            await self.session.execute(
                statement.order_by(
                    ContractorWorker.full_name, ContractorWorker.id, pairs.c.project_id
                )
                .limit(limit)
                .offset(offset)
            )
        ).all()
        items = await self._readiness(org, [(worker, project) for worker, project in rows])
        return ClearancePage(
            items=items,
            total=deployed - cleared if only_warnings else deployed,
            limit=limit,
            offset=offset,
            deployed=deployed,
            cleared=cleared,
        )

    # ---- gate passes ----------------------------------------------------------------------------

    async def _expire_stale(self, org: uuid.UUID, worker_id: uuid.UUID) -> None:
        await self.session.execute(
            update(WorkerGatePass)
            .where(
                WorkerGatePass.organization_id == org,
                WorkerGatePass.worker_id == worker_id,
                WorkerGatePass.status.in_(("active", "suspended")),
                WorkerGatePass.valid_to < today(),
            )
            .values(status="expired", updated_at=func.now())
        )

    async def _pass_reads(
        self, org: uuid.UUID, rows: Sequence[WorkerGatePass]
    ) -> list[GatePassRead]:
        if not rows:
            return []
        on = today()
        workers = {
            w.id: w
            for w in await self.session.scalars(
                select(ContractorWorker).where(
                    ContractorWorker.organization_id == org,
                    ContractorWorker.id.in_({r.worker_id for r in rows}),
                )
            )
        }
        trade_ids = {w.trade_id for w in workers.values() if w.trade_id is not None}
        trades = (
            {
                i: n
                for i, n in await self.session.execute(
                    select(Trade.id, Trade.name).where(
                        Trade.organization_id == org, Trade.id.in_(trade_ids)
                    )
                )
            }
            if trade_ids
            else {}
        )
        pairs = [(workers[r.worker_id], r.project_id) for r in rows]
        readiness = {(c.worker_id, c.project_id): c for c in await self._readiness(org, pairs)}
        names = await self._names(
            org,
            {r.project_id for r in rows},
            {w.contractor_id for w in workers.values()},
            {r.work_site_id for r in rows},
        )
        reads = []
        for r in rows:
            worker = workers[r.worker_id]
            ready = readiness[(r.worker_id, r.project_id)]
            reads.append(
                GatePassRead(
                    id=r.id,
                    pass_number=r.pass_number,
                    qr_token=r.qr_token,
                    worker_id=worker.id,
                    worker_code=worker.worker_code,
                    worker_name=worker.full_name,
                    contractor_id=worker.contractor_id,
                    contractor_name=names.contractors.get(worker.contractor_id),
                    trade_name=(
                        trades.get(worker.trade_id) if worker.trade_id else worker.custom_trade_name
                    ),
                    project_id=r.project_id,
                    project_name=names.projects.get(r.project_id),
                    work_site_id=r.work_site_id,
                    work_site_name=names.sites.get(r.work_site_id) if r.work_site_id else None,
                    valid_from=r.valid_from,
                    valid_to=r.valid_to,
                    status=effective_pass_status(r, on),
                    issued_by=r.issued_by,
                    created_at=r.created_at,
                    revoked_at=r.revoked_at,
                    revoke_reason=r.revoke_reason,
                    readiness=ready.readiness,
                    warnings=ready.warnings,
                )
            )
        return reads

    async def issue_pass(
        self,
        org: uuid.UUID,
        data: GatePassCreate,
        scope: SiteScope,
        account_id: uuid.UUID,
        audit: Audit,
    ) -> GatePassRead:
        worker = await self._worker(org, data.worker_id)
        on = today()
        valid_from = data.valid_from or on
        if valid_from < on:
            raise UnprocessableError("A gate pass cannot start in the past.")
        if data.valid_to < valid_from:
            raise UnprocessableError("valid_to cannot be before valid_from.")
        if data.valid_to - valid_from > timedelta(days=MAX_PASS_DAYS):
            raise UnprocessableError("A gate pass can last at most a year.")
        if worker.status != "active":
            raise UnprocessableError("Only an active, verified worker can get a gate pass.")
        allocation = await self._current_allocation(org, worker.id, data.project_id, valid_from)
        if allocation is None:
            raise UnprocessableError("This worker is not allocated to that project on that date.")
        site_id = data.work_site_id or allocation.work_site_id
        if data.work_site_id is not None:
            site = await self.repo.get(WorkSite, org, data.work_site_id)
            if site is None or site.project_id != data.project_id:
                raise NotFoundError("Work site not found.")
        scope.require(data.project_id, site_id)
        await self._expire_stale(org, worker.id)
        held = await self.session.scalar(
            select(WorkerGatePass.pass_number).where(
                WorkerGatePass.organization_id == org,
                WorkerGatePass.worker_id == worker.id,
                WorkerGatePass.project_id == data.project_id,
                WorkerGatePass.status == "active",
            )
        )
        if held is not None:
            raise ConflictError(
                f"This worker already holds active gate pass {held}; revoke it first."
            )
        number = await self.repo.next_number(org, "gate_pass")
        row = WorkerGatePass(
            organization_id=org,
            worker_id=worker.id,
            project_id=data.project_id,
            work_site_id=site_id,
            pass_number=f"GP-{number:06d}",
            qr_token=secrets.token_urlsafe(24),
            valid_from=valid_from,
            valid_to=data.valid_to,
            status="active",
            issued_by=account_id,
        )
        try:
            await self.repo.add(row)
        except IntegrityError as exc:  # pragma: no cover - two passes issued at the same moment
            await self.session.rollback()
            raise ConflictError(
                "This worker already holds an active gate pass for that project."
            ) from exc
        await audit(
            "Gate pass issued", f"{row.pass_number} {worker.worker_code}", row.id, "gate_pass"
        )
        await self.session.commit()
        return (await self._pass_reads(org, [row]))[0]

    async def list_passes(
        self,
        org: uuid.UUID,
        scope: SiteScope,
        *,
        contractors: set[uuid.UUID] | None,
        project_id: uuid.UUID | None,
        worker_id: uuid.UUID | None,
        contractor_id: uuid.UUID | None,
        status: str | None,
        limit: int,
        offset: int,
        search: str | None = None,
    ) -> tuple[list[GatePassRead], int]:
        on = today()
        filters: list[ColumnElement[bool]] = [
            WorkerGatePass.organization_id == org,
            scope_filter(scope, WorkerGatePass.project_id, WorkerGatePass.work_site_id),
        ]
        if project_id is not None:
            filters.append(WorkerGatePass.project_id == project_id)
        if worker_id is not None:
            filters.append(WorkerGatePass.worker_id == worker_id)
        owners = contractors
        if contractor_id is not None:
            owners = {contractor_id} if contractors is None else contractors & {contractor_id}
        if owners is not None:
            filters.append(
                WorkerGatePass.worker_id.in_(
                    select(ContractorWorker.id).where(
                        ContractorWorker.organization_id == org,
                        ContractorWorker.contractor_id.in_(owners),
                    )
                )
            )
        if search and search.strip():
            # A pass number, or the worker's name, code or mobile.
            filters.append(
                or_(
                    WorkerGatePass.pass_number.ilike(f"%{search.strip()}%"),
                    WorkerGatePass.worker_id.in_(
                        select(ContractorWorker.id).where(
                            ContractorWorker.organization_id == org, worker_matches(search)
                        )
                    ),
                )
            )
        lapsed = and_(
            WorkerGatePass.status.in_(("active", "suspended")), WorkerGatePass.valid_to < on
        )
        if status == "expired":
            filters.append(or_(WorkerGatePass.status == "expired", lapsed))
        elif status is not None:
            filters.append(and_(WorkerGatePass.status == status, ~lapsed))
        rows, total = await self.repo.page(
            WorkerGatePass,
            filters,
            [WorkerGatePass.created_at.desc(), WorkerGatePass.id],
            limit,
            offset,
        )
        return await self._pass_reads(org, rows), total

    async def _pass(self, org: uuid.UUID, pass_id: uuid.UUID, scope: SiteScope) -> WorkerGatePass:
        row = await self.repo.get(WorkerGatePass, org, pass_id)
        if row is None or not scope.allows(row.project_id, row.work_site_id):
            raise NotFoundError("Gate pass not found.")
        return row

    async def get_pass(self, org: uuid.UUID, pass_id: uuid.UUID, scope: SiteScope) -> GatePassRead:
        return (await self._pass_reads(org, [await self._pass(org, pass_id, scope)]))[0]

    async def scan(self, org: uuid.UUID, token: str, scope: SiteScope) -> GatePassRead:
        row = await self.session.scalar(
            select(WorkerGatePass).where(
                WorkerGatePass.organization_id == org, WorkerGatePass.qr_token == token
            )
        )
        if row is None or not scope.allows(row.project_id, row.work_site_id):
            raise NotFoundError("Gate pass not found.")
        return (await self._pass_reads(org, [row]))[0]

    async def revoke_pass(
        self,
        org: uuid.UUID,
        pass_id: uuid.UUID,
        reason: str,
        scope: SiteScope,
        account_id: uuid.UUID,
        audit: Audit,
    ) -> GatePassRead:
        row = await self._pass(org, pass_id, scope)
        if effective_pass_status(row, today()) not in ("active", "suspended"):
            raise ConflictError("Only an active or suspended gate pass can be revoked.")
        row.status = "revoked"
        row.revoked_by, row.revoked_at, row.revoke_reason = account_id, datetime.now(UTC), reason
        await self.session.flush()
        await audit("Gate pass revoked", f"{row.pass_number}: {reason}", row.id, "gate_pass")
        await self.session.commit()
        return (await self._pass_reads(org, [row]))[0]

    # ---- zone safety checklists -----------------------------------------------------------------

    async def _checklist_reads(
        self, org: uuid.UUID, rows: Sequence[SiteSafetyChecklist]
    ) -> list[ChecklistRead]:
        if not rows:
            return []
        names = await self._names(
            org, {r.project_id for r in rows}, (), {r.work_site_id for r in rows}
        )
        location_ids = {r.location_id for r in rows if r.location_id is not None}
        locations = (
            {
                loc.id: " / ".join(p for p in (loc.tower, loc.floor, loc.zone) if p)
                for loc in await self.session.scalars(
                    select(SiteLocation).where(
                        SiteLocation.organization_id == org, SiteLocation.id.in_(location_ids)
                    )
                )
            }
            if location_ids
            else {}
        )
        account_ids = {r.submitted_by for r in rows if r.submitted_by is not None}
        people = (
            {
                a: n
                for a, n in await self.session.execute(
                    select(User.account_id, User.name).where(
                        User.organization_id == org, User.account_id.in_(account_ids)
                    )
                )
            }
            if account_ids
            else {}
        )
        return [
            ChecklistRead(
                id=r.id,
                project_id=r.project_id,
                project_name=names.projects.get(r.project_id),
                work_site_id=r.work_site_id,
                work_site_name=names.sites.get(r.work_site_id),
                location_id=r.location_id,
                location_label=locations.get(r.location_id) if r.location_id else None,
                check_date=r.check_date,
                checklist_title=r.checklist_title,
                items=[ChecklistItem.model_validate(i) for i in r.items],
                overall_status=r.overall_status,
                failed_items=sum(1 for i in r.items if i.get("status") == "fail"),
                submitted_by=r.submitted_by,
                submitted_by_name=people.get(r.submitted_by) if r.submitted_by else None,
                created_at=r.created_at,
            )
            for r in rows
        ]

    async def create_checklist(
        self,
        org: uuid.UUID,
        data: ChecklistCreate,
        scope: SiteScope,
        account_id: uuid.UUID,
        audit: Audit,
    ) -> ChecklistRead:
        site = await self.repo.get(WorkSite, org, data.work_site_id)
        if site is None or site.project_id != data.project_id:
            raise NotFoundError("Work site not found.")
        scope.require(data.project_id, data.work_site_id)
        if data.location_id is not None:
            location = await self.repo.get(SiteLocation, org, data.location_id)
            if location is None or location.work_site_id != data.work_site_id:
                raise NotFoundError("Location not found.")
        if data.check_date > today():
            raise UnprocessableError("A checklist cannot be dated in the future.")
        items = [i.model_dump() for i in data.items]
        failed = any(i["status"] == "fail" for i in items)
        row = SiteSafetyChecklist(
            organization_id=org,
            project_id=data.project_id,
            work_site_id=data.work_site_id,
            location_id=data.location_id,
            check_date=data.check_date,
            checklist_title=data.checklist_title,
            items=items,
            overall_status="action_required" if failed else "pass",
            submitted_by=account_id,
        )
        await self.repo.add(row)
        await audit(
            "Safety checklist submitted",
            f"{data.checklist_title} ({row.overall_status})",
            row.id,
            "safety_checklist",
        )
        await self.session.commit()
        return (await self._checklist_reads(org, [row]))[0]

    async def list_checklists(
        self,
        org: uuid.UUID,
        scope: SiteScope,
        *,
        project_id: uuid.UUID | None,
        work_site_id: uuid.UUID | None,
        overall_status: str | None,
        date_from: date | None,
        date_to: date | None,
        limit: int,
        offset: int,
    ) -> tuple[list[ChecklistRead], int]:
        filters: list[ColumnElement[bool]] = [
            SiteSafetyChecklist.organization_id == org,
            scope_filter(scope, SiteSafetyChecklist.project_id, SiteSafetyChecklist.work_site_id),
        ]
        if project_id is not None:
            filters.append(SiteSafetyChecklist.project_id == project_id)
        if work_site_id is not None:
            filters.append(SiteSafetyChecklist.work_site_id == work_site_id)
        if overall_status is not None:
            filters.append(SiteSafetyChecklist.overall_status == overall_status)
        if date_from is not None:
            filters.append(SiteSafetyChecklist.check_date >= date_from)
        if date_to is not None:
            filters.append(SiteSafetyChecklist.check_date <= date_to)
        rows, total = await self.repo.page(
            SiteSafetyChecklist,
            filters,
            [
                SiteSafetyChecklist.check_date.desc(),
                SiteSafetyChecklist.created_at.desc(),
                SiteSafetyChecklist.id,
            ],
            limit,
            offset,
        )
        return await self._checklist_reads(org, rows), total
