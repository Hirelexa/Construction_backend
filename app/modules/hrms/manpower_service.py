"""Rules for manpower plans, manpower requisitions and worker transfers.

Site managers see and act only inside their site scope, read strictly: an assignment to one site
does not reveal project-wide plans or requests. HR (an unrestricted scope) sees everything.

Approving a transfer ends the worker's old allocation the day before the transfer date and starts
the new allocation on it, in one transaction. The old row is updated and flushed before the new row
is inserted, so the non-overlap exclusion constraint on ``worker_allocations`` never sees two
active ranges for the worker. A transfer only moves a worker to an active work order of the same
contractor, never backwards in time.
"""

import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, and_, false, func, or_, select, true
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import ModuleCaller
from app.modules.hrms.alerts import event_key, tell_hr, tell_site_managers
from app.modules.hrms.audit import Audit
from app.modules.hrms.manpower_models import ManpowerPlan, ManpowerRequisition, WorkerTransfer
from app.modules.hrms.manpower_schemas import (
    ActivityOption,
    CoverageLine,
    CoverageRead,
    DeployedWorker,
    PlanCreate,
    PlanOptions,
    PlanRead,
    PlanUpdate,
    RequisitionCreate,
    RequisitionDecision,
    RequisitionRead,
    SiteOption,
    TradeCoverage,
    TransferCreate,
    TransferDecision,
    TransferRead,
    TransferTarget,
)
from app.modules.hrms.models import WorkSite
from app.modules.hrms.ops_models import HrmsShift
from app.modules.hrms.scope import SiteScope
from app.modules.hrms.site_models import ConstructionActivity, WorkerAttendance
from app.modules.hrms.workforce_models import (
    ContractorWorker,
    ContractorWorkOrder,
    Trade,
    WorkerAllocation,
)
from app.modules.projects.models import Project

PLANNER = "hrms:manpower_plan"
PRESENT = ("present", "half_day")


@dataclass(frozen=True)
class Viewer:
    """Who reads a request or transfer, to say whether they may cancel it."""

    account_id: uuid.UUID
    planner: bool

    def may_cancel(self, requested_by: uuid.UUID) -> bool:
        return self.planner or requested_by == self.account_id


def today() -> date:
    return datetime.now(UTC).date()


def _in_scope(scope: SiteScope, project_id: uuid.UUID, site_id: uuid.UUID | None) -> bool:
    """Strict: a grant for one site does not cover project-wide rows (``site_id`` None)."""
    if scope.grants is None:
        return True
    return any(p == project_id and (s is None or s == site_id) for p, s in scope.grants)


def _scope_filter(scope: SiteScope, project: Any, site: Any) -> ColumnElement[bool] | None:
    """The SQL form of ``_in_scope``. ``None`` for an unrestricted caller."""
    if scope.grants is None:
        return None
    conditions = [and_(project == p, true() if s is None else site == s) for p, s in scope.grants]
    return or_(*conditions) if conditions else false()


def _current(on: date) -> ColumnElement[bool]:
    return and_(
        WorkerAllocation.status == "active",
        WorkerAllocation.start_date <= on,
        or_(WorkerAllocation.end_date.is_(None), WorkerAllocation.end_date >= on),
    )


def _skill(value: str | None) -> str | None:
    return value.strip().lower() if value else None


