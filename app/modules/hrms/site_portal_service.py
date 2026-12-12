"""Read side of the Site Manager portal: where I work, what today looks like, and the pick-lists
the attendance screens need. Writes go through ``SiteService``: one set of attendance rules."""

import calendar
import uuid
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, distinct, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.modules.hrms.billing_models import ContractorInvoice
from app.modules.hrms.labour_safety_models import LabourContractor, MusterRoll, SafetyIncident
from app.modules.hrms.models import WorkSite
from app.modules.hrms.ops_models import HrmsShift
from app.modules.hrms.scope import SiteScope
from app.modules.hrms.site_models import (
    ConstructionActivity,
    SiteAssignment,
    SiteLocation,
    WorkerAttendance,
)
from app.modules.hrms.site_portal_schemas import (
    ActivityOption,
    AttendanceException,
    AttendanceOptions,
    LocationOption,
    MonthlyContractor,
    MonthlyMuster,
    MonthlyWorker,
    OvertimeRegister,
    OvertimeRow,
    ShiftOption,
    SiteHomeSummary,
    SiteOption,
    SiteScopeAssignment,
    SiteScopeRead,
    WorkerOption,
)
from app.modules.hrms.site_service import OVERTIME_HR_THRESHOLD
from app.modules.hrms.workforce_models import (
    ContractorWorker,
    ContractorWorkOrder,
    Trade,
    WorkerAllocation,
    WorkerReplacement,
)
from app.modules.projects.models import Project


def _on(day: date) -> Any:
    """Allocations that cover ``day``."""
    return and_(
        WorkerAllocation.status == "active",
        WorkerAllocation.start_date <= day,
        or_(WorkerAllocation.end_date.is_(None), WorkerAllocation.end_date >= day),
    )


