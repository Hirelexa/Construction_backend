"""Site Manager and Supervisor portal endpoints."""

from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Response, status
from pydantic import BaseModel
from sqlalchemy import and_, func, or_, select

from app.api.deps import SessionDep
from app.core.errors import AppError, ErrorResponse, ForbiddenError, NotFoundError
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import CurrentAuth, require_module_permission
from app.modules.hrms.attendance import today
from app.modules.hrms.labour_safety_models import (
    ConstructionActivity,
    ContractorWorker,
    ContractorWorkOrder,
    LabourContractor,
    SiteAssignment,
    SiteLocation,
    Trade,
    WorkerAllocation,
    WorkerAttendance,
    WorkerAttendanceChange,
)
from app.modules.hrms.models import WorkSite
from app.modules.hrms.ops_models import HrmsShift
from app.modules.hrms.site_muster_service import SiteMusterService
from app.modules.hrms.site_schemas import (
    SiteActivityCreate,
    SiteActivityRead,
    SiteAttendanceBulkCreate,
    SiteAttendanceBulkRead,
    SiteAttendanceBulkResult,
    SiteAttendanceChangeRead,
    SiteAttendanceCorrectionCreate,
    SiteAttendanceCorrectionRead,
    SiteAttendanceCreate,
    SiteAttendanceExceptionRead,
    SiteAttendanceRead,
    SiteAttendanceUpdate,
    SiteLocationCreate,
    SiteLocationRead,
    SiteMusterGenerate,
    SiteMusterPreviewRead,
    SiteMusterReturn,
    SiteMusterRollRead,
)
from app.modules.hrms.site_service import SiteService
from app.modules.projects.models import Project

site_router = APIRouter(responses={401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}})

SiteRole = require_module_permission("hrms", "hrms:attendance_record")
BulkAttendanceRole = require_module_permission("hrms", "hrms:attendance_bulk")
AttendanceReadAccess = require_module_permission("hrms", "hrms:attendance_record")
MusterGenerateRole = require_module_permission("hrms", "hrms:muster_generate")
MusterViewRole = require_module_permission("hrms", "hrms:muster_view")
MusterVerifyRole = require_module_permission("hrms", "hrms:muster_verify")
MusterLockRole = require_module_permission("hrms", "hrms:muster_lock")
CorrectionInitiateRole = require_module_permission("hrms", "hrms:correction_initiate")
SiteSetupRole = require_module_permission("hrms", "hrms:allocation_manage")


def _attendance_read(row: WorkerAttendance, auth: CurrentAuth) -> SiteAttendanceRead:
    data = SiteAttendanceRead.model_validate(row)
    if "hrms:wage_rate_view" not in auth.permissions:
        return data.model_copy(
            update={"daily_rate": None, "overtime_rate": None, "total_wage": None}
        )
    return data


class SiteScopeAssignment(BaseModel):
    project_id: UUID
    project_code: str
    project_name: str
    site_id: UUID | None
    site_name: str | None
    role: str
    valid_from: date
    valid_to: date | None


class SiteScopeRead(BaseModel):
    as_of: date
    assignments: list[SiteScopeAssignment]


class SiteHomeSummary(BaseModel):
    work_date: date
    attendance_recorded: int
    present: int
    absent: int
    half_day: int
    overtime_pending_hr: int
    attendance_exceptions: int


class SiteAttendanceSiteOption(BaseModel):
    id: UUID
    name: str


class SiteAttendanceShiftOption(BaseModel):
    id: UUID
    name: str
    start_time: str
    end_time: str
    break_minutes: int


class SiteAttendanceWorkerOption(BaseModel):
    worker_id: UUID
    worker_code: str
    full_name: str
    trade_id: UUID
    trade_name: str
    skill_level: str
    contractor_id: UUID
    contractor_name: str
    work_order_id: UUID
    work_order_no: str
    shift_id: UUID | None
    shift_name: str | None


class SiteAttendanceLocationOption(BaseModel):
    id: UUID
    label: str


class SiteAttendanceActivityOption(BaseModel):
    id: UUID
    code: str
    name: str
    uom: str


