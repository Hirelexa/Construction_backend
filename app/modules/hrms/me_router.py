"""Self-service HRMS endpoints scoped to the signed-in employee."""

import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import ColumnElement, func, or_, select

from app.api.deps import SessionDep
from app.core.errors import ConflictError, ErrorResponse, NotFoundError
from app.core.files import FileStorage, content_disposition
from app.core.pagination import Page, PageQuery
from app.core.storage import document_storage
from app.modules.auth.dependencies import (
    CurrentAuth,
    SettingsDep,
    require_module_caller,
    require_module_permission,
)
from app.modules.hrms.alerts import event_key, tell_hr
from app.modules.hrms.attendance import AttendanceService
from app.modules.hrms.models import AttendanceRecord, Employee
from app.modules.hrms.ops_models import HrmsPayRun, HrmsPayslip
from app.modules.hrms.ops_schemas import (
    AppraisalRead,
    HolidayRead,
    LeaveBalanceRow,
    LeavePolicyRead,
    LeaveRequestRead,
    MyAppraisalSelfReview,
    MyLeaveRequestCreate,
    MyTimesheetCreate,
    PayslipRead,
    TimesheetRead,
)
from app.modules.hrms.ops_service import HrmsOpsService
from app.modules.hrms.schemas import MyAttendance
from app.modules.hrms.site_models import AttendanceCorrectionRequest

me_router = APIRouter(
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    }
)

EmployeeAccess = require_module_permission("hrms", "hrms:attendance_view_own")
PayslipOwn = require_module_caller(
    "hrms", "hrms:attendance_view_own", "hrms:leave_own", "hrms:payroll", any_of=True
)
TimesheetOwn = require_module_caller("hrms", "hrms:timesheet_own", "hrms:view", any_of=True)
AppraisalOwn = require_module_caller("hrms", "hrms:appraisal_own", "hrms:view", any_of=True)


def _get_logo_storage(settings: SettingsDep) -> FileStorage:
    return document_storage(settings)


LogoStorageDep = Annotated[FileStorage, Depends(_get_logo_storage)]


class EmployeeProfileRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    employee_code: str
    full_name: str
    email: str | None
    phone: str | None
    designation: str | None
    department_id: uuid.UUID | None
    employment_type: str
    worker_kind: str
    status: str
    joined_on: date
    exited_on: date | None
    address: str | None
    emergency_contact_name: str | None
    emergency_contact_phone: str | None
    date_of_birth: date | None = None
    gender: str | None = None
    blood_group: str | None = None
    personal_email: str | None = None
    alternate_phone: str | None = None
    permanent_address: str | None = None
    probation_end_date: date | None = None
    grade: str | None = None
    statutory_uan: str | None = None
    pf_no: str | None = None
    esic_no: str | None = None
    bank_name: str | None = None
    bank_ifsc: str | None = None
    pan_last4: str | None = None
    bank_account_last4: str | None = None


class EmployeeLeaveRead(BaseModel):
    policies: list[LeavePolicyRead]
    requests: list[LeaveRequestRead]
    balances: list[LeaveBalanceRow] = []
    holidays: list[HolidayRead] = []


class RegularisationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_record_id: uuid.UUID
    proposed_changes: dict[Literal["check_in_at", "check_out_at"], datetime] = Field(
        min_length=1, max_length=2
    )
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    evidence_key: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None
    ) = None

    @model_validator(mode="after")
    def _timestamps_are_timezone_aware(self) -> "RegularisationCreate":
        if any(
            value.tzinfo is None or value.utcoffset() is None
            for value in self.proposed_changes.values()
        ):
            raise ValueError("Attendance timestamps must include a timezone.")
        return self


class RegularisationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    target_record_id: uuid.UUID
    proposed_changes: dict[str, object]
    reason: str
    evidence_key: str | None
    status: str
    decision_note: str | None
    created_at: datetime