class SitePortalService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # ---- where I work --------------------------------------------------------------------------

    async def my_scope(self, org: uuid.UUID, account_id: uuid.UUID, as_of: date) -> SiteScopeRead:
        rows = await self.session.execute(
            select(SiteAssignment, Project, WorkSite)
            .join(Project, Project.id == SiteAssignment.project_id)
            .outerjoin(WorkSite, WorkSite.id == SiteAssignment.work_site_id)
            .where(
                SiteAssignment.organization_id == org,
                SiteAssignment.account_id == account_id,
                SiteAssignment.status == "active",
                SiteAssignment.valid_from <= as_of,
                or_(SiteAssignment.valid_to.is_(None), SiteAssignment.valid_to >= as_of),
            )
            .order_by(Project.code, WorkSite.name, SiteAssignment.role)
        )
        return SiteScopeRead(
            as_of=as_of,
            assignments=[
                SiteScopeAssignment(
                    project_id=a.project_id,
                    project_code=project.code,
                    project_name=project.name,
                    site_id=a.work_site_id,
                    site_name=site.name if site is not None else None,
                    role=a.role,
                    valid_from=a.valid_from,
                    valid_to=a.valid_to,
                )
                for a, project, site in rows
            ],
        )

    # ---- today ---------------------------------------------------------------------------------

    @staticmethod
    def _projects(scope: SiteScope, column: Any) -> list[Any]:
        projects = scope.project_ids()
        return [] if projects is None else [column.in_(projects)]

    async def home_summary(
        self, org: uuid.UUID, scope: SiteScope, work_date: date
    ) -> SiteHomeSummary:
        attendance = [
            WorkerAttendance.organization_id == org,
            WorkerAttendance.work_date == work_date,
            *self._projects(scope, WorkerAttendance.project_id),
        ]
        row = (
            await self.session.execute(
                select(
                    func.count(),
                    func.count().filter(WorkerAttendance.status == "present"),
                    func.count().filter(WorkerAttendance.status == "absent"),
                    func.count().filter(WorkerAttendance.status == "half_day"),
                    func.count().filter(WorkerAttendance.overtime_state == "pending_hr"),
                    func.count().filter(
                        and_(
                            WorkerAttendance.status.in_(("present", "half_day")),
                            WorkerAttendance.check_in_at.is_not(None),
                            WorkerAttendance.check_out_at.is_(None),
                        )
                    ),
                ).where(*attendance)
            )
        ).one()
        deployed = await self._deployed(org, scope, work_date)
        marked = int(
            await self.session.scalar(
                select(func.count(distinct(WorkerAttendance.worker_id))).where(*attendance)
            )
            or 0
        )
        not_marked = len(await self.unmarked(org, scope, work_date))
        musters = [
            MusterRoll.organization_id == org,
            MusterRoll.source == "generated",
            *self._projects(scope, MusterRoll.project_id),
        ]

        async def count(statement: Any) -> int:
            return int(await self.session.scalar(statement) or 0)

        planned = int(
            await self.session.scalar(
                select(func.coalesce(func.sum(ContractorWorkOrder.authorised_manpower), 0)).where(
                    ContractorWorkOrder.organization_id == org,
                    ContractorWorkOrder.status == "active",
                    ContractorWorkOrder.start_date <= work_date,
                    or_(
                        ContractorWorkOrder.end_date.is_(None),
                        ContractorWorkOrder.end_date >= work_date,
                    ),
                    *self._projects(scope, ContractorWorkOrder.project_id),
                )
            )
            or 0
        )
        active_contractors = await count(
            select(func.count(distinct(ContractorWorkOrder.contractor_id)))
            .select_from(ContractorWorkOrder)
            .where(
                ContractorWorkOrder.organization_id == org,
                ContractorWorkOrder.status == "active",
                *self._projects(scope, ContractorWorkOrder.project_id),
            )
        )
        open_safety = await count(
            select(func.count())
            .select_from(SafetyIncident)
            .where(
                SafetyIncident.organization_id == org,
                SafetyIncident.status != "closed",
                *self._projects(scope, SafetyIncident.project_id),
            )
        )

        return SiteHomeSummary(
            work_date=work_date,
            deployed_workers=deployed,
            planned_manpower=planned,
            deployed_manpower=deployed,
            manpower_shortage=max(planned - deployed, 0),
            active_contractors=active_contractors,
            open_safety_issues=open_safety,
            attendance_recorded=int(row[0] or 0),
            present=int(row[1] or 0),
            absent=int(row[2] or 0),
            half_day=int(row[3] or 0),
            not_yet_marked=max(deployed - marked, 0),
            overtime_pending_hr=int(row[4] or 0),
            attendance_exceptions=not_marked + int(row[5] or 0),
            musters_to_submit=await count(
                select(func.count())
                .select_from(MusterRoll)
                .where(*musters, MusterRoll.status == "draft")
            ),
            musters_returned=await count(
                select(func.count())
                .select_from(MusterRoll)
                .where(*musters, MusterRoll.status == "returned")
            ),
            replacements_open=await count(
                select(func.count())
                .select_from(WorkerReplacement)
                .where(
                    WorkerReplacement.organization_id == org,
                    WorkerReplacement.status == "requested",
                    *self._projects(scope, WorkerReplacement.project_id),
                )
            ),
            invoices_to_verify=await count(
                select(func.count())
                .select_from(ContractorInvoice)
                .join(
                    ContractorWorkOrder,
                    and_(
                        ContractorWorkOrder.id == ContractorInvoice.work_order_id,
                        ContractorWorkOrder.organization_id == ContractorInvoice.organization_id,
                    ),
                )
                .where(
                    ContractorInvoice.organization_id == org,
                    ContractorInvoice.status == "submitted",
                    *self._projects(scope, ContractorWorkOrder.project_id),
                )
            ),
        )

    async def _deployed(self, org: uuid.UUID, scope: SiteScope, day: date) -> int:
        return int(
            await self.session.scalar(
                select(func.count(distinct(WorkerAllocation.worker_id)))
                .join(
                    ContractorWorker,
                    and_(
                        ContractorWorker.id == WorkerAllocation.worker_id,
                        ContractorWorker.organization_id == WorkerAllocation.organization_id,
                    ),
                )
                .where(
                    WorkerAllocation.organization_id == org,
                    ContractorWorker.status == "active",
                    _on(day),
                    *self._projects(scope, WorkerAllocation.project_id),
                )
            )
            or 0
        )

    async def unmarked(self, org: uuid.UUID, scope: SiteScope, day: date) -> Sequence[Any]:
        """Deployed workers with no attendance record for ``day``."""
        marked = exists().where(
            WorkerAttendance.organization_id == WorkerAllocation.organization_id,
            WorkerAttendance.worker_id == WorkerAllocation.worker_id,
            WorkerAttendance.work_date == day,
        )
        rows = await self.session.execute(
            select(
                WorkerAllocation, ContractorWorker, LabourContractor, ContractorWorkOrder, Project
            )
            .join(
                ContractorWorker,
                and_(
                    ContractorWorker.id == WorkerAllocation.worker_id,
                    ContractorWorker.organization_id == WorkerAllocation.organization_id,
                ),
            )
            .join(
                LabourContractor,
                and_(
                    LabourContractor.id == ContractorWorker.contractor_id,
                    LabourContractor.organization_id == ContractorWorker.organization_id,
                ),
            )
            .join(
                ContractorWorkOrder,
                and_(
                    ContractorWorkOrder.id == WorkerAllocation.work_order_id,
                    ContractorWorkOrder.organization_id == WorkerAllocation.organization_id,
                ),
            )
            .join(Project, Project.id == WorkerAllocation.project_id)
            .where(
                WorkerAllocation.organization_id == org,
                ContractorWorker.status == "active",
                _on(day),
                ~marked,
                *self._projects(scope, WorkerAllocation.project_id),
            )
            .order_by(Project.name, ContractorWorker.worker_code)
            .limit(300)
        )
        return [r for r in rows.all() if scope.allows(r[0].project_id, r[0].work_site_id)]

    async def exceptions(
        self, org: uuid.UUID, scope: SiteScope, day: date
    ) -> list[AttendanceException]:
        out: list[AttendanceException] = []
        for _allocation, worker, contractor, order, project in await self.unmarked(org, scope, day):
            out.append(
                AttendanceException(
                    kind="not_marked",
                    work_date=day,
                    project_id=project.id,
                    project_name=project.name,
                    worker_id=worker.id,
                    worker_code=worker.worker_code,
                    worker_name=worker.full_name,
                    contractor_name=contractor.name,
                    work_order_no=order.work_order_no,
                )
            )
        open_ended = await self.session.execute(
            select(
                WorkerAttendance, ContractorWorker, LabourContractor, ContractorWorkOrder, Project
            )
            .join(
                ContractorWorker,
                and_(
                    ContractorWorker.id == WorkerAttendance.worker_id,
                    ContractorWorker.organization_id == WorkerAttendance.organization_id,
                ),
            )
            .join(
                LabourContractor,
                and_(
                    LabourContractor.id == WorkerAttendance.contractor_id,
                    LabourContractor.organization_id == WorkerAttendance.organization_id,
                ),
            )
            .join(
                ContractorWorkOrder,
                and_(
                    ContractorWorkOrder.id == WorkerAttendance.work_order_id,
                    ContractorWorkOrder.organization_id == WorkerAttendance.organization_id,
                ),
            )
            .join(Project, Project.id == WorkerAttendance.project_id)
            .where(
                WorkerAttendance.organization_id == org,
                WorkerAttendance.work_date == day,
                WorkerAttendance.status.in_(("present", "half_day")),
                WorkerAttendance.check_in_at.is_not(None),
                WorkerAttendance.check_out_at.is_(None),
                WorkerAttendance.state == "recorded",
                *self._projects(scope, WorkerAttendance.project_id),
            )
            .order_by(ContractorWorker.worker_code)
            .limit(300)
        )
        for record, worker, contractor, order, project in open_ended.all():
            if not scope.allows(record.project_id, record.work_site_id):
                continue
            out.append(
                AttendanceException(
                    kind="missing_check_out",
                    work_date=day,
                    project_id=project.id,
                    project_name=project.name,
                    worker_id=worker.id,
                    worker_code=worker.worker_code,
                    worker_name=worker.full_name,
                    contractor_name=contractor.name,
                    work_order_no=order.work_order_no,
                    attendance_id=record.id,
                )
            )
        return out

    # ---- pick-lists ----------------------------------------------------------------------------

    async def options(
        self,
        org: uuid.UUID,
        scope: SiteScope,
        project_id: uuid.UUID,
        work_date: date,
        work_site_id: uuid.UUID | None,
    ) -> AttendanceOptions:
        if not scope.allows(project_id):
            raise NotFoundError("The requested project is outside your active assignment.")
        site_rows = (
            await self.session.scalars(
                select(WorkSite)
                .where(
                    WorkSite.organization_id == org,
                    WorkSite.project_id == project_id,
                    WorkSite.is_active.is_(True),
                )
                .order_by(WorkSite.name)
            )
        ).all()
        sites = [s for s in site_rows if scope.allows(project_id, s.id)]
        if work_site_id is not None and not any(s.id == work_site_id for s in sites):
            raise NotFoundError("The requested site is outside your active assignment.")
        shifts = (
            await self.session.scalars(
                select(HrmsShift)
                .where(HrmsShift.organization_id == org, HrmsShift.status == "active")
                .order_by(HrmsShift.name)
            )
        ).all()
        workers: list[WorkerOption] = []
        locations: list[LocationOption] = []
        activities: list[ActivityOption] = []
        if work_site_id is not None:
            rows = await self.session.execute(
                select(
                    ContractorWorker,
                    Trade,
                    LabourContractor,
                    ContractorWorkOrder,
                    HrmsShift,
                    WorkerAllocation,
                    ConstructionActivity,
                    SiteLocation,
                )
                .join(
                    WorkerAllocation,
                    and_(
                        WorkerAllocation.worker_id == ContractorWorker.id,
                        WorkerAllocation.organization_id == ContractorWorker.organization_id,
                    ),
                )
                .join(
                    Trade,
                    and_(
                        Trade.id == ContractorWorker.trade_id,
                        Trade.organization_id == ContractorWorker.organization_id,
                    ),
                )
                .join(
                    LabourContractor,
                    and_(
                        LabourContractor.id == ContractorWorker.contractor_id,
                        LabourContractor.organization_id == ContractorWorker.organization_id,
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
                    HrmsShift,
                    and_(
                        HrmsShift.id == WorkerAllocation.shift_id,
                        HrmsShift.organization_id == WorkerAllocation.organization_id,
                        HrmsShift.status == "active",
                    ),
                )
                .outerjoin(
                    ConstructionActivity,
                    and_(
                        ConstructionActivity.id == WorkerAllocation.default_activity_id,
                        ConstructionActivity.organization_id == WorkerAllocation.organization_id,
                        ConstructionActivity.status == "active",
                    ),
                )
                .outerjoin(
                    SiteLocation,
                    and_(
                        SiteLocation.id == WorkerAllocation.default_location_id,
                        SiteLocation.organization_id == WorkerAllocation.organization_id,
                    ),
                )
                .where(
                    WorkerAllocation.organization_id == org,
                    WorkerAllocation.project_id == project_id,
                    or_(
                        WorkerAllocation.work_site_id.is_(None),
                        WorkerAllocation.work_site_id == work_site_id,
                    ),
                    _on(work_date),
                    ContractorWorker.status == "active",
                    LabourContractor.status == "active",
                    ContractorWorkOrder.status == "active",
                    ContractorWorkOrder.start_date <= work_date,
                    or_(
                        ContractorWorkOrder.end_date.is_(None),
                        ContractorWorkOrder.end_date >= work_date,
                    ),
                )
                .order_by(ContractorWorker.full_name)
            )
            workers = [
                WorkerOption(
                    allocation_id=alloc.id,
                    worker_id=w.id,
                    worker_code=w.worker_code,
                    full_name=w.full_name,
                    trade_id=t.id,
                    trade_name=t.name,
                    skill_level=w.skill_level or "",
                    contractor_id=c.id,
                    contractor_name=c.name,
                    work_order_id=o.id,
                    work_order_no=o.work_order_no,
                    shift_id=s.id if s is not None else None,
                    shift_name=s.name if s is not None else None,
                    default_activity_id=act.id if act is not None else None,
                    default_activity_name=(f"{act.code} · {act.name}" if act is not None else None),
                    default_location_id=loc.id if loc is not None else None,
                    default_location_label=(
                        " / ".join(p for p in (loc.tower, loc.floor, loc.zone) if p)
                        if loc is not None
                        else None
                    ),
                )
                for w, t, c, o, s, alloc, act, loc in rows
            ]
            location_rows = await self.session.scalars(
                select(SiteLocation)
                .where(
                    SiteLocation.organization_id == org, SiteLocation.work_site_id == work_site_id
                )
                .order_by(SiteLocation.tower, SiteLocation.floor, SiteLocation.zone)
            )
            locations = [
                LocationOption(
                    id=loc.id,
                    label=" / ".join(p for p in (loc.tower, loc.floor, loc.zone) if p),
                )
                for loc in location_rows
            ]
            activity_rows = await self.session.scalars(
                select(ConstructionActivity)
                .where(
                    ConstructionActivity.organization_id == org,
                    ConstructionActivity.project_id == project_id,
                    ConstructionActivity.status == "active",
                )
                .order_by(ConstructionActivity.code)
            )
            activities = [
                ActivityOption(id=a.id, code=a.code, name=a.name, uom=a.uom) for a in activity_rows
            ]
        return AttendanceOptions(
            sites=[SiteOption(id=s.id, name=s.name) for s in sites],
            workers=workers,
            shifts=[
                ShiftOption(
                    id=s.id,
                    name=s.name,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    break_minutes=s.break_minutes,
                )
                for s in shifts
            ],
            locations=locations,
            activities=activities,
        )

    # ---- overtime register and monthly muster ---------------------------------------------------

    def _visible(self, scope: SiteScope) -> Any:
        if scope.grants is None:
            return True
        parts = [
            WorkerAttendance.project_id == project
            if site is None
            else and_(WorkerAttendance.project_id == project, WorkerAttendance.work_site_id == site)
            for project, site in scope.grants
        ]
        return or_(*parts) if parts else False

    async def overtime_register(
        self,
        org: uuid.UUID,
        scope: SiteScope,
        start: date,
        end: date,
        overtime_state: str | None,
        limit: int,
        offset: int,
    ) -> OvertimeRegister:
        filters = [
            WorkerAttendance.organization_id == org,
            WorkerAttendance.work_date >= start,
            WorkerAttendance.work_date <= end,
            WorkerAttendance.overtime_hours > 0,
            self._visible(scope),
        ]
        if overtime_state:
            filters.append(WorkerAttendance.overtime_state == overtime_state)
        totals = (
            await self.session.execute(
                select(
                    func.coalesce(func.sum(WorkerAttendance.overtime_hours), 0),
                    func.count().filter(WorkerAttendance.overtime_state == "pending_hr"),
                ).where(*filters)
            )
        ).one()
        rows = (
            await self.session.execute(
                select(
                    WorkerAttendance,
                    ContractorWorker.worker_code,
                    ContractorWorker.full_name,
                    LabourContractor.name,
                    ContractorWorkOrder.work_order_no,
                    ContractorWorkOrder.max_overtime_hours_per_day,
                    Project.name,
                )
                .join(
                    ContractorWorker,
                    and_(
                        ContractorWorker.id == WorkerAttendance.worker_id,
                        ContractorWorker.organization_id == WorkerAttendance.organization_id,
                    ),
                )
                .join(LabourContractor, LabourContractor.id == WorkerAttendance.contractor_id)
                .join(
                    ContractorWorkOrder,
                    and_(
                        ContractorWorkOrder.id == WorkerAttendance.work_order_id,
                        ContractorWorkOrder.organization_id == WorkerAttendance.organization_id,
                    ),
                )
                .join(Project, Project.id == WorkerAttendance.project_id)
                .where(*filters)
                .order_by(WorkerAttendance.work_date.desc(), WorkerAttendance.attendance_code)
                .limit(limit)
                .offset(offset)
            )
        ).all()
        items = [
            OvertimeRow(
                id=a.id,
                attendance_code=a.attendance_code,
                work_date=a.work_date,
                project_id=a.project_id,
                project_name=project,
                worker_id=a.worker_id,
                worker_code=code,
                worker_name=name,
                contractor_name=contractor,
                work_order_no=order_no,
                overtime_hours=a.overtime_hours,
                overtime_state=a.overtime_state,
                state=a.state,
                max_per_day=max_ot,
            )
            for a, code, name, contractor, order_no, max_ot, project in rows
        ]
        return OvertimeRegister(
            hr_threshold_hours=OVERTIME_HR_THRESHOLD,
            total_hours=Decimal(totals[0]),
            pending_hr=int(totals[1]),
            items=items,
        )

    async def monthly_muster(
        self,
        org: uuid.UUID,
        scope: SiteScope,
        year: int,
        month: int,
        project_id: uuid.UUID | None,
        work_order_id: uuid.UUID | None,
    ) -> MonthlyMuster:
        days = calendar.monthrange(year, month)[1]
        filters = [
            WorkerAttendance.organization_id == org,
            WorkerAttendance.work_date >= date(year, month, 1),
            WorkerAttendance.work_date <= date(year, month, days),
            self._visible(scope),
        ]
        if project_id:
            filters.append(WorkerAttendance.project_id == project_id)
        if work_order_id:
            filters.append(WorkerAttendance.work_order_id == work_order_id)
        rows = (
            await self.session.execute(
                select(
                    WorkerAttendance.work_date,
                    WorkerAttendance.status,
                    WorkerAttendance.state,
                    WorkerAttendance.payable_days,
                    WorkerAttendance.overtime_hours,
                    WorkerAttendance.worker_id,
                    WorkerAttendance.contractor_id,
                    ContractorWorker.worker_code,
                    ContractorWorker.full_name,
                    LabourContractor.name,
                    Trade.name,
                )
                .join(
                    ContractorWorker,
                    and_(
                        ContractorWorker.id == WorkerAttendance.worker_id,
                        ContractorWorker.organization_id == WorkerAttendance.organization_id,
                    ),
                )
                .join(LabourContractor, LabourContractor.id == WorkerAttendance.contractor_id)
                .outerjoin(Trade, Trade.id == WorkerAttendance.trade_id)
                .where(*filters)
                .order_by(
                    LabourContractor.name, ContractorWorker.full_name, WorkerAttendance.work_date
                )
                .limit(20000)
            )
        ).all()
        code = {"present": "P", "absent": "A", "half_day": "H"}
        contractors: dict[uuid.UUID, MonthlyContractor] = {}
        workers: dict[uuid.UUID, MonthlyWorker] = {}
        states: dict[date, set[str]] = {}
        for (
            day,
            status,
            state,
            payable,
            overtime,
            worker_id,
            contractor_id,
            wcode,
            wname,
            cname,
            trade,
        ) in rows:
            states.setdefault(day, set()).add(state)
            if contractor_id not in contractors:
                contractors[contractor_id] = MonthlyContractor(
                    contractor_id=contractor_id,
                    contractor_name=cname,
                    workers=[],
                    payable_days=Decimal("0"),
                    overtime_hours=Decimal("0"),
                )
            if worker_id not in workers:
                worker = MonthlyWorker(
                    worker_id=worker_id,
                    worker_code=wcode,
                    worker_name=wname,
                    trade_name=trade,
                    days={},
                    present=0,
                    half_days=0,
                    absent=0,
                    payable_days=Decimal("0"),
                    overtime_hours=Decimal("0"),
                )
                workers[worker_id] = worker
                contractors[contractor_id].workers.append(worker)
            worker = workers[worker_id]
            worker.days[str(day.day)] = code[status]
            worker.present += status == "present"
            worker.half_days += status == "half_day"
            worker.absent += status == "absent"
            worker.payable_days += payable
            worker.overtime_hours += overtime
            contractors[contractor_id].payable_days += payable
            contractors[contractor_id].overtime_hours += overtime
        locked = sum(1 for kinds in states.values() if kinds == {"locked"})
        return MonthlyMuster(
            month=f"{year:04d}-{month:02d}",
            days_in_month=days,
            recorded_days=len(states),
            locked_days=locked,
            all_locked=bool(states) and locked == len(states),
            contractors=list(contractors.values()),
        )
