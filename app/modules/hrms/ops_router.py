"""HTTP endpoints for HRMS shifts, rosters, leave, timesheets, payroll and appraisals."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import (
    CurrentAuth,
    require_any_permission,
    require_module_access,
    require_module_permission,
)
from app.modules.hrms.ops_schemas import (
    AppraisalCreate,
    AppraisalRead,
    AppraisalStatus,
    AppraisalUpdate,
    BiometricSyncBatchCreate,
    BiometricSyncBatchRead,
    GhostSignalsOut,
    LeavePolicyCreate,
    LeavePolicyRead,
    LeaveRequestCreate,
    LeaveRequestRead,
    LeaveReview,
    LeaveStatus,
    MyLeaveRequestCreate,
    PayRunCreate,
    PayRunRead,
    PayRunStatusUpdate,
    PayslipRead,
    RosterCreate,
    RosterRead,
    RosterStatus,
    RosterUpdate,
    SalaryStructureCreate,
    SalaryStructureRead,
    ShiftCreate,
    ShiftRead,
    ShiftUpdate,
    SimpleStatus,
    TimesheetCreate,
    TimesheetRead,
    TimesheetStatus,
    TimesheetStatusUpdate,
)
from app.modules.hrms.ops_service import HrmsOpsService

ops_router = APIRouter(
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    }
)

Viewer = require_module_permission("hrms", "hrms:view")
ShiftsWriter = require_module_permission("hrms", "hrms:shifts")
LeaveWriter = require_module_permission("hrms", "hrms:leave")
# Company-wide configuration (shift templates, leave types): not for team-only callers.
ShiftConfigWriter = require_module_permission("hrms", "hrms:shifts", "hrms:view")
LeavePolicyWriter = require_module_permission("hrms", "hrms:leave", "hrms:view")
PayrollWriter = require_module_permission("hrms", "hrms:payroll")
PayrollApprover = require_module_permission("hrms", "hrms:payroll_approve")
PayrollReader = require_any_permission("hrms:payroll", "hrms:payroll_approve")
PerformanceWriter = require_module_permission("hrms", "hrms:performance")
# Company-wide (hrms:view) or their own team (hrms:team); the service narrows the second.
TeamViewer = require_any_permission("hrms:view", "hrms:team")
BiometricWriter = require_module_permission("hrms", "hrms:biometrics")
# Self-service: HRMS enabled and any HRMS role, the permission-less Employee role included.
SelfService = require_module_access("hrms")
NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}


def get_ops_service(session: SessionDep) -> HrmsOpsService:
    return HrmsOpsService(session)


OpsServiceDep = Annotated[HrmsOpsService, Depends(get_ops_service)]


def _page[Out](rows: Any, total: int, limit: int, offset: int, schema: type[Out]) -> Page[Out]:
    return Page[Out](
        items=[schema.model_validate(r) for r in rows],  # type: ignore[attr-defined]
        total=total,
        limit=limit,
        offset=offset,
    )


# --- Shifts & rosters ---------------------------------------------------------------------------


@ops_router.post(
    "/shifts",
    response_model=ShiftRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[ShiftConfigWriter],
    responses={409: {"model": ErrorResponse}},
)
async def create_shift(data: ShiftCreate, service: OpsServiceDep, auth: CurrentAuth) -> ShiftRead:
    return ShiftRead.model_validate(await service.create_shift(auth.organization.id, data))


@ops_router.get("/shifts", response_model=Page[ShiftRead], dependencies=[Viewer])
async def list_shifts(
    page: PageQuery,
    service: OpsServiceDep,
    auth: CurrentAuth,
    shift_status: Annotated[SimpleStatus | None, Query(alias="status")] = None,
) -> Page[ShiftRead]:
    rows, total = await service.list_shifts(
        auth.organization.id, status=shift_status, limit=page.limit, offset=page.offset
    )
    return _page(rows, total, page.limit, page.offset, ShiftRead)


@ops_router.patch(
    "/shifts/{shift_id}",
    response_model=ShiftRead,
    dependencies=[ShiftConfigWriter],
    responses=NOT_FOUND,
)
async def update_shift(
    shift_id: uuid.UUID, data: ShiftUpdate, service: OpsServiceDep, auth: CurrentAuth
) -> ShiftRead:
    return ShiftRead.model_validate(
        await service.update_shift(auth.organization.id, shift_id, data)
    )


@ops_router.post(
    "/rosters",
    response_model=RosterRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[ShiftsWriter],
    responses={**NOT_FOUND, 409: {"model": ErrorResponse}},
)
async def create_roster(
    data: RosterCreate, service: OpsServiceDep, auth: CurrentAuth
) -> RosterRead:
    return RosterRead.model_validate(await service.create_roster(auth, data))


@ops_router.get("/rosters", response_model=Page[RosterRead], dependencies=[Viewer])
async def list_rosters(
    page: PageQuery,
    service: OpsServiceDep,
    auth: CurrentAuth,
    project_id: uuid.UUID | None = None,
    roster_status: Annotated[RosterStatus | None, Query(alias="status")] = None,
) -> Page[RosterRead]:
    rows, total = await service.list_rosters(
        auth.organization.id,
        project_id=project_id,
        status=roster_status,
        limit=page.limit,
        offset=page.offset,
    )
    return _page(rows, total, page.limit, page.offset, RosterRead)


@ops_router.patch(
    "/rosters/{roster_id}",
    response_model=RosterRead,
    dependencies=[ShiftsWriter],
    responses=NOT_FOUND,
)
async def update_roster(
    roster_id: uuid.UUID, data: RosterUpdate, service: OpsServiceDep, auth: CurrentAuth
) -> RosterRead:
    return RosterRead.model_validate(await service.update_roster(auth, roster_id, data))


# --- Leave --------------------------------------------------------------------------------------


@ops_router.post(
    "/leave/my-requests",
    response_model=LeaveRequestRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[SelfService],
    responses={**NOT_FOUND, 409: {"model": ErrorResponse}},
)
async def create_my_leave_request(
    data: MyLeaveRequestCreate, service: OpsServiceDep, auth: CurrentAuth
) -> LeaveRequestRead:
    return LeaveRequestRead.model_validate(
        await service.create_my_leave_request(auth.organization.id, auth.user.id, data)
    )


@ops_router.get(
    "/leave/my-requests", response_model=Page[LeaveRequestRead], dependencies=[SelfService]
)
async def list_my_leave_requests(
    page: PageQuery,
    service: OpsServiceDep,
    auth: CurrentAuth,
    leave_status: Annotated[LeaveStatus | None, Query(alias="status")] = None,
) -> Page[LeaveRequestRead]:
    """The caller's own leave requests (none when they are not linked to an employee)."""
    rows, total = await service.list_my_leave_requests(
        auth.organization.id,
        auth.user.id,
        status=leave_status,
        limit=page.limit,
        offset=page.offset,
    )
    return _page(rows, total, page.limit, page.offset, LeaveRequestRead)