@me_router.get("/me/profile", response_model=EmployeeProfileRead, dependencies=[EmployeeAccess])
async def my_profile(session: SessionDep, auth: CurrentAuth) -> EmployeeProfileRead:
    employee = await session.scalar(
        select(Employee).where(
            Employee.organization_id == auth.organization.id,
            Employee.user_id == auth.user.id,
        )
    )
    if employee is None:
        raise NotFoundError("Your login is not linked to an employee record.")
    return EmployeeProfileRead.model_validate(employee)


@me_router.get("/me/attendance", response_model=MyAttendance, dependencies=[EmployeeAccess])
async def my_attendance(
    session: SessionDep, auth: CurrentAuth, page: PageQuery
) -> MyAttendance:
    return await AttendanceService(session).mine(auth, limit=page.limit, offset=page.offset)


@me_router.get("/me/leave", response_model=EmployeeLeaveRead, dependencies=[EmployeeAccess])
async def my_leave(session: SessionDep, auth: CurrentAuth) -> EmployeeLeaveRead:
    employee = await session.scalar(
        select(Employee).where(
            Employee.organization_id == auth.organization.id,
            Employee.user_id == auth.user.id,
        )
    )
    if employee is None:
        raise NotFoundError("Your login is not linked to an employee record.")
    service = HrmsOpsService(session)
    policies, _ = await service.list_leave_policies(auth.organization.id, limit=100, offset=0)
    requests, _ = await service.list_my_leave_requests(
        auth.organization.id, auth.user.id, status=None, limit=100, offset=0
    )
    year = datetime.now(tz=UTC).date().year
    balances = await service.compute_leave_balances(
        auth.organization.id, year=year, employee_id=employee.id
    )
    holidays = await service.repo.list_holidays_for_employee(
        auth.organization.id, employee.id, year
    )
    return EmployeeLeaveRead(
        policies=[
            LeavePolicyRead.model_validate(policy)
            for policy in policies
            if policy.status == "active"
        ],
        requests=[LeaveRequestRead.model_validate(request) for request in requests],
        balances=balances,
        holidays=[HolidayRead.model_validate(h) for h in holidays],
    )


@me_router.post(
    "/me/leave",
    response_model=LeaveRequestRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[EmployeeAccess],
    responses={409: {"model": ErrorResponse}},
)
async def request_leave(
    data: MyLeaveRequestCreate, session: SessionDep, auth: CurrentAuth
) -> LeaveRequestRead:
    row = await HrmsOpsService(session).create_my_leave_request(
        auth.organization.id, auth.user.id, data
    )
    return LeaveRequestRead.model_validate(row)


async def _my_employee(
    session: SessionDep, organization_id: uuid.UUID, user_id: uuid.UUID
) -> Employee:
    employee = await session.scalar(
        select(Employee).where(
            Employee.organization_id == organization_id,
            Employee.user_id == user_id,
        )
    )
    if employee is None:
        raise NotFoundError("Your login is not linked to an employee record.")
    return employee


def _own_payslip_predicate(employee: Employee) -> ColumnElement[bool]:
    return or_(
        HrmsPayslip.employee_id == employee.id,
        HrmsPayslip.employee_code == employee.employee_code,
    )


async def _my_payslip_row(
    session: SessionDep, organization_id: uuid.UUID, employee: Employee, payslip_id: uuid.UUID
) -> HrmsPayslip:
    row = await session.scalar(
        select(HrmsPayslip)
        .join(
            HrmsPayRun,
            (HrmsPayRun.id == HrmsPayslip.pay_run_id)
            & (HrmsPayRun.organization_id == HrmsPayslip.organization_id),
        )
        .where(
            HrmsPayslip.id == payslip_id,
            HrmsPayslip.organization_id == organization_id,
            _own_payslip_predicate(employee),
            HrmsPayRun.status.in_(("approved", "paid")),
        )
    )
    if row is None:
        raise NotFoundError("Payslip not found.")
    return row


