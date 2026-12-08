"""HTTP endpoints the Site Manager portal screens call.

These sit beside ``site_router`` (our attendance and muster API) and use the same service, so there
is one set of attendance rules and one table. The paths and shapes are the ones the portal pages
were built against: ``/site/me/scope``, ``/site/home/summary``, ``/site/attendance-options`` and
``/site-attendance``.
"""

import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy import and_, func, or_, select

from app.api.deps import SessionDep
from app.core.errors import AppError, ErrorResponse, UnprocessableError
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import ModuleCaller, require_module_caller
from app.modules.hrms.audit import Audit
from app.modules.hrms.scope import SiteScope, site_scope
from app.modules.hrms.site_models import WorkerAttendance, WorkerAttendanceChange
from app.modules.hrms.site_portal_schemas import (
    AttendanceChangeRead,
    AttendanceException,
    AttendanceOptions,
    BulkItemResult,
    BulkResult,
    MonthlyMuster,
    OvertimeDecision,
    OvertimeRegister,
    OvertimeSet,
    PortalAttendanceBulk,
    PortalAttendanceCreate,
    PortalAttendanceRead,
    PortalAttendanceUpdate,
    SiteHomeSummary,
    SiteScopeRead,
)
from app.modules.hrms.site_portal_service import SitePortalService
from app.modules.hrms.site_schemas import AttendanceCreate, AttendanceUpdate
from app.modules.hrms.site_service import SiteService