@ops_router.post(
    "/leave/policies",
    response_model=LeavePolicyRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[LeavePolicyWriter],
    responses={409: {"model": ErrorResponse}},
)
async def create_leave_policy(
    data: LeavePolicyCreate, service: OpsServiceDep, auth: CurrentAuth
) -> LeavePolicyRead:
    return LeavePolicyRead.model_validate(
        await service.create_leave_policy(auth.organization.id, data)
    )


# Everyone with an HRMS role needs the leave types to apply for leave.
@ops_router.get("/leave/policies", response_model=Page[LeavePolicyRead], dependencies=[SelfService])
async def list_leave_policies(
    page: PageQuery, service: OpsServiceDep, auth: CurrentAuth
) -> Page[LeavePolicyRead]:
    rows, total = await service.list_leave_policies(
        auth.organization.id, limit=page.limit, offset=page.offset
    )
    return _page(rows, total, page.limit, page.offset, LeavePolicyRead)


@ops_router.post(
    "/leave/requests",
    response_model=LeaveRequestRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[LeaveWriter],
    responses={**NOT_FOUND, 409: {"model": ErrorResponse}},
)
async def create_leave_request(
    data: LeaveRequestCreate, service: OpsServiceDep, auth: CurrentAuth
) -> LeaveRequestRead:
    return LeaveRequestRead.model_validate(await service.create_leave_request(auth, data))


@ops_router.get("/leave/requests", response_model=Page[LeaveRequestRead], dependencies=[TeamViewer])
async def list_leave_requests(
    page: PageQuery,
    service: OpsServiceDep,
    auth: CurrentAuth,
    leave_status: Annotated[LeaveStatus | None, Query(alias="status")] = None,
) -> Page[LeaveRequestRead]:
    rows, total = await service.list_leave_requests(
        auth, status=leave_status, limit=page.limit, offset=page.offset
    )
    return _page(rows, total, page.limit, page.offset, LeaveRequestRead)