@me_router.get("/me/payslips", response_model=Page[PayslipRead], dependencies=[PayslipOwn])
async def my_payslips(page: PageQuery, session: SessionDep, auth: CurrentAuth) -> Page[PayslipRead]:
    employee = await _my_employee(session, auth.organization.id, auth.user.id)
    own_filter = _own_payslip_predicate(employee)
    query = (
        select(HrmsPayslip)
        .join(
            HrmsPayRun,
            (HrmsPayRun.id == HrmsPayslip.pay_run_id)
            & (HrmsPayRun.organization_id == HrmsPayslip.organization_id),
        )
        .where(
            HrmsPayslip.organization_id == auth.organization.id,
            own_filter,
            HrmsPayRun.status.in_(("approved", "paid")),
        )
        .order_by(HrmsPayRun.pay_month.desc(), HrmsPayslip.id)
    )
    total = await session.scalar(
        select(func.count())
        .select_from(HrmsPayslip)
        .join(
            HrmsPayRun,
            (HrmsPayRun.id == HrmsPayslip.pay_run_id)
            & (HrmsPayRun.organization_id == HrmsPayslip.organization_id),
        )
        .where(
            HrmsPayslip.organization_id == auth.organization.id,
            own_filter,
            HrmsPayRun.status.in_(("approved", "paid")),
        )
    )
    rows = (await session.scalars(query.limit(page.limit).offset(page.offset))).all()
    items = await HrmsOpsService(session).enrich_payslips(auth.organization.id, rows)
    return Page(
        items=items,
        total=total or 0,
        limit=page.limit,
        offset=page.offset,
    )


@me_router.get(
    "/me/regularisation",
    response_model=Page[RegularisationRead],
    dependencies=[EmployeeAccess],
)
async def my_regularisations(
    page: PageQuery, session: SessionDep, auth: CurrentAuth
) -> Page[RegularisationRead]:
    rows_query = (
        select(AttendanceCorrectionRequest)
        .where(
            AttendanceCorrectionRequest.organization_id == auth.organization.id,
            AttendanceCorrectionRequest.raised_by == auth.user.id,
            AttendanceCorrectionRequest.raised_as == "employee",
        )
        .order_by(AttendanceCorrectionRequest.created_at.desc())
    )
    rows = (await session.scalars(rows_query.limit(page.limit).offset(page.offset))).all()
    count = await session.scalar(
        select(func.count())
        .select_from(AttendanceCorrectionRequest)
        .where(
            AttendanceCorrectionRequest.organization_id == auth.organization.id,
            AttendanceCorrectionRequest.raised_by == auth.user.id,
            AttendanceCorrectionRequest.raised_as == "employee",
        )
    )
    return Page(
        items=[RegularisationRead.model_validate(row) for row in rows],
        total=count or 0,
        limit=page.limit,
        offset=page.offset,
    )


@me_router.post(
    "/me/regularisation",
    response_model=RegularisationRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[EmployeeAccess],
    responses={409: {"model": ErrorResponse}},
)
async def request_regularisation(
    data: RegularisationCreate, session: SessionDep, auth: CurrentAuth
) -> RegularisationRead:
    employee = await session.scalar(
        select(Employee).where(
            Employee.organization_id == auth.organization.id,
            Employee.user_id == auth.user.id,
        )
    )
    if employee is None:
        raise NotFoundError("Your login is not linked to an employee record.")
    record = await session.scalar(
        select(AttendanceRecord).where(
            AttendanceRecord.id == data.target_record_id,
            AttendanceRecord.organization_id == auth.organization.id,
            AttendanceRecord.employee_id == employee.id,
        )
    )
    if record is None:
        raise NotFoundError("Attendance record not found.")
    pending = await session.scalar(
        select(AttendanceCorrectionRequest.id).where(
            AttendanceCorrectionRequest.organization_id == auth.organization.id,
            AttendanceCorrectionRequest.target_record_id == record.id,
            AttendanceCorrectionRequest.status == "pending",
        )
    )
    if pending is not None:
        raise ConflictError("A correction request is already pending for this attendance record.")

    row = AttendanceCorrectionRequest(
        organization_id=auth.organization.id,
        target_record_id=record.id,
        raised_by=auth.user.id,
        raised_as="employee",
        proposed_changes={key: value.isoformat() for key, value in data.proposed_changes.items()},
        reason=data.reason,
        evidence_key=data.evidence_key,
    )
    session.add(row)
    await session.flush()
    await tell_hr(
        session,
        auth.organization.id,
        "hrms:muster_verify",
        kind="correction_requested",
        title=f"{employee.full_name} asked for an attendance regularisation",
        body=data.reason,
        link="/hrms/attendance",
        key=event_key("regularisation", row.id),
        actor=auth.user.id,
    )
    await session.commit()
    await session.refresh(row)
    return RegularisationRead.model_validate(row)


