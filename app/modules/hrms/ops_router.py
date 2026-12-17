"""HTTP endpoints for HRMS shifts, rosters, leave, timesheets, payroll and appraisals."""

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.files import FileStorage, content_disposition
from app.core.pagination import Page, PageQuery
from app.core.storage import document_storage
from app.modules.auth.dependencies import (
    CurrentAuth,
    ModuleCaller,
    SettingsDep,
    require_module_caller,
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
    HolidayCreate,
    HolidayRead,
    LeaveAdjustmentCreate,
    LeaveAdjustmentRead,
    LeaveBalanceRow,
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
    PayslipSignatoryRead,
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
from app.modules.hrms.scope import site_scope

ops_router = APIRouter(
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    }
)

Viewer = require_module_permission("hrms", "hrms:view")
ShiftsWriter = require_module_permission("hrms", "hrms:shifts")
# Shifts are reference data: site staff pick one when marking attendance or generating a muster.
ShiftReader = require_module_caller(
    "hrms",
    "hrms:view",
    "hrms:shifts",
    "hrms:attendance_record",
    "hrms:attendance_audit",
    "hrms:muster_generate",
    any_of=True,
)
LeaveWriter = require_module_permission("hrms", "hrms:leave")
# Taking leave for yourself: the Employee role holds it without being able to see other people.
OwnLeave = require_module_caller("hrms", "hrms:leave_own", "hrms:view", any_of=True)
PayrollWriter = require_module_permission("hrms", "hrms:payroll")
BiometricWriter = require_module_permission("hrms", "hrms:biometrics")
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
    dependencies=[ShiftsWriter],
    responses={409: {"model": ErrorResponse}},
)
async def create_shift(data: ShiftCreate, service: OpsServiceDep, auth: CurrentAuth) -> ShiftRead:
    return ShiftRead.model_validate(await service.create_shift(auth.organization.id, data))


@ops_router.get("/shifts", response_model=Page[ShiftRead], dependencies=[ShiftReader])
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
    dependencies=[ShiftsWriter],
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
    return RosterRead.model_validate(await service.create_roster(auth.organization.id, data))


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
    return RosterRead.model_validate(
        await service.update_roster(auth.organization.id, roster_id, data)
    )


# --- Leave --------------------------------------------------------------------------------------


@ops_router.post(
    "/leave/my-requests",
    response_model=LeaveRequestRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[OwnLeave],
    responses={**NOT_FOUND, 409: {"model": ErrorResponse}},
)
async def create_my_leave_request(
    data: MyLeaveRequestCreate, service: OpsServiceDep, auth: CurrentAuth
) -> LeaveRequestRead:
    return LeaveRequestRead.model_validate(
        await service.create_my_leave_request(auth.organization.id, auth.user.id, data)
    )


@ops_router.post(
    "/leave/policies",
    response_model=LeavePolicyRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[LeaveWriter],
    responses={409: {"model": ErrorResponse}},
)
async def create_leave_policy(
    data: LeavePolicyCreate, service: OpsServiceDep, auth: CurrentAuth
) -> LeavePolicyRead:
    return LeavePolicyRead.model_validate(
        await service.create_leave_policy(auth.organization.id, data)
    )


@ops_router.get("/leave/policies", response_model=Page[LeavePolicyRead], dependencies=[OwnLeave])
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
    return LeaveRequestRead.model_validate(
        await service.create_leave_request(auth.organization.id, data)
    )


