"""Self-service HRMS endpoints scoped to the signed-in employee."""

import uuid
from datetime import date, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import func, select

from app.api.deps import SessionDep
from app.core.errors import ConflictError, ErrorResponse, NotFoundError
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import CurrentAuth, require_module_permission
from app.modules.hrms.alerts import event_key, tell_hr
from app.modules.hrms.attendance import AttendanceService
from app.modules.hrms.models import AttendanceRecord, Employee
from app.modules.hrms.ops_models import HrmsPayRun, HrmsPayslip
from app.modules.hrms.ops_schemas import (
    LeavePolicyRead,
    LeaveRequestRead,
    MyLeaveRequestCreate,
    PayslipRead,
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


class EmployeeLeaveRead(BaseModel):
    policies: list[LeavePolicyRead]
    requests: list[LeaveRequestRead]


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
async def my_attendance(session: SessionDep, auth: CurrentAuth) -> MyAttendance:
    return await AttendanceService(session).mine(auth)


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
    return EmployeeLeaveRead(
        policies=[
            LeavePolicyRead.model_validate(policy)
            for policy in policies
            if policy.status == "active"
        ],
        requests=[LeaveRequestRead.model_validate(request) for request in requests],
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


@me_router.get("/me/payslips", response_model=Page[PayslipRead], dependencies=[EmployeeAccess])
async def my_payslips(page: PageQuery, session: SessionDep, auth: CurrentAuth) -> Page[PayslipRead]:
    employee = await session.scalar(
        select(Employee).where(
            Employee.organization_id == auth.organization.id,
            Employee.user_id == auth.user.id,
        )
    )
    if employee is None:
        raise NotFoundError("Your login is not linked to an employee record.")

    query = (
        select(HrmsPayslip)
        .join(
            HrmsPayRun,
            (HrmsPayRun.id == HrmsPayslip.pay_run_id)
            & (HrmsPayRun.organization_id == HrmsPayslip.organization_id),
        )
        .where(
            HrmsPayslip.organization_id == auth.organization.id,
            HrmsPayslip.employee_code == employee.employee_code,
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
            HrmsPayslip.employee_code == employee.employee_code,
            HrmsPayRun.status.in_(("approved", "paid")),
        )
    )
    rows = (await session.scalars(query.limit(page.limit).offset(page.offset))).all()
    return Page(
        items=[PayslipRead.model_validate(row) for row in rows],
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