class SiteAttendanceOptionsRead(BaseModel):
    sites: list[SiteAttendanceSiteOption]
    workers: list[SiteAttendanceWorkerOption]
    shifts: list[SiteAttendanceShiftOption]
    locations: list[SiteAttendanceLocationOption]
    activities: list[SiteAttendanceActivityOption]


@site_router.get(
    "/site/me/scope",
    response_model=SiteScopeRead,
    dependencies=[SiteRole],
)
async def my_site_scope(session: SessionDep, auth: CurrentAuth) -> SiteScopeRead:
    if auth.account is None:
        raise ForbiddenError("A linked account is required for site access.")

    as_of = today()
    rows = await session.execute(
        select(SiteAssignment, Project, WorkSite)
        .join(
            Project,
            and_(
                Project.id == SiteAssignment.project_id,
                Project.organization_id == SiteAssignment.organization_id,
            ),
        )
        .outerjoin(
            WorkSite,
            and_(
                WorkSite.id == SiteAssignment.work_site_id,
                WorkSite.project_id == SiteAssignment.project_id,
                WorkSite.organization_id == SiteAssignment.organization_id,
            ),
        )
        .where(
            SiteAssignment.organization_id == auth.organization.id,
            SiteAssignment.account_id == auth.account.id,
            SiteAssignment.status == "active",
            SiteAssignment.valid_from <= as_of,
            (SiteAssignment.valid_to.is_(None)) | (SiteAssignment.valid_to >= as_of),
        )
        .order_by(Project.code, WorkSite.name, SiteAssignment.role)
    )

    assignments = [
        SiteScopeAssignment(
            project_id=assignment.project_id,
            project_code=project.code,
            project_name=project.name,
            site_id=assignment.work_site_id,
            site_name=site.name if site is not None else None,
            role=assignment.role,
            valid_from=assignment.valid_from,
            valid_to=assignment.valid_to,
        )
        for assignment, project, site in rows
    ]
    return SiteScopeRead(as_of=as_of, assignments=assignments)


@site_router.get(
    "/site/home/summary",
    response_model=SiteHomeSummary,
    dependencies=[SiteRole],
)
async def site_home_summary(
    session: SessionDep, auth: CurrentAuth, work_date: date | None = None
) -> SiteHomeSummary:
    as_of = work_date or today()
    visible = await SiteService(session).visible_attendance_filter(auth)
    row = (
        await session.execute(
            select(
                func.count(WorkerAttendance.id).label("attendance_recorded"),
                func.count(WorkerAttendance.id)
                .filter(WorkerAttendance.status == "present")
                .label("present"),
                func.count(WorkerAttendance.id)
                .filter(WorkerAttendance.status == "absent")
                .label("absent"),
                func.count(WorkerAttendance.id)
                .filter(WorkerAttendance.status == "half_day")
                .label("half_day"),
                func.count(WorkerAttendance.id)
                .filter(WorkerAttendance.overtime_status == "pending_hr")
                .label("overtime_pending_hr"),
                func.count(WorkerAttendance.id)
                .filter(
                    or_(
                        and_(
                            WorkerAttendance.status.in_(("present", "half_day")),
                            WorkerAttendance.check_in_at.is_(None),
                        ),
                        and_(
                            WorkerAttendance.status.in_(("present", "half_day")),
                            WorkerAttendance.check_out_at.is_(None),
                        ),
                        WorkerAttendance.overtime_status == "pending_hr",
                    )
                )
                .label("attendance_exceptions"),
            ).where(
                WorkerAttendance.organization_id == auth.organization.id,
                WorkerAttendance.work_date == as_of,
                visible,
            )
        )
    ).one()
    return SiteHomeSummary(
        work_date=as_of,
        attendance_recorded=row.attendance_recorded or 0,
        present=row.present or 0,
        absent=row.absent or 0,
        half_day=row.half_day or 0,
        overtime_pending_hr=row.overtime_pending_hr or 0,
        attendance_exceptions=row.attendance_exceptions or 0,
    )