class ManpowerService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # ---- names for the read models -------------------------------------------------------------

    async def _names(self, model: Any, ids: Iterable[uuid.UUID | None]) -> dict[uuid.UUID, str]:
        wanted = {i for i in ids if i is not None}
        if not wanted:
            return {}
        rows = await self.session.execute(select(model.id, model.name).where(model.id.in_(wanted)))
        return {row_id: name for row_id, name in rows.all()}

    async def _plan_reads(self, rows: Sequence[ManpowerPlan]) -> list[PlanRead]:
        projects = await self._names(Project, (r.project_id for r in rows))
        sites = await self._names(WorkSite, (r.work_site_id for r in rows))
        activities = await self._names(ConstructionActivity, (r.activity_id for r in rows))
        trades = await self._names(Trade, (r.trade_id for r in rows))
        shifts = await self._names(HrmsShift, (r.shift_id for r in rows))
        return [
            PlanRead.model_validate(r).model_copy(
                update={
                    "project_name": projects.get(r.project_id, ""),
                    "work_site_name": sites.get(r.work_site_id) if r.work_site_id else None,
                    "activity_name": activities.get(r.activity_id) if r.activity_id else None,
                    "trade_name": trades.get(r.trade_id, ""),
                    "shift_name": shifts.get(r.shift_id) if r.shift_id else None,
                }
            )
            for r in rows
        ]

    async def _requisition_reads(
        self, rows: Sequence[ManpowerRequisition], viewer: Viewer
    ) -> list[RequisitionRead]:
        projects = await self._names(Project, (r.project_id for r in rows))
        sites = await self._names(WorkSite, (r.work_site_id for r in rows))
        activities = await self._names(ConstructionActivity, (r.activity_id for r in rows))
        trades = await self._names(Trade, (r.trade_id for r in rows))
        return [
            RequisitionRead.model_validate(r).model_copy(
                update={
                    "project_name": projects.get(r.project_id, ""),
                    "work_site_name": sites.get(r.work_site_id, ""),
                    "activity_name": activities.get(r.activity_id) if r.activity_id else None,
                    "trade_name": trades.get(r.trade_id, ""),
                    "can_cancel": r.status in ("pending", "approved")
                    and viewer.may_cancel(r.requested_by_account),
                }
            )
            for r in rows
        ]

    async def _transfer_reads(
        self, rows: Sequence[WorkerTransfer], viewer: Viewer
    ) -> list[TransferRead]:
        if not rows:
            return []
        projects = await self._names(
            Project, [r.from_project_id for r in rows] + [r.to_project_id for r in rows]
        )
        sites = await self._names(
            WorkSite, [r.from_site_id for r in rows] + [r.to_site_id for r in rows]
        )
        workers = {
            w.id: w
            for w in (
                await self.session.scalars(
                    select(ContractorWorker).where(
                        ContractorWorker.id.in_({r.worker_id for r in rows})
                    )
                )
            ).all()
        }
        from_orders = dict(
            (
                await self.session.execute(
                    select(WorkerAllocation.id, ContractorWorkOrder.work_order_no)
                    .join(
                        ContractorWorkOrder,
                        and_(
                            ContractorWorkOrder.id == WorkerAllocation.work_order_id,
                            ContractorWorkOrder.organization_id == WorkerAllocation.organization_id,
                        ),
                    )
                    .where(WorkerAllocation.id.in_({r.from_allocation_id for r in rows}))
                )
            ).all()
        )
        to_orders = dict(
            (
                await self.session.execute(
                    select(ContractorWorkOrder.id, ContractorWorkOrder.work_order_no).where(
                        ContractorWorkOrder.id.in_({r.to_work_order_id for r in rows})
                    )
                )
            ).all()
        )
        reads = []
        for r in rows:
            worker = workers.get(r.worker_id)
            reads.append(
                TransferRead.model_validate(r).model_copy(
                    update={
                        "worker_code": worker.worker_code if worker else "",
                        "worker_name": worker.full_name if worker else "",
                        "from_project_name": projects.get(r.from_project_id, ""),
                        "to_project_name": projects.get(r.to_project_id, ""),
                        "from_site_name": sites.get(r.from_site_id, ""),
                        "to_site_name": sites.get(r.to_site_id, ""),
                        "from_work_order_no": from_orders.get(r.from_allocation_id, ""),
                        "to_work_order_no": to_orders.get(r.to_work_order_id, ""),
                        "can_cancel": r.status == "requested"
                        and viewer.may_cancel(r.requested_by_account),
                    }
                )
            )
        return reads

    # ---- shared checks -------------------------------------------------------------------------

    async def _check_place(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        *,
        site_id: uuid.UUID | None = None,
        activity_id: uuid.UUID | None = None,
        trade_id: uuid.UUID | None = None,
        shift_id: uuid.UUID | None = None,
    ) -> None:
        """The project exists and every optional link belongs to it (and to this organization)."""
        if (
            await self.session.scalar(
                select(Project.id).where(Project.organization_id == org, Project.id == project_id)
            )
            is None
        ):
            raise NotFoundError("Project not found.")
        if site_id is not None:
            site = await self.session.scalar(
                select(WorkSite).where(WorkSite.organization_id == org, WorkSite.id == site_id)
            )
            if site is None or site.project_id != project_id:
                raise UnprocessableError("The site does not belong to this project.")
        if activity_id is not None:
            activity = await self.session.scalar(
                select(ConstructionActivity).where(
                    ConstructionActivity.organization_id == org,
                    ConstructionActivity.id == activity_id,
                )
            )
            if activity is None or activity.project_id != project_id:
                raise UnprocessableError("The activity does not belong to this project.")
        if trade_id is not None:
            trade = await self.session.scalar(
                select(Trade).where(Trade.organization_id == org, Trade.id == trade_id)
            )
            if trade is None or trade.status != "active":
                raise UnprocessableError("Choose an active trade.")
        if shift_id is not None:
            shift = await self.session.scalar(
                select(HrmsShift).where(HrmsShift.organization_id == org, HrmsShift.id == shift_id)
            )
            if shift is None:
                raise UnprocessableError("Shift not found.")

    # ---- manpower plans ------------------------------------------------------------------------

    async def create_plan(
        self, org: uuid.UUID, account_id: uuid.UUID, data: PlanCreate, audit: Audit
    ) -> PlanRead:
        await self._check_place(
            org,
            data.project_id,
            site_id=data.work_site_id,
            activity_id=data.activity_id,
            trade_id=data.trade_id,
            shift_id=data.shift_id,
        )
        row = ManpowerPlan(organization_id=org, created_by_account=account_id, **data.model_dump())
        self.session.add(row)
        await self.session.flush()
        await audit("Manpower plan line added", f"{data.required_count}", row.id, "manpower_plan")
        await self.session.commit()
        return (await self._plan_reads([row]))[0]

    async def update_plan(
        self, org: uuid.UUID, plan_id: uuid.UUID, data: PlanUpdate, audit: Audit
    ) -> PlanRead:
        row = await self.session.scalar(
            select(ManpowerPlan).where(
                ManpowerPlan.organization_id == org, ManpowerPlan.id == plan_id
            )
        )
        if row is None:
            raise NotFoundError("Plan line not found.")
        changes = data.model_dump(exclude_unset=True)
        if changes.get("required_count", 0) is None:
            raise UnprocessableError("The required headcount cannot be empty.")
        if "start_date" in changes and changes["start_date"] is None:
            raise UnprocessableError("The start date cannot be empty.")
        if "status" in changes and changes["status"] is None:
            raise UnprocessableError("The status cannot be empty.")
        await self._check_place(
            org,
            row.project_id,
            site_id=changes.get("work_site_id"),
            activity_id=changes.get("activity_id"),
            shift_id=changes.get("shift_id"),
        )
        for key, value in changes.items():
            setattr(row, key, value)
        if row.end_date is not None and row.end_date < row.start_date:
            raise UnprocessableError("The end date cannot be before the start date.")
        await audit("Manpower plan line changed", ", ".join(changes), row.id, "manpower_plan")
        await self.session.commit()
        await self.session.refresh(row)
        return (await self._plan_reads([row]))[0]

    def _plan_filters(
        self,
        org: uuid.UUID,
        scope: SiteScope,
        project_id: uuid.UUID | None,
        work_site_id: uuid.UUID | None,
    ) -> list[Any]:
        filters: list[Any] = [ManpowerPlan.organization_id == org]
        if project_id is not None:
            filters.append(ManpowerPlan.project_id == project_id)
        if work_site_id is not None:
            filters.append(ManpowerPlan.work_site_id == work_site_id)
        scoped = _scope_filter(scope, ManpowerPlan.project_id, ManpowerPlan.work_site_id)
        if scoped is not None:
            filters.append(scoped)
        return filters

    async def list_plans(
        self,
        org: uuid.UUID,
        scope: SiteScope,
        *,
        project_id: uuid.UUID | None,
        work_site_id: uuid.UUID | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[PlanRead], int]:
        filters = self._plan_filters(org, scope, project_id, work_site_id)
        if status:
            filters.append(ManpowerPlan.status == status)
        total = int(
            await self.session.scalar(
                select(func.count()).select_from(ManpowerPlan).where(*filters)
            )
            or 0
        )
        rows = (
            await self.session.scalars(
                select(ManpowerPlan)
                .where(*filters)
                .order_by(ManpowerPlan.start_date.desc(), ManpowerPlan.id)
                .limit(limit)
                .offset(offset)
            )
        ).all()
        return await self._plan_reads(rows), total

    async def coverage(
        self,
        org: uuid.UUID,
        scope: SiteScope,
        *,
        on: date,
        project_id: uuid.UUID | None,
        work_site_id: uuid.UUID | None,
        limit: int,
        offset: int,
    ) -> CoverageRead:
        """The active plan lines on ``on``, each against the workers deployed on it (an active
        allocation that day of a worker of that trade and skill) and present that day."""
        filters = [
            *self._plan_filters(org, scope, project_id, work_site_id),
            ManpowerPlan.status == "active",
            ManpowerPlan.start_date <= on,
            or_(ManpowerPlan.end_date.is_(None), ManpowerPlan.end_date >= on),
        ]
        total = int(
            await self.session.scalar(
                select(func.count()).select_from(ManpowerPlan).where(*filters)
            )
            or 0
        )
        plans = (
            await self.session.scalars(
                select(ManpowerPlan)
                .where(*filters)
                .order_by(ManpowerPlan.project_id, ManpowerPlan.trade_id, ManpowerPlan.id)
                .limit(limit)
                .offset(offset)
            )
        ).all()
        projects = {p.project_id for p in plans}
        worker_join = and_(
            ContractorWorker.id == WorkerAllocation.worker_id,
            ContractorWorker.organization_id == WorkerAllocation.organization_id,
        )
        deployed_rows = (
            (
                await self.session.execute(
                    select(
                        WorkerAllocation.project_id,
                        WorkerAllocation.work_site_id,
                        ContractorWorker.trade_id,
                        ContractorWorker.skill_level,
                        func.count(func.distinct(WorkerAllocation.worker_id)),
                    )
                    .join(ContractorWorker, worker_join)
                    .where(
                        WorkerAllocation.organization_id == org,
                        WorkerAllocation.project_id.in_(projects),
                        _current(on),
                    )
                    .group_by(
                        WorkerAllocation.project_id,
                        WorkerAllocation.work_site_id,
                        ContractorWorker.trade_id,
                        ContractorWorker.skill_level,
                    )
                )
            ).all()
            if projects
            else []
        )
        present_rows = (
            (
                await self.session.execute(
                    select(
                        WorkerAttendance.project_id,
                        WorkerAttendance.work_site_id,
                        WorkerAttendance.trade_id,
                        ContractorWorker.skill_level,
                        func.count(func.distinct(WorkerAttendance.worker_id)),
                    )
                    .join(
                        ContractorWorker,
                        and_(
                            ContractorWorker.id == WorkerAttendance.worker_id,
                            ContractorWorker.organization_id == WorkerAttendance.organization_id,
                        ),
                    )
                    .where(
                        WorkerAttendance.organization_id == org,
                        WorkerAttendance.project_id.in_(projects),
                        WorkerAttendance.work_date == on,
                        WorkerAttendance.status.in_(PRESENT),
                    )
                    .group_by(
                        WorkerAttendance.project_id,
                        WorkerAttendance.work_site_id,
                        WorkerAttendance.trade_id,
                        ContractorWorker.skill_level,
                    )
                )
            ).all()
            if projects
            else []
        )

        def matching(plan: ManpowerPlan, groups: Sequence[Any]) -> int:
            wanted = _skill(plan.skill_level)
            return sum(
                int(count)
                for project, site, trade, skill, count in groups
                if project == plan.project_id
                and trade == plan.trade_id
                and (plan.work_site_id is None or site == plan.work_site_id)
                and (wanted is None or _skill(skill) == wanted)
            )

        lines = []
        for read, plan in zip(await self._plan_reads(plans), plans, strict=True):
            deployed = matching(plan, deployed_rows)
            lines.append(
                CoverageLine(
                    **read.model_dump(),
                    deployed=deployed,
                    present=matching(plan, present_rows),
                    shortage=max(plan.required_count - deployed, 0),
                )
            )
        trades = await self._trade_coverage(org, filters, on)
        return CoverageRead(
            on=on,
            required=sum(t.planned for t in trades),
            deployed=sum(t.deployed for t in trades),
            present=sum(t.present for t in trades),
            shortage=sum(t.shortage for t in trades),
            trades=trades,
            items=lines,
            total=total,
            limit=limit,
            offset=offset,
        )

    async def _trade_coverage(
        self, org: uuid.UUID, plan_filters: list[Any], on: date
    ) -> list[TradeCoverage]:
        """Per trade, over every plan line matching ``plan_filters``: the headcount planned, and
        the distinct workers deployed and present who match at least one of those lines. A worker
        matching two overlapping lines (a project-wide line and a site line) counts once."""

        def matches_a_line(project: Any, site: Any, trade: Any) -> Any:
            return (
                select(ManpowerPlan.id)
                .where(
                    *plan_filters,
                    ManpowerPlan.project_id == project,
                    ManpowerPlan.trade_id == trade,
                    or_(ManpowerPlan.work_site_id.is_(None), ManpowerPlan.work_site_id == site),
                    or_(
                        ManpowerPlan.skill_level.is_(None),
                        func.lower(func.trim(ManpowerPlan.skill_level))
                        == func.lower(func.trim(ContractorWorker.skill_level)),
                    ),
                )
                .exists()
            )

        planned = dict(
            (
                await self.session.execute(
                    select(ManpowerPlan.trade_id, func.sum(ManpowerPlan.required_count))
                    .where(*plan_filters)
                    .group_by(ManpowerPlan.trade_id)
                )
            ).all()
        )
        if not planned:
            return []
        deployed = dict(
            (
                await self.session.execute(
                    select(
                        ContractorWorker.trade_id,
                        func.count(func.distinct(WorkerAllocation.worker_id)),
                    )
                    .join(
                        ContractorWorker,
                        and_(
                            ContractorWorker.id == WorkerAllocation.worker_id,
                            ContractorWorker.organization_id == WorkerAllocation.organization_id,
                        ),
                    )
                    .where(
                        WorkerAllocation.organization_id == org,
                        _current(on),
                        matches_a_line(
                            WorkerAllocation.project_id,
                            WorkerAllocation.work_site_id,
                            ContractorWorker.trade_id,
                        ),
                    )
                    .group_by(ContractorWorker.trade_id)
                )
            ).all()
        )
        present = dict(
            (
                await self.session.execute(
                    select(
                        WorkerAttendance.trade_id,
                        func.count(func.distinct(WorkerAttendance.worker_id)),
                    )
                    .join(
                        ContractorWorker,
                        and_(
                            ContractorWorker.id == WorkerAttendance.worker_id,
                            ContractorWorker.organization_id == WorkerAttendance.organization_id,
                        ),
                    )
                    .where(
                        WorkerAttendance.organization_id == org,
                        WorkerAttendance.work_date == on,
                        WorkerAttendance.status.in_(PRESENT),
                        matches_a_line(
                            WorkerAttendance.project_id,
                            WorkerAttendance.work_site_id,
                            WorkerAttendance.trade_id,
                        ),
                    )
                    .group_by(WorkerAttendance.trade_id)
                )
            ).all()
        )
        names = await self._names(Trade, planned)
        return sorted(
            (
                TradeCoverage(
                    trade_id=trade_id,
                    trade_name=names.get(trade_id, ""),
                    planned=int(count),
                    deployed=int(deployed.get(trade_id, 0)),
                    present=int(present.get(trade_id, 0)),
                    shortage=max(int(count) - int(deployed.get(trade_id, 0)), 0),
                )
                for trade_id, count in planned.items()
            ),
            key=lambda t: t.trade_name,
        )

    async def plan_projects(self, org: uuid.UUID, scope: SiteScope) -> list[SiteOption]:
        """The projects the caller may plan or request for (every project for HR)."""
        filters: list[Any] = [Project.organization_id == org]
        allowed = scope.project_ids()
        if allowed is not None:
            filters.append(Project.id.in_(allowed))
        rows = await self.session.execute(
            select(Project.id, Project.name).where(*filters).order_by(Project.name).limit(200)
        )
        return [SiteOption(id=row_id, name=name) for row_id, name in rows.all()]

    async def plan_options(
        self, org: uuid.UUID, scope: SiteScope, project_id: uuid.UUID
    ) -> PlanOptions:
        """The sites, activities and shifts a plan line or request of ``project_id`` can name."""
        if not scope.allows(project_id):
            raise NotFoundError("Project not found.")
        sites = (
            await self.session.scalars(
                select(WorkSite)
                .where(
                    WorkSite.organization_id == org,
                    WorkSite.project_id == project_id,
                    WorkSite.is_active.is_(True),
                )
                .order_by(WorkSite.name)
                .limit(200)
            )
        ).all()
        activities = (
            await self.session.scalars(
                select(ConstructionActivity)
                .where(
                    ConstructionActivity.organization_id == org,
                    ConstructionActivity.project_id == project_id,
                    ConstructionActivity.status == "active",
                )
                .order_by(ConstructionActivity.code)
                .limit(500)
            )
        ).all()
        shifts = (
            await self.session.scalars(
                select(HrmsShift)
                .where(HrmsShift.organization_id == org, HrmsShift.status == "active")
                .order_by(HrmsShift.name)
                .limit(100)
            )
        ).all()
        return PlanOptions(
            sites=[
                SiteOption(id=site.id, name=site.name)
                for site in sites
                if _in_scope(scope, project_id, site.id)
            ],
            activities=[ActivityOption(id=a.id, code=a.code, name=a.name) for a in activities],
            shifts=[SiteOption(id=shift.id, name=shift.name) for shift in shifts],
        )

    # ---- manpower requisitions -----------------------------------------------------------------

    async def _requisition(self, org: uuid.UUID, requisition_id: uuid.UUID) -> ManpowerRequisition:
        row = await self.session.scalar(
            select(ManpowerRequisition)
            .where(
                ManpowerRequisition.organization_id == org,
                ManpowerRequisition.id == requisition_id,
            )
            .with_for_update()
        )
        if row is None:
            raise NotFoundError("Manpower request not found.")
        return row

    async def create_requisition(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        scope: SiteScope,
        data: RequisitionCreate,
        audit: Audit,
        *,
        planner: bool,
    ) -> RequisitionRead:
        if not _in_scope(scope, data.project_id, data.work_site_id):
            raise ForbiddenError("You can request manpower only for your own sites.")
        await self._check_place(
            org,
            data.project_id,
            site_id=data.work_site_id,
            activity_id=data.activity_id,
            trade_id=data.trade_id,
        )
        if data.needed_from < today():
            raise UnprocessableError("Workers cannot be requested for a date in the past.")
        row = ManpowerRequisition(
            organization_id=org, requested_by_account=account_id, **data.model_dump()
        )
        self.session.add(row)
        await self.session.flush()
        await audit(
            "Manpower requested",
            f"{data.required_count} from {data.needed_from}",
            row.id,
            "manpower_requisition",
        )
        await tell_hr(
            self.session,
            org,
            PLANNER,
            kind="manpower_requested",
            title="Manpower requested",
            body=f"{data.required_count} workers from {data.needed_from} ({data.priority})",
            link="/hrms/workforce?tab=requisitions",
            key=event_key("manpower-requested", row.id),
            project_id=row.project_id,
            actor=account_id,
        )
        await self.session.commit()
        return (await self._requisition_reads([row], Viewer(account_id, planner)))[0]

    async def list_requisitions(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        scope: SiteScope,
        *,
        project_id: uuid.UUID | None,
        status: str | None,
        planner: bool,
        limit: int,
        offset: int,
    ) -> tuple[list[RequisitionRead], int]:
        filters: list[Any] = [ManpowerRequisition.organization_id == org]
        if project_id is not None:
            filters.append(ManpowerRequisition.project_id == project_id)
        if status:
            filters.append(ManpowerRequisition.status == status)
        scoped = _scope_filter(
            scope, ManpowerRequisition.project_id, ManpowerRequisition.work_site_id
        )
        if scoped is not None:
            filters.append(or_(scoped, ManpowerRequisition.requested_by_account == account_id))
        total = int(
            await self.session.scalar(
                select(func.count()).select_from(ManpowerRequisition).where(*filters)
            )
            or 0
        )
        rows = (
            await self.session.scalars(
                select(ManpowerRequisition)
                .where(*filters)
                .order_by(ManpowerRequisition.created_at.desc(), ManpowerRequisition.id)
                .limit(limit)
                .offset(offset)
            )
        ).all()
        return await self._requisition_reads(rows, Viewer(account_id, planner)), total

    async def decide_requisition(
        self,
        caller: ModuleCaller,
        requisition_id: uuid.UUID,
        data: RequisitionDecision,
        audit: Audit,
    ) -> RequisitionRead:
        org = caller.organization_id
        row = await self._requisition(org, requisition_id)
        planner = caller.can(PLANNER)
        viewer = Viewer(caller.account_id, planner)
        now = datetime.now(UTC)
        if data.decision == "cancel":
            if not planner and row.requested_by_account != caller.account_id:
                raise NotFoundError("Manpower request not found.")
            if row.status not in ("pending", "approved"):
                raise ConflictError(f"This request is already {row.status}.")
            row.status = "cancelled"
            if data.note:
                row.decision_note = data.note
            await audit(
                "Manpower request cancelled", data.note or "", row.id, "manpower_requisition"
            )
            await self.session.commit()
            return (await self._requisition_reads([row], viewer))[0]
        if not planner:
            raise ForbiddenError("Only HR decides manpower requests.")
        if data.decision == "fulfil":
            if row.status != "approved":
                raise ConflictError("Only an approved request can be marked fulfilled.")
            row.status = "fulfilled"
            row.fulfilled_by_account = caller.account_id
            row.fulfilled_at = now
            if data.note:
                row.decision_note = data.note
            outcome = "fulfilled"
        else:
            if row.status != "pending":
                raise ConflictError(f"This request was already {row.status}.")
            outcome = "approved" if data.decision == "approve" else "rejected"
            row.status = outcome
            row.decided_by_account = caller.account_id
            row.decided_at = now
            row.decision_note = data.note
        await audit(f"Manpower request {outcome}", data.note or "", row.id, "manpower_requisition")
        await tell_site_managers(
            self.session,
            org,
            row.project_id,
            work_site_ids=(row.work_site_id,),
            kind=f"manpower_{outcome}",
            title=f"Manpower request {outcome}",
            body=data.note,
            link="/hrms/site/manpower",
            key=event_key(f"manpower-{outcome}", row.id),
            actor=caller.account_id,
        )
        await self.session.commit()
        return (await self._requisition_reads([row], viewer))[0]

    # ---- worker transfers ----------------------------------------------------------------------

    async def deployed_workers(
        self,
        org: uuid.UUID,
        scope: SiteScope,
        *,
        project_id: uuid.UUID | None,
        limit: int,
        offset: int,
    ) -> tuple[list[DeployedWorker], int]:
        """Workers deployed today or later in the caller's scope: what a transfer can move."""
        on = today()
        open_transfer = aliased(WorkerTransfer)
        filters: list[Any] = [
            WorkerAllocation.organization_id == org,
            WorkerAllocation.status == "active",
            or_(WorkerAllocation.end_date.is_(None), WorkerAllocation.end_date >= on),
            # A transfer starts from a site; deployments without one cannot be moved.
            WorkerAllocation.work_site_id.is_not(None),
        ]
        if project_id is not None:
            filters.append(WorkerAllocation.project_id == project_id)
        scoped = _scope_filter(scope, WorkerAllocation.project_id, WorkerAllocation.work_site_id)
        if scoped is not None:
            filters.append(scoped)
        total = int(
            await self.session.scalar(
                select(func.count()).select_from(WorkerAllocation).where(*filters)
            )
            or 0
        )
        rows = (
            await self.session.execute(
                select(
                    WorkerAllocation,
                    ContractorWorker.worker_code,
                    ContractorWorker.full_name,
                    ContractorWorker.contractor_id,
                    Trade.name,
                    ContractorWorker.custom_trade_name,
                    ContractorWorkOrder.work_order_no,
                    open_transfer.id,
                )
                .join(
                    ContractorWorker,
                    and_(
                        ContractorWorker.id == WorkerAllocation.worker_id,
                        ContractorWorker.organization_id == WorkerAllocation.organization_id,
                    ),
                )
                .outerjoin(
                    Trade,
                    and_(
                        Trade.id == ContractorWorker.trade_id,
                        Trade.organization_id == ContractorWorker.organization_id,
                    ),
                )
                .join(
                    ContractorWorkOrder,
                    and_(
                        ContractorWorkOrder.id == WorkerAllocation.work_order_id,
                        ContractorWorkOrder.organization_id == WorkerAllocation.organization_id,
                    ),
                )
                .outerjoin(
                    open_transfer,
                    and_(
                        open_transfer.organization_id == WorkerAllocation.organization_id,
                        open_transfer.from_allocation_id == WorkerAllocation.id,
                        open_transfer.status == "requested",
                    ),
                )
                .where(*filters)
                .order_by(ContractorWorker.full_name, WorkerAllocation.id)
                .limit(limit)
                .offset(offset)
            )
        ).all()
        allocations = [r[0] for r in rows]
        projects = await self._names(Project, (a.project_id for a in allocations))
        sites = await self._names(WorkSite, (a.work_site_id for a in allocations))
        items = [
            DeployedWorker(
                allocation_id=a.id,
                worker_id=a.worker_id,
                worker_code=code,
                worker_name=name,
                contractor_id=contractor,
                trade_name=trade or custom or "",
                project_id=a.project_id,
                project_name=projects.get(a.project_id, ""),
                work_site_id=a.work_site_id,
                work_site_name=sites.get(a.work_site_id) if a.work_site_id else None,
                work_order_id=a.work_order_id,
                work_order_no=order_no,
                start_date=a.start_date,
                end_date=a.end_date,
                transfer_open=transfer is not None,
            )
            for a, code, name, contractor, trade, custom, order_no, transfer in rows
        ]
        return items, total

    async def transfer_targets(
        self, org: uuid.UUID, scope: SiteScope, allocation_id: uuid.UUID
    ) -> list[TransferTarget]:
        """The active work orders of the worker's contractor, with the sites of each project."""
        allocation = await self._allocation_in_scope(org, scope, allocation_id)
        worker = await self._worker(org, allocation.worker_id)
        orders = (
            await self.session.execute(
                select(ContractorWorkOrder, Project.name)
                .join(
                    Project,
                    and_(
                        Project.id == ContractorWorkOrder.project_id,
                        Project.organization_id == ContractorWorkOrder.organization_id,
                    ),
                )
                .where(
                    ContractorWorkOrder.organization_id == org,
                    ContractorWorkOrder.contractor_id == worker.contractor_id,
                    ContractorWorkOrder.status == "active",
                    or_(
                        ContractorWorkOrder.end_date.is_(None),
                        ContractorWorkOrder.end_date >= today(),
                    ),
                )
                .order_by(ContractorWorkOrder.work_order_no)
                .limit(100)
            )
        ).all()
        project_ids = {o.project_id for o, _ in orders}
        sites: dict[uuid.UUID, list[SiteOption]] = defaultdict(list)
        if project_ids:
            for site in (
                await self.session.scalars(
                    select(WorkSite)
                    .where(
                        WorkSite.organization_id == org,
                        WorkSite.project_id.in_(project_ids),
                        WorkSite.is_active.is_(True),
                    )
                    .order_by(WorkSite.name)
                    .limit(500)
                )
            ).all():
                sites[site.project_id].append(SiteOption(id=site.id, name=site.name))
        return [
            TransferTarget(
                work_order_id=o.id,
                work_order_no=o.work_order_no,
                project_id=o.project_id,
                project_name=project_name,
                start_date=o.start_date,
                end_date=o.end_date,
                sites=sites.get(o.project_id, []),
            )
            for o, project_name in orders
        ]

    async def _allocation_in_scope(
        self, org: uuid.UUID, scope: SiteScope, allocation_id: uuid.UUID, *, lock: bool = False
    ) -> WorkerAllocation:
        statement = select(WorkerAllocation).where(
            WorkerAllocation.organization_id == org, WorkerAllocation.id == allocation_id
        )
        allocation = await self.session.scalar(statement.with_for_update() if lock else statement)
        if allocation is None or not _in_scope(
            scope, allocation.project_id, allocation.work_site_id
        ):
            raise NotFoundError("Deployment not found.")
        return allocation

    async def _worker(self, org: uuid.UUID, worker_id: uuid.UUID) -> ContractorWorker:
        worker = await self.session.scalar(
            select(ContractorWorker).where(
                ContractorWorker.organization_id == org, ContractorWorker.id == worker_id
            )
        )
        if worker is None:
            raise NotFoundError("Worker not found.")
        return worker

    async def _check_move(
        self,
        org: uuid.UUID,
        allocation: WorkerAllocation,
        work_order_id: uuid.UUID,
        site_id: uuid.UUID,
        effective: date,
    ) -> tuple[ContractorWorker, ContractorWorkOrder]:
        """Every rule a transfer must meet, checked on request and again on approval."""
        if allocation.work_site_id is None:
            raise UnprocessableError(
                "This deployment names no site. Set the worker's site before transferring them."
            )
        if effective < today():
            raise UnprocessableError("A transfer cannot take effect in the past.")
        if (
            allocation.status != "active"
            or effective < allocation.start_date
            or (allocation.end_date is not None and allocation.end_date < effective)
        ):
            raise ConflictError("The worker is not deployed here on the transfer date.")
        worker = await self._worker(org, allocation.worker_id)
        if worker.status != "active":
            raise UnprocessableError("Only a verified, active worker can be transferred.")
        order = await self.session.scalar(
            select(ContractorWorkOrder).where(
                ContractorWorkOrder.organization_id == org,
                ContractorWorkOrder.id == work_order_id,
            )
        )
        if order is None:
            raise NotFoundError("Work order not found.")
        if order.status != "active" or order.contractor_id != worker.contractor_id:
            raise UnprocessableError(
                "A worker can move only to an active work order of the same contractor."
            )
        if effective < order.start_date or (
            order.end_date is not None and effective > order.end_date
        ):
            raise UnprocessableError("The transfer date is outside the work order's dates.")
        site = await self.session.scalar(
            select(WorkSite).where(WorkSite.organization_id == org, WorkSite.id == site_id)
        )
        if site is None or site.project_id != order.project_id or not site.is_active:
            raise UnprocessableError("The site does not belong to the work order's project.")
        if order.id == allocation.work_order_id and site_id == allocation.work_site_id:
            raise UnprocessableError("The worker is already deployed there.")
        return worker, order

    async def request_transfer(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        scope: SiteScope,
        data: TransferCreate,
        audit: Audit,
        *,
        planner: bool,
    ) -> TransferRead:
        allocation = await self._allocation_in_scope(org, scope, data.from_allocation_id)
        worker, order = await self._check_move(
            org, allocation, data.to_work_order_id, data.to_site_id, data.effective_date
        )
        row = WorkerTransfer(
            organization_id=org,
            worker_id=worker.id,
            from_allocation_id=allocation.id,
            from_project_id=allocation.project_id,
            from_site_id=allocation.work_site_id,
            to_project_id=order.project_id,
            to_site_id=data.to_site_id,
            to_work_order_id=order.id,
            effective_date=data.effective_date,
            reason=data.reason,
            status="requested",
            requested_by_account=account_id,
        )
        try:
            self.session.add(row)
            await self.session.flush()
            await audit(
                "Worker transfer requested",
                f"{worker.worker_code} to {order.work_order_no} from {data.effective_date}",
                row.id,
                "worker_transfer",
            )
            await tell_hr(
                self.session,
                org,
                PLANNER,
                kind="transfer_requested",
                title="Worker transfer requested",
                body=f"{worker.worker_code} to {order.work_order_no} from {data.effective_date}",
                link="/hrms/workforce?tab=transfers",
                key=event_key("transfer-requested", row.id),
                project_id=row.from_project_id,
                actor=account_id,
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("A transfer is already open for this worker.") from exc
        return (await self._transfer_reads([row], Viewer(account_id, planner)))[0]

    async def list_transfers(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        scope: SiteScope,
        *,
        status: str | None,
        planner: bool,
        limit: int,
        offset: int,
    ) -> tuple[list[TransferRead], int]:
        filters: list[Any] = [WorkerTransfer.organization_id == org]
        if status:
            filters.append(WorkerTransfer.status == status)
        source = _scope_filter(scope, WorkerTransfer.from_project_id, WorkerTransfer.from_site_id)
        if source is not None:
            target = _scope_filter(scope, WorkerTransfer.to_project_id, WorkerTransfer.to_site_id)
            if target is None:  # never: both come from the same restricted scope
                target = false()
            filters.append(or_(source, target, WorkerTransfer.requested_by_account == account_id))
        total = int(
            await self.session.scalar(
                select(func.count()).select_from(WorkerTransfer).where(*filters)
            )
            or 0
        )
        rows = (
            await self.session.scalars(
                select(WorkerTransfer)
                .where(*filters)
                .order_by(WorkerTransfer.created_at.desc(), WorkerTransfer.id)
                .limit(limit)
                .offset(offset)
            )
        ).all()
        return await self._transfer_reads(rows, Viewer(account_id, planner)), total

    async def _tell_transfer(self, org: uuid.UUID, row: WorkerTransfer, outcome: str) -> None:
        """Tell the managers of the source and target sites (one message per person)."""
        key = event_key(f"transfer-{outcome}", row.id)
        sites_by_project: dict[uuid.UUID, set[uuid.UUID]] = {}
        for project_id, site_id in (
            (row.from_project_id, row.from_site_id),
            (row.to_project_id, row.to_site_id),
        ):
            sites_by_project.setdefault(project_id, set()).add(site_id)
        for project_id, site_ids in sites_by_project.items():
            await tell_site_managers(
                self.session,
                org,
                project_id,
                work_site_ids=site_ids,
                kind=f"transfer_{outcome}",
                title=f"Worker transfer {outcome}",
                body=row.decision_note,
                link="/hrms/site/transfers",
                key=key,
                actor=row.decided_by_account,
            )

    async def decide_transfer(
        self,
        caller: ModuleCaller,
        transfer_id: uuid.UUID,
        data: TransferDecision,
        audit: Audit,
    ) -> TransferRead:
        org = caller.organization_id
        row = await self.session.scalar(
            select(WorkerTransfer)
            .where(WorkerTransfer.organization_id == org, WorkerTransfer.id == transfer_id)
            .with_for_update()
        )
        planner = caller.can(PLANNER)
        viewer = Viewer(caller.account_id, planner)
        if row is None or (
            data.decision == "cancel"
            and not planner
            and row.requested_by_account != caller.account_id
        ):
            raise NotFoundError("Transfer not found.")
        if data.decision != "cancel" and not planner:
            raise ForbiddenError("Only HR decides worker transfers.")
        if row.status != "requested":
            raise ConflictError(f"This transfer was already {row.status}.")
        row.decided_by_account = caller.account_id
        row.decided_at = datetime.now(UTC)
        row.decision_note = data.note
        if data.decision == "cancel":
            row.status = "cancelled"
            await audit("Worker transfer cancelled", data.note or "", row.id, "worker_transfer")
            await self.session.commit()
            return (await self._transfer_reads([row], viewer))[0]
        if data.decision == "reject":
            row.status = "rejected"
            await audit("Worker transfer rejected", data.note or "", row.id, "worker_transfer")
            await self._tell_transfer(org, row, "rejected")
            await self.session.commit()
            return (await self._transfer_reads([row], viewer))[0]

        allocation = await self._allocation_in_scope(
            org, SiteScope(None), row.from_allocation_id, lock=True
        )
        _, order = await self._check_move(
            org, allocation, row.to_work_order_id, row.to_site_id, row.effective_date
        )
        if order.id != allocation.work_order_id and order.authorised_manpower:
            deployed = int(
                await self.session.scalar(
                    select(func.count())
                    .select_from(WorkerAllocation)
                    .where(
                        WorkerAllocation.organization_id == org,
                        WorkerAllocation.work_order_id == order.id,
                        WorkerAllocation.status == "active",
                        or_(
                            WorkerAllocation.end_date.is_(None),
                            WorkerAllocation.end_date >= row.effective_date,
                        ),
                    )
                )
                or 0
            )
            if deployed >= order.authorised_manpower:
                raise UnprocessableError(
                    "The target work order's authorised manpower is already allocated."
                )
        # 1. End the old deployment the day before the transfer. When the transfer starts on or
        #    before the old start, or today, the old row stops being active instead.
        previous_end = allocation.end_date
        allocation.end_date = max(allocation.start_date, row.effective_date - timedelta(days=1))
        if row.effective_date <= allocation.start_date or row.effective_date <= today():
            allocation.status = "ended"
        try:
            # 2. Send that UPDATE first, so the exclusion constraint sees the shortened range.
            await self.session.flush()
            # 3. Then start the new deployment on the transfer date, in the same transaction.
            #    (_check_move already refused a transfer after either end date.)
            end = previous_end if order.id == allocation.work_order_id else order.end_date
            new = WorkerAllocation(
                organization_id=org,
                project_id=order.project_id,
                worker_id=row.worker_id,
                work_order_id=order.id,
                work_site_id=row.to_site_id,
                shift_id=allocation.shift_id,
                start_date=row.effective_date,
                end_date=end,
                status="active",
            )
            self.session.add(new)
            await self.session.flush()
            row.to_allocation_id = new.id
            row.status = "approved"
            await audit("Worker transfer approved", data.note or "", row.id, "worker_transfer")
            await self._tell_transfer(org, row, "approved")
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(
                "The worker already has another deployment on those dates."
            ) from exc
        return (await self._transfer_reads([row], viewer))[0]