@ops_router.get("/leave/requests", response_model=Page[LeaveRequestRead])
async def list_leave_requests(
    page: PageQuery,
    service: OpsServiceDep,
    auth: CurrentAuth,
    caller: Annotated[
        ModuleCaller,
        require_module_caller(
            "hrms", "hrms:view", "hrms:leave_own", "hrms:team_leave_approve", any_of=True
        ),
    ],
    leave_status: Annotated[LeaveStatus | None, Query(alias="status")] = None,
    scope: str | None = None,
) -> Page[LeaveRequestRead]:
    # The HRMS role decides: someone who manages leave sees everyone's, team approvers see their
    # scoped team/projects (excluding self), and employees see only their own.
    if caller.can("hrms:leave") and scope != "own":
        rows, total = await service.list_leave_requests(
            auth.organization.id, status=leave_status, limit=page.limit, offset=page.offset
        )
    elif caller.can("hrms:team_leave_approve") and scope != "own":
        s = await site_scope(service.session, caller)
        caller_emp = await service.repo.employee_for_user(auth.organization.id, auth.user.id)
        emp_ids = await service.repo.scoped_employee_ids(
            auth.organization.id,
            caller_emp.id if caller_emp is not None else None,
            s.project_ids(),
        )
        rows, total = await service.repo.list_scoped_leave_requests(
            auth.organization.id,
            employee_ids=emp_ids,
            exclude_user_id=auth.user.id,
            status=leave_status,
            limit=page.limit,
            offset=page.offset,
        )
    else:
        rows, total = await service.list_my_leave_requests(
            auth.organization.id,
            auth.user.id,
            status=leave_status,
            limit=page.limit,
            offset=page.offset,
        )
    return _page(rows, total, page.limit, page.offset, LeaveRequestRead)


@ops_router.patch(
    "/leave/requests/{request_id}",
    response_model=LeaveRequestRead,
    responses=NOT_FOUND,
)
async def review_leave_request(
    request_id: uuid.UUID,
    data: LeaveReview,
    service: OpsServiceDep,
    auth: CurrentAuth,
    caller: Annotated[
        ModuleCaller,
        require_module_caller("hrms", "hrms:leave", "hrms:team_leave_approve", any_of=True),
    ],
) -> LeaveRequestRead:
    scoped_ids: set[uuid.UUID] | None = None
    if not caller.can("hrms:leave"):
        s = await site_scope(service.session, caller)
        caller_emp = await service.repo.employee_for_user(auth.organization.id, auth.user.id)
        scoped_ids = await service.repo.scoped_employee_ids(
            auth.organization.id,
            caller_emp.id if caller_emp is not None else None,
            s.project_ids(),
        )
    return LeaveRequestRead.model_validate(
        await service.review_leave_request(
            auth.organization.id,
            auth.user.id,
            request_id,
            data,
            scoped_employee_ids=scoped_ids,
        )
    )


@ops_router.get(
    "/holidays",
    response_model=list[HolidayRead],
    dependencies=[
        require_module_caller(
            "hrms",
            "hrms:view",
            "hrms:leave",
            "hrms:leave_own",
            "hrms:team_leave_approve",
            any_of=True,
        )
    ],
)
async def list_holidays(
    service: OpsServiceDep,
    auth: CurrentAuth,
    year: int | None = None,
    project_id: uuid.UUID | None = None,
) -> list[HolidayRead]:
    rows = await service.list_holidays(auth.organization.id, year=year, project_id=project_id)
    return [HolidayRead.model_validate(r) for r in rows]


@ops_router.post(
    "/holidays",
    response_model=HolidayRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[LeaveWriter],
)
async def create_holiday(
    data: HolidayCreate, service: OpsServiceDep, auth: CurrentAuth
) -> HolidayRead:
    return HolidayRead.model_validate(await service.create_holiday(auth.organization.id, data))