router = APIRouter(
    prefix="/hrms",
    tags=["hrms-site-portal"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)

Recorder = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:attendance_record")]
BulkRecorder = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:attendance_bulk")]
Reader = Annotated[
    ModuleCaller,
    require_module_caller(
        "hrms",
        "hrms:attendance_record",
        "hrms:attendance_audit",
        "hrms:muster_view",
        any_of=True,
    ),
]


def get_service(session: SessionDep) -> SiteService:
    return SiteService(session)


def get_portal(session: SessionDep) -> SitePortalService:
    return SitePortalService(session)


ServiceDep = Annotated[SiteService, Depends(get_service)]
PortalDep = Annotated[SitePortalService, Depends(get_portal)]


def _read(row: WorkerAttendance, caller: ModuleCaller) -> PortalAttendanceRead:
    read = PortalAttendanceRead.model_validate(row)
    if caller.can("hrms:wage_rate_view"):
        return read
    return read.model_copy(update={"daily_rate": None, "overtime_rate": None, "total_wage": None})


def _inside(scope: SiteScope) -> Any:
    """SQL for the attendance rows the person may see: their projects, and sites where limited."""
    if scope.grants is None:
        return True
    parts = [
        WorkerAttendance.project_id == project
        if site is None
        else and_(WorkerAttendance.project_id == project, WorkerAttendance.work_site_id == site)
        for project, site in scope.grants
    ]
    return or_(*parts) if parts else False


async def _create_body(
    service: SiteService, org: uuid.UUID, body: PortalAttendanceCreate
) -> AttendanceCreate:
    allocation = await service.workforce.allocation_on(org, body.worker_id, body.work_date)
    if allocation is not None and (
        allocation.project_id != body.project_id or allocation.work_order_id != body.work_order_id
    ):
        raise UnprocessableError(
            "The project or work order does not match the worker's deployment."
        )
    return AttendanceCreate(
        worker_id=body.worker_id,
        work_date=body.work_date,
        shift_id=body.shift_id,
        status=body.status,
        work_site_id=body.work_site_id,
        location_id=body.location_id,
        activity_id=body.activity_id,
        check_in_at=body.check_in_at,
        check_out_at=body.check_out_at,
        break_minutes=body.break_minutes,
        overtime_hours=body.overtime_hours,
        remarks=body.remarks,
        client_ref=body.client_ref,
    )


# ---- where I work, and today ---------------------------------------------------------------------


@router.get("/site/me/scope", response_model=SiteScopeRead)
async def my_scope(caller: Recorder, portal: PortalDep) -> SiteScopeRead:
    return await portal.my_scope(
        caller.organization_id, caller.account_id, datetime.now(UTC).date()
    )


@router.get("/site/home/summary", response_model=SiteHomeSummary)
async def home_summary(
    caller: Reader, session: SessionDep, portal: PortalDep, work_date: date | None = None
) -> SiteHomeSummary:
    return await portal.home_summary(
        caller.organization_id,
        await site_scope(session, caller),
        work_date or datetime.now(UTC).date(),
    )


@router.get("/site/exceptions", response_model=list[AttendanceException])
async def exceptions(
    caller: Reader, session: SessionDep, portal: PortalDep, work_date: date | None = None
) -> list[AttendanceException]:
    return await portal.exceptions(
        caller.organization_id,
        await site_scope(session, caller),
        work_date or datetime.now(UTC).date(),
    )


@router.get("/site/attendance-options", response_model=AttendanceOptions)
async def attendance_options(
    caller: Recorder,
    session: SessionDep,
    portal: PortalDep,
    project_id: uuid.UUID,
    work_date: date,
    work_site_id: uuid.UUID | None = None,
) -> AttendanceOptions:
    return await portal.options(
        caller.organization_id,
        await site_scope(session, caller),
        project_id,
        work_date,
        work_site_id,
    )


# ---- attendance ---------------------------------------------------------------------------------


@router.post(
    "/site-attendance", response_model=PortalAttendanceRead, status_code=status.HTTP_201_CREATED
)
async def record(
    body: PortalAttendanceCreate,
    response: Response,
    caller: Recorder,
    session: SessionDep,
    service: ServiceDep,
) -> PortalAttendanceRead:
    scope = await site_scope(session, caller)
    row, created = await service.record_once(
        caller.organization_id,
        caller.account_id,
        await _create_body(service, caller.organization_id, body),
        scope,
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return _read(row, caller)


@router.post(
    "/site-attendance/bulk", response_model=BulkResult, status_code=status.HTTP_207_MULTI_STATUS
)
async def record_site_attendance_bulk(
    body: PortalAttendanceBulk, caller: BulkRecorder, session: SessionDep, service: ServiceDep
) -> BulkResult:
    scope = await site_scope(session, caller)
    results: list[BulkItemResult] = []
    for index, item in enumerate(body.records):
        try:
            row, created = await service.record_once(
                caller.organization_id,
                caller.account_id,
                await _create_body(service, caller.organization_id, item),
                scope,
            )
            results.append(
                BulkItemResult(
                    index=index,
                    client_ref=item.client_ref,
                    result="created" if created else "duplicate",
                    attendance_code=row.attendance_code,
                )
            )
        except AppError as exc:
            results.append(
                BulkItemResult(
                    index=index, client_ref=item.client_ref, result="rejected", message=exc.message
                )
            )
    return BulkResult(results=results)


@router.get("/site-attendance", response_model=Page[PortalAttendanceRead])
async def list_site_attendance(
    caller: Reader,
    session: SessionDep,
    page: PageQuery,
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
    project_id: uuid.UUID | None = None,
    work_site_id: uuid.UUID | None = None,
    contractor_id: uuid.UUID | None = None,
) -> Page[PortalAttendanceRead]:
    scope = await site_scope(session, caller)
    filters: list[Any] = [
        WorkerAttendance.organization_id == caller.organization_id,
        _inside(scope),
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
    return Page[PortalAttendanceRead](
        items=[_read(r, caller) for r in rows],
        total=total or 0,
        limit=page.limit,
        offset=page.offset,
    )


@router.patch("/site-attendance/{attendance_id}", response_model=PortalAttendanceRead)
async def correct(
    attendance_id: uuid.UUID,
    body: PortalAttendanceUpdate,
    caller: Recorder,
    session: SessionDep,
    service: ServiceDep,
) -> PortalAttendanceRead:
    row = await service.update_attendance(
        caller.organization_id,
        caller.account_id,
        attendance_id,
        AttendanceUpdate(**body.model_dump(exclude_unset=True)),
        await site_scope(session, caller),
        Audit(session, caller),
    )
    return _read(row, caller)


@router.get("/site-attendance/{attendance_id}/changes", response_model=list[AttendanceChangeRead])
async def changes(
    attendance_id: uuid.UUID, caller: Reader, session: SessionDep, service: ServiceDep
) -> list[AttendanceChangeRead]:
    await service.get_attendance(
        caller.organization_id, attendance_id, await site_scope(session, caller)
    )
    rows = await session.scalars(
        select(WorkerAttendanceChange)
        .where(
            WorkerAttendanceChange.organization_id == caller.organization_id,
            WorkerAttendanceChange.attendance_id == attendance_id,
        )
        .order_by(WorkerAttendanceChange.changed_at, WorkerAttendanceChange.id)
    )
    return [AttendanceChangeRead.model_validate(r) for r in rows]


# ---- overtime register and monthly muster -------------------------------------------------------

OvertimeDecider = Annotated[
    ModuleCaller,
    require_module_caller("hrms", "hrms:manage", "hrms:muster_verify", any_of=True),
]
OvertimeRecorder = Annotated[
    ModuleCaller,
    require_module_caller("hrms", "hrms:overtime_approve", "hrms:attendance_record", any_of=True),
]


@router.get("/site/overtime", response_model=OvertimeRegister)
async def overtime_register(
    caller: Reader,
    session: SessionDep,
    portal: PortalDep,
    page: PageQuery,
    date_from: Annotated[date | None, Query(alias="from")] = None,
    date_to: Annotated[date | None, Query(alias="to")] = None,
    overtime_state: str | None = None,
) -> OvertimeRegister:
    today = datetime.now(UTC).date()
    end = date_to or today
    start = date_from or end.replace(day=1)
    return await portal.overtime_register(
        caller.organization_id,
        await site_scope(session, caller),
        start,
        end,
        overtime_state,
        page.limit,
        page.offset,
    )


@router.put("/site/overtime/{attendance_id}", response_model=PortalAttendanceRead)
async def set_overtime(
    attendance_id: uuid.UUID,
    body: OvertimeSet,
    caller: OvertimeRecorder,
    session: SessionDep,
    service: ServiceDep,
) -> PortalAttendanceRead:
    row = await service.set_overtime(
        caller.organization_id,
        caller.account_id,
        attendance_id,
        body.overtime_hours,
        body.reason,
        await site_scope(session, caller),
        Audit(session, caller),
    )
    return _read(row, caller)


@router.post("/site/overtime/{attendance_id}/decision", response_model=PortalAttendanceRead)
async def decide_overtime(
    attendance_id: uuid.UUID,
    body: OvertimeDecision,
    caller: OvertimeDecider,
    session: SessionDep,
    service: ServiceDep,
) -> PortalAttendanceRead:
    row = await service.decide_overtime(
        caller.organization_id,
        caller.account_id,
        attendance_id,
        body.approve,
        body.note,
        Audit(session, caller),
    )
    return _read(row, caller)


@router.get("/site/monthly-muster", response_model=MonthlyMuster)
async def monthly_muster(
    caller: Reader,
    session: SessionDep,
    portal: PortalDep,
    month: Annotated[str, Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")],
    project_id: uuid.UUID | None = None,
    work_order_id: uuid.UUID | None = None,
) -> MonthlyMuster:
    year, month_number = (int(part) for part in month.split("-"))
    return await portal.monthly_muster(
        caller.organization_id,
        await site_scope(session, caller),
        year,
        month_number,
        project_id,
        work_order_id,
    )