@ops_router.patch(
    "/leave/requests/{request_id}",
    response_model=LeaveRequestRead,
    dependencies=[LeaveWriter],
    responses=NOT_FOUND,
)
async def review_leave_request(
    request_id: uuid.UUID, data: LeaveReview, service: OpsServiceDep, auth: CurrentAuth
) -> LeaveRequestRead:
    return LeaveRequestRead.model_validate(
        await service.review_leave_request(auth, request_id, data)
    )


# --- Timesheets ---------------------------------------------------------------------------------


@ops_router.post(
    "/timesheets",
    response_model=TimesheetRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[ShiftsWriter],
    responses={**NOT_FOUND, 409: {"model": ErrorResponse}},
)
async def create_timesheet(
    data: TimesheetCreate, service: OpsServiceDep, auth: CurrentAuth
) -> TimesheetRead:
    return TimesheetRead.model_validate(await service.create_timesheet(auth, data))


@ops_router.get("/timesheets", response_model=Page[TimesheetRead], dependencies=[TeamViewer])
async def list_timesheets(
    page: PageQuery,
    service: OpsServiceDep,
    auth: CurrentAuth,
    project_id: uuid.UUID | None = None,
    ts_status: Annotated[TimesheetStatus | None, Query(alias="status")] = None,
) -> Page[TimesheetRead]:
    rows, total = await service.list_timesheets(
        auth,
        project_id=project_id,
        status=ts_status,
        limit=page.limit,
        offset=page.offset,
    )
    return _page(rows, total, page.limit, page.offset, TimesheetRead)


@ops_router.patch(
    "/timesheets/{timesheet_id}",
    response_model=TimesheetRead,
    dependencies=[ShiftsWriter],
    responses=NOT_FOUND,
)
async def update_timesheet_status(
    timesheet_id: uuid.UUID, data: TimesheetStatusUpdate, service: OpsServiceDep, auth: CurrentAuth
) -> TimesheetRead:
    return TimesheetRead.model_validate(
        await service.update_timesheet_status(auth, timesheet_id, data)
    )


# --- Payroll & performance ----------------------------------------------------------------------


@ops_router.post(
    "/payroll/structures",
    response_model=SalaryStructureRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[PayrollWriter],
)
async def upsert_salary_structure(
    data: SalaryStructureCreate, service: OpsServiceDep, auth: CurrentAuth
) -> SalaryStructureRead:
    return SalaryStructureRead.model_validate(
        await service.upsert_salary_structure(auth.organization.id, data)
    )


@ops_router.get(
    "/payroll/structures", response_model=Page[SalaryStructureRead], dependencies=[PayrollReader]
)
async def list_salary_structures(
    page: PageQuery,
    service: OpsServiceDep,
    auth: CurrentAuth,
    struct_status: Annotated[SimpleStatus | None, Query(alias="status")] = None,
) -> Page[SalaryStructureRead]:
    rows, total = await service.list_salary_structures(
        auth.organization.id, status=struct_status, limit=page.limit, offset=page.offset
    )
    return _page(rows, total, page.limit, page.offset, SalaryStructureRead)


@ops_router.post(
    "/payroll/runs",
    response_model=PayRunRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[PayrollWriter],
    responses={409: {"model": ErrorResponse}},
)
async def create_pay_run(
    data: PayRunCreate, service: OpsServiceDep, auth: CurrentAuth
) -> PayRunRead:
    return PayRunRead.model_validate(await service.create_pay_run(auth.organization.id, data))


@ops_router.get("/payroll/runs", response_model=Page[PayRunRead], dependencies=[PayrollReader])
async def list_pay_runs(
    page: PageQuery, service: OpsServiceDep, auth: CurrentAuth
) -> Page[PayRunRead]:
    rows, total = await service.list_pay_runs(
        auth.organization.id, limit=page.limit, offset=page.offset
    )
    return _page(rows, total, page.limit, page.offset, PayRunRead)