@site_router.get(
    "/site/attendance-options",
    response_model=SiteAttendanceOptionsRead,
    dependencies=[SiteRole],
)
async def site_attendance_options(
    session: SessionDep,
    auth: CurrentAuth,
    project_id: UUID,
    work_date: date,
    work_site_id: UUID | None = None,
) -> SiteAttendanceOptionsRead:
    if auth.account is None:
        raise ForbiddenError("A linked account is required for site access.")

    assigned_site_ids = await session.scalars(
        select(SiteAssignment.work_site_id).where(
            SiteAssignment.organization_id == auth.organization.id,
            SiteAssignment.account_id == auth.account.id,
            SiteAssignment.project_id == project_id,
            SiteAssignment.status == "active",
            SiteAssignment.valid_from <= work_date,
            or_(SiteAssignment.valid_to.is_(None), SiteAssignment.valid_to >= work_date),
        )
    )
    site_ids = list(assigned_site_ids)
    if not site_ids:
        raise NotFoundError("The requested project is outside your active assignment.")

    sites_query = select(WorkSite).where(
        WorkSite.organization_id == auth.organization.id,
        WorkSite.project_id == project_id,
        WorkSite.is_active.is_(True),
    )
    if None not in site_ids:
        sites_query = sites_query.where(WorkSite.id.in_(site_ids))
    site_rows = await session.scalars(sites_query.order_by(WorkSite.name))
    sites = list(site_rows)
    if work_site_id is not None and not any(site.id == work_site_id for site in sites):
        raise NotFoundError("The requested site is outside your active assignment.")

    shift_rows = await session.scalars(
        select(HrmsShift)
        .where(
            HrmsShift.organization_id == auth.organization.id,
            HrmsShift.status == "active",
        )
        .order_by(HrmsShift.name)
    )
    shifts = [
        SiteAttendanceShiftOption(
            id=shift.id,
            name=shift.name,
            start_time=shift.start_time,
            end_time=shift.end_time,
            break_minutes=shift.break_minutes,
        )
        for shift in shift_rows
    ]

    workers: list[SiteAttendanceWorkerOption] = []
    locations: list[SiteAttendanceLocationOption] = []
    activities: list[SiteAttendanceActivityOption] = []
    if work_site_id is not None:
        worker_rows = await session.execute(
            select(ContractorWorker, Trade, LabourContractor, ContractorWorkOrder, HrmsShift)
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
            .where(
                WorkerAllocation.organization_id == auth.organization.id,
                WorkerAllocation.project_id == project_id,
                or_(
                    WorkerAllocation.work_site_id.is_(None),
                    WorkerAllocation.work_site_id == work_site_id,
                ),
                WorkerAllocation.status == "active",
                WorkerAllocation.start_date <= work_date,
                or_(
                    WorkerAllocation.end_date.is_(None),
                    WorkerAllocation.end_date >= work_date,
                ),
                or_(WorkerAllocation.shift_id.is_(None), HrmsShift.id.is_not(None)),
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
            SiteAttendanceWorkerOption(
                worker_id=worker.id,
                worker_code=worker.worker_code,
                full_name=worker.full_name,
                trade_id=trade.id,
                trade_name=trade.name,
                skill_level=worker.skill_level,
                contractor_id=contractor.id,
                contractor_name=contractor.name,
                work_order_id=work_order.id,
                work_order_no=work_order.work_order_no,
                shift_id=shift.id if shift is not None else None,
                shift_name=shift.name if shift is not None else None,
            )
            for worker, trade, contractor, work_order, shift in worker_rows
        ]
        location_rows = await session.scalars(
            select(SiteLocation)
            .where(
                SiteLocation.organization_id == auth.organization.id,
                SiteLocation.work_site_id == work_site_id,
            )
            .order_by(SiteLocation.tower, SiteLocation.floor, SiteLocation.zone)
        )
        locations = [
            SiteAttendanceLocationOption(
                id=location.id,
                label=" / ".join(
                    part for part in (location.tower, location.floor, location.zone) if part
                ),
            )
            for location in location_rows
        ]
        activity_rows = await session.scalars(
            select(ConstructionActivity)
            .where(
                ConstructionActivity.organization_id == auth.organization.id,
                ConstructionActivity.project_id == project_id,
                ConstructionActivity.status == "active",
            )
            .order_by(ConstructionActivity.code)
        )
        activities = [
            SiteAttendanceActivityOption(
                id=activity.id,
                code=activity.code,
                name=activity.name,
                uom=activity.uom,
            )
            for activity in activity_rows
        ]
    return SiteAttendanceOptionsRead(
        sites=[SiteAttendanceSiteOption(id=site.id, name=site.name) for site in sites],
        workers=workers,
        shifts=shifts,
        locations=locations,
        activities=activities,
    )


@site_router.post(
    "/site/locations",
    response_model=SiteLocationRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[SiteSetupRole],
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def create_site_location(
    data: SiteLocationCreate, session: SessionDep, auth: CurrentAuth
) -> SiteLocationRead:
    row = await SiteService(session).create_site_location(auth, data)
    return SiteLocationRead.model_validate(row)


@site_router.post(
    "/site/activities",
    response_model=SiteActivityRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[SiteSetupRole],
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def create_site_activity(
    data: SiteActivityCreate, session: SessionDep, auth: CurrentAuth
) -> SiteActivityRead:
    row = await SiteService(session).create_site_activity(auth, data)
    return SiteActivityRead.model_validate(row)


@site_router.post(
    "/site-attendance",
    response_model=SiteAttendanceRead,
    response_model_exclude_none=True,
    status_code=status.HTTP_201_CREATED,
    dependencies=[SiteRole],
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def record_site_attendance(
    data: SiteAttendanceCreate,
    session: SessionDep,
    auth: CurrentAuth,
    response: Response,
) -> SiteAttendanceRead:
    row, created = await SiteService(session).record_attendance(auth, data)
    if not created:
        response.status_code = status.HTTP_200_OK
    return _attendance_read(row, auth)


@site_router.post(
    "/site-attendance/bulk",
    response_model=SiteAttendanceBulkRead,
    status_code=status.HTTP_207_MULTI_STATUS,
    dependencies=[BulkAttendanceRole],
)
async def record_site_attendance_bulk(
    data: SiteAttendanceBulkCreate, session: SessionDep, auth: CurrentAuth
) -> SiteAttendanceBulkRead:
    service = SiteService(session)
    results: list[SiteAttendanceBulkResult] = []
    for index, record in enumerate(data.records):
        try:
            row, created = await service.record_attendance(auth, record)
            results.append(
                SiteAttendanceBulkResult(
                    index=index,
                    client_ref=record.client_ref,
                    result="created" if created else "duplicate",
                    attendance_code=row.attendance_code,
                )
            )
        except AppError as exc:
            results.append(
                SiteAttendanceBulkResult(
                    index=index,
                    client_ref=record.client_ref,
                    result="rejected",
                    message=exc.message,
                )
            )
    return SiteAttendanceBulkRead(results=results)


@site_router.get(
    "/site-attendance",
    response_model=Page[SiteAttendanceRead],
    response_model_exclude_none=True,
    dependencies=[AttendanceReadAccess],
)
async def list_site_attendance(
    page: PageQuery,
    session: SessionDep,
    auth: CurrentAuth,
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
    project_id: UUID | None = None,
    work_site_id: UUID | None = None,
    contractor_id: UUID | None = None,
) -> Page[SiteAttendanceRead]:
    service = SiteService(session)
    visible = await service.visible_attendance_filter(auth)
    filters = [
        WorkerAttendance.organization_id == auth.organization.id,
        visible,
    ]
    if start is not None:
        filters.append(WorkerAttendance.work_date >= start)
    if end is not None:
        filters.append(WorkerAttendance.work_date <= end)
    if project_id is not None:
        filters.append(WorkerAttendance.project_id == project_id)
    if work_site_id is not None:
        filters.append(WorkerAttendance.work_site_id == work_site_id)
    if contractor_id is not None:
        filters.append(WorkerAttendance.contractor_id == contractor_id)
    total = await session.scalar(select(func.count()).select_from(WorkerAttendance).where(*filters))
    rows = await session.scalars(
        select(WorkerAttendance)
        .where(*filters)
        .order_by(WorkerAttendance.work_date.desc(), WorkerAttendance.attendance_code)
        .limit(page.limit)
        .offset(page.offset)
    )
    return Page(
        items=[_attendance_read(row, auth) for row in rows],
        total=total or 0,
        limit=page.limit,
        offset=page.offset,
    )


@site_router.get(
    "/site-attendance/exceptions",
    response_model=Page[SiteAttendanceExceptionRead],
    dependencies=[AttendanceReadAccess],
)
async def list_site_attendance_exceptions(
    page: PageQuery,
    session: SessionDep,
    auth: CurrentAuth,
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
) -> Page[SiteAttendanceExceptionRead]:
    visible = await SiteService(session).visible_attendance_filter(auth)
    filters = [
        WorkerAttendance.organization_id == auth.organization.id,
        visible,
        or_(
            and_(
                WorkerAttendance.status.in_(("present", "half_day")),
                WorkerAttendance.check_in_at.is_(None),
            ),
            and_(
                WorkerAttendance.status.in_(("present", "half_day")),
                WorkerAttendance.check_out_at.is_(None),
            ),
            WorkerAttendance.overtime_status == "pending_hr",
        ),
    ]
    if start is not None:
        filters.append(WorkerAttendance.work_date >= start)
    if end is not None:
        filters.append(WorkerAttendance.work_date <= end)

    total = await session.scalar(select(func.count()).select_from(WorkerAttendance).where(*filters))
    rows = await session.execute(
        select(
            WorkerAttendance,
            ContractorWorker.worker_code,
            ContractorWorker.full_name,
            LabourContractor.name,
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
        .where(*filters)
        .order_by(WorkerAttendance.work_date.desc(), WorkerAttendance.attendance_code)
        .limit(page.limit)
        .offset(page.offset)
    )
    items = []
    for row, worker_code, worker_name, contractor_name in rows:
        issues = []
        if row.status in ("present", "half_day"):
            if row.check_in_at is None:
                issues.append("missing_check_in")
            if row.check_out_at is None:
                issues.append("missing_check_out")
        if row.overtime_status == "pending_hr":
            issues.append("overtime_pending_hr")
        items.append(
            SiteAttendanceExceptionRead(
                id=row.id,
                attendance_code=row.attendance_code,
                work_date=row.work_date,
                worker_id=row.worker_id,
                worker_code=worker_code,
                worker_name=worker_name,
                contractor_id=row.contractor_id,
                contractor_name=contractor_name,
                status=row.status,
                state=row.state,
                overtime_status=row.overtime_status,
                issues=issues,
            )
        )
    return Page(items=items, total=total or 0, limit=page.limit, offset=page.offset)


@site_router.get(
    "/site-attendance/{attendance_id}",
    response_model=SiteAttendanceRead,
    response_model_exclude_none=True,
    dependencies=[AttendanceReadAccess],
    responses={404: {"model": ErrorResponse}},
)
async def get_site_attendance(
    attendance_id: UUID, session: SessionDep, auth: CurrentAuth
) -> SiteAttendanceRead:
    visible = await SiteService(session).visible_attendance_filter(auth)
    row = await session.scalar(
        select(WorkerAttendance).where(
            WorkerAttendance.id == attendance_id,
            WorkerAttendance.organization_id == auth.organization.id,
            visible,
        )
    )
    if row is None:
        raise NotFoundError("Attendance record not found.")
    return _attendance_read(row, auth)


@site_router.patch(
    "/site-attendance/{attendance_id}",
    response_model=SiteAttendanceRead,
    response_model_exclude_none=True,
    dependencies=[SiteRole],
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def update_site_attendance(
    attendance_id: UUID,
    data: SiteAttendanceUpdate,
    session: SessionDep,
    auth: CurrentAuth,
) -> SiteAttendanceRead:
    row = await SiteService(session).update_recorded_attendance(auth, attendance_id, data)
    return _attendance_read(row, auth)


@site_router.get(
    "/site-attendance/{attendance_id}/changes",
    response_model=list[SiteAttendanceChangeRead],
    dependencies=[AttendanceReadAccess],
    responses={404: {"model": ErrorResponse}},
)
async def list_site_attendance_changes(
    attendance_id: UUID, session: SessionDep, auth: CurrentAuth
) -> list[SiteAttendanceChangeRead]:
    visible = await SiteService(session).visible_attendance_filter(auth)
    exists = await session.scalar(
        select(WorkerAttendance.id).where(
            WorkerAttendance.id == attendance_id,
            WorkerAttendance.organization_id == auth.organization.id,
            visible,
        )
    )
    if exists is None:
        raise NotFoundError("Attendance record not found.")
    rows = await session.scalars(
        select(WorkerAttendanceChange)
        .where(
            WorkerAttendanceChange.attendance_id == attendance_id,
            WorkerAttendanceChange.organization_id == auth.organization.id,
        )
        .order_by(WorkerAttendanceChange.changed_at, WorkerAttendanceChange.id)
    )
    return [SiteAttendanceChangeRead.model_validate(row) for row in rows]


@site_router.post(
    "/site-attendance/{attendance_id}/correction-requests",
    response_model=SiteAttendanceCorrectionRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[CorrectionInitiateRole],
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def request_site_attendance_correction(
    attendance_id: UUID,
    data: SiteAttendanceCorrectionCreate,
    session: SessionDep,
    auth: CurrentAuth,
) -> SiteAttendanceCorrectionRead:
    row = await SiteService(session).request_attendance_correction(auth, attendance_id, data)
    return SiteAttendanceCorrectionRead.model_validate(row)


@site_router.get(
    "/site/muster-rolls/preview",
    response_model=SiteMusterPreviewRead,
    response_model_exclude_none=True,
    dependencies=[MusterGenerateRole],
    responses={404: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
)
async def preview_site_muster_roll(
    session: SessionDep,
    auth: CurrentAuth,
    project_id: UUID,
    work_site_id: UUID,
    work_date: date,
) -> SiteMusterPreviewRead:
    return await SiteService(session).preview_muster_roll(
        auth,
        project_id=project_id,
        work_site_id=work_site_id,
        work_date=work_date,
    )


@site_router.get(
    "/site/muster-rolls",
    response_model=list[SiteMusterRollRead],
    response_model_exclude_none=True,
    dependencies=[MusterViewRole],
)
async def list_site_muster_rolls(
    session: SessionDep, auth: CurrentAuth, work_date: date | None = None
) -> list[SiteMusterRollRead]:
    return await SiteMusterService(session).list(auth, work_date=work_date)


@site_router.post(
    "/site/muster-rolls/generate",
    response_model=list[SiteMusterRollRead],
    response_model_exclude_none=True,
    status_code=status.HTTP_201_CREATED,
    dependencies=[MusterGenerateRole],
    responses={
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
async def generate_site_muster_rolls(
    data: SiteMusterGenerate, session: SessionDep, auth: CurrentAuth
) -> list[SiteMusterRollRead]:
    return await SiteMusterService(session).generate(auth, data)


@site_router.post(
    "/site/muster-rolls/{roll_id}/submit",
    response_model=SiteMusterRollRead,
    response_model_exclude_none=True,
    dependencies=[MusterGenerateRole],
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def submit_site_muster_roll(
    roll_id: UUID, session: SessionDep, auth: CurrentAuth
) -> SiteMusterRollRead:
    return await SiteMusterService(session).submit(auth, roll_id)


@site_router.post(
    "/site/muster-rolls/{roll_id}/verify",
    response_model=SiteMusterRollRead,
    response_model_exclude_none=True,
    dependencies=[MusterVerifyRole],
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def verify_site_muster_roll(
    roll_id: UUID, session: SessionDep, auth: CurrentAuth
) -> SiteMusterRollRead:
    return await SiteMusterService(session).verify(auth, roll_id)


@site_router.post(
    "/site/muster-rolls/{roll_id}/return",
    response_model=SiteMusterRollRead,
    response_model_exclude_none=True,
    dependencies=[MusterVerifyRole],
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def return_site_muster_roll(
    roll_id: UUID,
    data: SiteMusterReturn,
    session: SessionDep,
    auth: CurrentAuth,
) -> SiteMusterRollRead:
    return await SiteMusterService(session).return_to_site(auth, roll_id, data.reason)


@site_router.post(
    "/site/muster-rolls/{roll_id}/lock",
    response_model=SiteMusterRollRead,
    response_model_exclude_none=True,
    dependencies=[MusterLockRole],
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def lock_site_muster_roll(
    roll_id: UUID, session: SessionDep, auth: CurrentAuth
) -> SiteMusterRollRead:
    return await SiteMusterService(session).lock(auth, roll_id)