@ops_router.delete(
    "/holidays/{holiday_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[LeaveWriter],
    responses=NOT_FOUND,
)
async def delete_holiday(
    holiday_id: uuid.UUID, service: OpsServiceDep, auth: CurrentAuth
) -> Response:
    await service.delete_holiday(auth.organization.id, holiday_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@ops_router.get("/leave/balances", response_model=list[LeaveBalanceRow], dependencies=[Viewer])
async def list_leave_balances(
    service: OpsServiceDep,
    auth: CurrentAuth,
    year: int | None = None,
    employee_id: uuid.UUID | None = None,
) -> list[LeaveBalanceRow]:
    target_year = year or datetime.now(tz=UTC).date().year
    return await service.compute_leave_balances(
        auth.organization.id, year=target_year, employee_id=employee_id
    )


@ops_router.post(
    "/leave/adjustments",
    response_model=LeaveAdjustmentRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[LeaveWriter],
)
async def create_leave_adjustment(
    data: LeaveAdjustmentCreate, service: OpsServiceDep, auth: CurrentAuth
) -> LeaveAdjustmentRead:
    return LeaveAdjustmentRead.model_validate(
        await service.create_leave_adjustment(auth.organization.id, auth.user.id, data)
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
    return TimesheetRead.model_validate(await service.create_timesheet(auth.organization.id, data))


@ops_router.get("/timesheets", response_model=Page[TimesheetRead])
async def list_timesheets(
    page: PageQuery,
    service: OpsServiceDep,
    auth: CurrentAuth,
    caller: Annotated[
        ModuleCaller,
        require_module_caller("hrms", "hrms:view", "hrms:timesheet_approve", any_of=True),
    ],
    project_id: uuid.UUID | None = None,
    ts_status: Annotated[TimesheetStatus | None, Query(alias="status")] = None,
) -> Page[TimesheetRead]:
    scoped_projects: set[uuid.UUID] | None = None
    if not caller.can("hrms:view"):
        s = await site_scope(service.session, caller)
        scoped_projects = s.project_ids()
    items, total = await service.list_timesheets(
        auth.organization.id,
        project_id=project_id,
        status=ts_status,
        limit=page.limit,
        offset=page.offset,
        scoped_project_ids=scoped_projects,
    )
    return Page(items=items, total=total, limit=page.limit, offset=page.offset)


@ops_router.patch(
    "/timesheets/{timesheet_id}",
    response_model=TimesheetRead,
    responses=NOT_FOUND,
)
async def update_timesheet_status(
    timesheet_id: uuid.UUID,
    data: TimesheetStatusUpdate,
    service: OpsServiceDep,
    auth: CurrentAuth,
    caller: Annotated[
        ModuleCaller,
        require_module_caller("hrms", "hrms:shifts", "hrms:timesheet_approve", any_of=True),
    ],
) -> TimesheetRead:
    scoped_projects: set[uuid.UUID] | None = None
    if not caller.can("hrms:shifts"):
        s = await site_scope(service.session, caller)
        scoped_projects = s.project_ids()
    return TimesheetRead.model_validate(
        await service.update_timesheet_status(
            auth.organization.id,
            auth.user.id,
            timesheet_id,
            data,
            scoped_project_ids=scoped_projects,
        )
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
    "/payroll/structures", response_model=Page[SalaryStructureRead], dependencies=[PayrollWriter]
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


@ops_router.get("/payroll/runs", response_model=Page[PayRunRead], dependencies=[PayrollWriter])
async def list_pay_runs(
    page: PageQuery, service: OpsServiceDep, auth: CurrentAuth
) -> Page[PayRunRead]:
    rows, total = await service.list_pay_runs(
        auth.organization.id, limit=page.limit, offset=page.offset
    )
    return _page(rows, total, page.limit, page.offset, PayRunRead)


def get_logo_storage(settings: SettingsDep) -> FileStorage:
    return document_storage(settings)


LogoStorageDep = Annotated[FileStorage, Depends(get_logo_storage)]
Signed = Annotated[bool, Query(description="Print the organization's signature. Never on a draft.")]


@ops_router.get(
    "/payroll/signatory",
    response_model=PayslipSignatoryRead | None,
    dependencies=[PayrollWriter],
)
async def payslip_signatory(
    service: OpsServiceDep, auth: CurrentAuth, storage: LogoStorageDep
) -> PayslipSignatoryRead | None:
    """Who signs the payslips, or null when the organization has no signature."""
    found = await service.payslip_signatory(auth.organization.id, storage)
    return PayslipSignatoryRead.model_validate(found) if found else None


@ops_router.get(
    "/payroll/runs/{pay_run_id}/payslips",
    response_model=Page[PayslipRead],
    dependencies=[PayrollWriter],
    responses=NOT_FOUND,
)
async def list_payslips(
    pay_run_id: uuid.UUID, page: PageQuery, service: OpsServiceDep, auth: CurrentAuth
) -> Page[PayslipRead]:
    items, total = await service.list_payslips_enriched(
        auth.organization.id, pay_run_id, limit=page.limit, offset=page.offset
    )
    return Page(items=items, total=total, limit=page.limit, offset=page.offset)


@ops_router.get(
    "/payroll/runs/{pay_run_id}/payslips/zip",
    dependencies=[PayrollWriter],
    responses={200: {"content": {"application/zip": {}}}, **NOT_FOUND},
)
async def download_pay_run_payslips_zip(
    pay_run_id: uuid.UUID,
    service: OpsServiceDep,
    auth: CurrentAuth,
    storage: LogoStorageDep,
    signed: Signed = True,
) -> Response:
    name, archive = await service.pay_run_payslips_zip(auth, storage, pay_run_id, signed=signed)
    return Response(
        content=archive,
        media_type="application/zip",
        headers={"Content-Disposition": content_disposition("attachment", name)},
    )


@ops_router.get(
    "/payroll/runs/{pay_run_id}/payslips/{payslip_id}/pdf",
    dependencies=[PayrollWriter],
    responses={200: {"content": {"application/pdf": {}}}, **NOT_FOUND},
)
async def download_payroll_payslip_pdf(
    pay_run_id: uuid.UUID,
    payslip_id: uuid.UUID,
    service: OpsServiceDep,
    auth: CurrentAuth,
    storage: LogoStorageDep,
    signed: Signed = True,
) -> Response:
    name, pdf = await service.pay_run_payslip_pdf(
        auth, storage, pay_run_id, payslip_id, signed=signed
    )
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": content_disposition("attachment", name)},
    )


@ops_router.patch(
    "/payroll/runs/{pay_run_id}",
    response_model=PayRunRead,
    dependencies=[PayrollWriter],
    responses=NOT_FOUND,
)
async def update_pay_run_status(
    pay_run_id: uuid.UUID, data: PayRunStatusUpdate, service: OpsServiceDep, auth: CurrentAuth
) -> PayRunRead:
    return PayRunRead.model_validate(
        await service.update_pay_run_status(auth.organization.id, pay_run_id, data)
    )


@ops_router.post(
    "/payroll/runs/{pay_run_id}/recalculate",
    response_model=PayRunRead,
    dependencies=[PayrollWriter],
    responses=NOT_FOUND,
)
async def recalculate_pay_run(
    pay_run_id: uuid.UUID, service: OpsServiceDep, auth: CurrentAuth
) -> PayRunRead:
    return PayRunRead.model_validate(
        await service.recalculate_pay_run(auth.organization.id, pay_run_id)
    )


@ops_router.delete(
    "/payroll/runs/{pay_run_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[PayrollWriter],
    responses=NOT_FOUND,
)
async def delete_pay_run(
    pay_run_id: uuid.UUID, service: OpsServiceDep, auth: CurrentAuth
) -> Response:
    await service.delete_pay_run(auth.organization.id, pay_run_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@ops_router.post(
    "/performance/appraisals",
    response_model=AppraisalRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[PayrollWriter],
    responses=NOT_FOUND,
)
async def create_appraisal(
    data: AppraisalCreate, service: OpsServiceDep, auth: CurrentAuth
) -> AppraisalRead:
    return AppraisalRead.model_validate(await service.create_appraisal(auth.organization.id, data))


@ops_router.get(
    "/performance/appraisals", response_model=Page[AppraisalRead], dependencies=[Viewer]
)
async def list_appraisals(
    page: PageQuery,
    service: OpsServiceDep,
    auth: CurrentAuth,
    app_status: Annotated[AppraisalStatus | None, Query(alias="status")] = None,
) -> Page[AppraisalRead]:
    rows, total = await service.list_appraisals(
        auth.organization.id, status=app_status, limit=page.limit, offset=page.offset
    )
    return _page(rows, total, page.limit, page.offset, AppraisalRead)


@ops_router.patch(
    "/performance/appraisals/{appraisal_id}",
    response_model=AppraisalRead,
    dependencies=[PayrollWriter],
    responses=NOT_FOUND,
)
async def update_appraisal(
    appraisal_id: uuid.UUID, data: AppraisalUpdate, service: OpsServiceDep, auth: CurrentAuth
) -> AppraisalRead:
    return AppraisalRead.model_validate(
        await service.update_appraisal(auth.organization.id, appraisal_id, data)
    )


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