@ops_router.get(
    "/payroll/runs/{pay_run_id}/payslips",
    response_model=Page[PayslipRead],
    dependencies=[PayrollReader],
    responses=NOT_FOUND,
)
async def list_payslips(
    pay_run_id: uuid.UUID, page: PageQuery, service: OpsServiceDep, auth: CurrentAuth
) -> Page[PayslipRead]:
    rows, total = await service.list_payslips(
        auth.organization.id, pay_run_id, limit=page.limit, offset=page.offset
    )
    return _page(rows, total, page.limit, page.offset, PayslipRead)


@ops_router.patch(
    "/payroll/runs/{pay_run_id}",
    response_model=PayRunRead,
    dependencies=[PayrollApprover],
    responses=NOT_FOUND,
)
async def update_pay_run_status(
    pay_run_id: uuid.UUID, data: PayRunStatusUpdate, service: OpsServiceDep, auth: CurrentAuth
) -> PayRunRead:
    return PayRunRead.model_validate(
        await service.update_pay_run_status(auth.organization.id, pay_run_id, data)
    )


@ops_router.post(
    "/performance/appraisals",
    response_model=AppraisalRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[PerformanceWriter],
    responses=NOT_FOUND,
)
async def create_appraisal(
    data: AppraisalCreate, service: OpsServiceDep, auth: CurrentAuth
) -> AppraisalRead:
    return AppraisalRead.model_validate(await service.create_appraisal(auth, data))


@ops_router.get(
    "/performance/appraisals", response_model=Page[AppraisalRead], dependencies=[TeamViewer]
)
async def list_appraisals(
    page: PageQuery,
    service: OpsServiceDep,
    auth: CurrentAuth,
    app_status: Annotated[AppraisalStatus | None, Query(alias="status")] = None,
) -> Page[AppraisalRead]:
    rows, total = await service.list_appraisals(
        auth, status=app_status, limit=page.limit, offset=page.offset
    )
    return _page(rows, total, page.limit, page.offset, AppraisalRead)


@ops_router.patch(
    "/performance/appraisals/{appraisal_id}",
    response_model=AppraisalRead,
    dependencies=[PerformanceWriter],
    responses=NOT_FOUND,
)
async def update_appraisal(
    appraisal_id: uuid.UUID, data: AppraisalUpdate, service: OpsServiceDep, auth: CurrentAuth
) -> AppraisalRead:
    return AppraisalRead.model_validate(await service.update_appraisal(auth, appraisal_id, data))


# --- Biometric sync batches & ghost-labor signals -----------------------------------------------


@ops_router.post(
    "/biometric/batches",
    response_model=BiometricSyncBatchRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[BiometricWriter],
    responses={**NOT_FOUND, 409: {"model": ErrorResponse}},
)
async def create_sync_batch(
    data: BiometricSyncBatchCreate, service: OpsServiceDep, auth: CurrentAuth
) -> BiometricSyncBatchRead:
    return BiometricSyncBatchRead.model_validate(
        await service.create_sync_batch(auth.organization.id, data)
    )


@ops_router.get(
    "/biometric/batches",
    response_model=Page[BiometricSyncBatchRead],
    dependencies=[Viewer],
)
async def list_sync_batches(
    page: PageQuery,
    service: OpsServiceDep,
    auth: CurrentAuth,
    device_id: uuid.UUID | None = None,
) -> Page[BiometricSyncBatchRead]:
    rows, total = await service.list_sync_batches(
        auth.organization.id, device_id=device_id, limit=page.limit, offset=page.offset
    )
    return _page(rows, total, page.limit, page.offset, BiometricSyncBatchRead)


@ops_router.patch(
    "/biometric/batches/{batch_id}/reconcile",
    response_model=BiometricSyncBatchRead,
    dependencies=[BiometricWriter],
    responses=NOT_FOUND,
)
async def reconcile_sync_batch(
    batch_id: uuid.UUID, service: OpsServiceDep, auth: CurrentAuth
) -> BiometricSyncBatchRead:
    return BiometricSyncBatchRead.model_validate(
        await service.reconcile_sync_batch(auth.organization.id, batch_id)
    )


@ops_router.get(
    "/workforce/ghost-signals",
    response_model=GhostSignalsOut,
    dependencies=[Viewer],
)
async def ghost_signals(
    service: OpsServiceDep,
    auth: CurrentAuth,
    project_id: uuid.UUID | None = None,
) -> GhostSignalsOut:
    return await service.ghost_signals(auth.organization.id, project_id=project_id)