@me_router.get("/me/payslips/{payslip_id}", response_model=PayslipRead, dependencies=[PayslipOwn])
async def my_payslip_detail(
    payslip_id: uuid.UUID, session: SessionDep, auth: CurrentAuth
) -> PayslipRead:
    employee = await _my_employee(session, auth.organization.id, auth.user.id)
    row = await _my_payslip_row(session, auth.organization.id, employee, payslip_id)
    return (await HrmsOpsService(session).enrich_payslips(auth.organization.id, [row]))[0]


@me_router.get(
    "/me/payslips/{payslip_id}/pdf",
    dependencies=[PayslipOwn],
    responses={200: {"content": {"application/pdf": {}}}, 404: {"model": ErrorResponse}},
)
async def my_payslip_pdf(
    payslip_id: uuid.UUID,
    session: SessionDep,
    auth: CurrentAuth,
    storage: LogoStorageDep,
) -> Response:
    employee = await _my_employee(session, auth.organization.id, auth.user.id)
    row = await _my_payslip_row(session, auth.organization.id, employee, payslip_id)
    service = HrmsOpsService(session)
    slip = (await service.enrich_payslips(auth.organization.id, [row]))[0]
    name, pdf = await service.render_payslip_pdf(auth, storage, slip)
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": content_disposition("attachment", name)},
    )


@me_router.get("/me/projects", dependencies=[TimesheetOwn])
async def my_timesheet_projects(session: SessionDep, auth: CurrentAuth) -> list[dict[str, str]]:
    return await HrmsOpsService(session).list_my_timesheet_projects(
        auth.organization.id, auth.user.id
    )


@me_router.get("/me/timesheets", response_model=Page[TimesheetRead], dependencies=[TimesheetOwn])
async def my_timesheets(
    page: PageQuery, session: SessionDep, auth: CurrentAuth
) -> Page[TimesheetRead]:
    rows, total = await HrmsOpsService(session).list_my_timesheets(
        auth.organization.id, auth.user.id, limit=page.limit, offset=page.offset
    )
    return Page(
        items=[TimesheetRead.model_validate(r) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@me_router.post(
    "/me/timesheets",
    response_model=TimesheetRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[TimesheetOwn],
    responses={409: {"model": ErrorResponse}},
)
async def create_my_timesheet(
    data: MyTimesheetCreate, session: SessionDep, auth: CurrentAuth
) -> TimesheetRead:
    row = await HrmsOpsService(session).create_my_timesheet(
        auth.organization.id, auth.user.id, data
    )
    return TimesheetRead.model_validate(row)


@me_router.get("/me/appraisals", response_model=Page[AppraisalRead], dependencies=[AppraisalOwn])
async def my_appraisals(
    page: PageQuery, session: SessionDep, auth: CurrentAuth
) -> Page[AppraisalRead]:
    rows, total = await HrmsOpsService(session).list_my_appraisals(
        auth.organization.id, auth.user.id, limit=page.limit, offset=page.offset
    )
    return Page(
        items=[AppraisalRead.model_validate(r) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@me_router.patch(
    "/me/appraisals/{appraisal_id}/self-review",
    response_model=AppraisalRead,
    dependencies=[AppraisalOwn],
    responses={409: {"model": ErrorResponse}},
)
async def submit_my_appraisal_self_review(
    appraisal_id: uuid.UUID,
    data: MyAppraisalSelfReview,
    session: SessionDep,
    auth: CurrentAuth,
) -> AppraisalRead:
    row = await HrmsOpsService(session).submit_my_appraisal_self_review(
        auth.organization.id, auth.user.id, appraisal_id, data
    )
    return AppraisalRead.model_validate(row)
