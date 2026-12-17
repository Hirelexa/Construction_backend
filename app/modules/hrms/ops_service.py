"""Business rules and transactions for HRMS shifts, rosters, leave, timesheets & payroll."""

import io
import re
import uuid
import zipfile
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.core.files import FileStorage
from app.core.pdf import Picture, picture
from app.modules.auth.dependencies import AuthContext
from app.modules.auth.interface import organization_logo, organization_signature_file
from app.modules.hrms.alerts import event_key, tell_hr, tell_user
from app.modules.hrms.ops_models import (
    BiometricSyncBatch,
    HrmsAppraisal,
    HrmsHoliday,
    HrmsLeaveAdjustment,
    HrmsLeavePolicy,
    HrmsLeaveRequest,
    HrmsPayRun,
    HrmsPayslip,
    HrmsRoster,
    HrmsSalaryStructure,
    HrmsShift,
    HrmsTimesheet,
)
from app.modules.hrms.ops_repository import HrmsOpsRepository
from app.modules.hrms.ops_schemas import (
    AppraisalCreate,
    AppraisalUpdate,
    BiometricSyncBatchCreate,
    GhostSignalRead,
    GhostSignalsOut,
    HolidayCreate,
    LeaveAdjustmentCreate,
    LeaveBalanceRow,
    LeavePolicyCreate,
    LeaveRequestCreate,
    LeaveReview,
    MyAppraisalSelfReview,
    MyLeaveRequestCreate,
    MyTimesheetCreate,
    PayRunCreate,
    PayRunStatusUpdate,
    PayslipRead,
    RosterCreate,
    RosterUpdate,
    SalaryStructureCreate,
    ShiftCreate,
    ShiftUpdate,
    TimesheetCreate,
    TimesheetRead,
    TimesheetStatusUpdate,
)
from app.modules.hrms.payslip_pdf import PayslipDocument, Signatory, payslip_pdf
from app.modules.projects.interface import project_exists
from app.modules.projects.models import Project


def _next_month(month_start: date) -> date:
    if month_start.month == 12:
        return date(month_start.year + 1, 1, 1)
    return date(month_start.year, month_start.month + 1, 1)


class HrmsOpsService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = HrmsOpsRepository(session)

    async def _require_project(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> None:
        if not await project_exists(self.session, organization_id, project_id):
            raise NotFoundError("Project not found.")

    # --- Shifts & rosters -----------------------------------------------------------------------

    async def create_shift(self, organization_id: uuid.UUID, data: ShiftCreate) -> HrmsShift:
        if await self.repo.get_shift_by_name(organization_id, data.name):
            raise ConflictError("A shift with this name already exists.")
        row = HrmsShift(organization_id=organization_id, **data.model_dump())
        try:
            await self.repo.add(row)
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("A shift with this name already exists.") from exc
        return row

    async def list_shifts(
        self, organization_id: uuid.UUID, *, status: str | None, limit: int, offset: int
    ) -> tuple[Sequence[HrmsShift], int]:
        return await self.repo.list_shifts(
            organization_id, status=status, limit=limit, offset=offset
        )

    async def update_shift(
        self, organization_id: uuid.UUID, shift_id: uuid.UUID, data: ShiftUpdate
    ) -> HrmsShift:
        row = await self.repo.get_shift(organization_id, shift_id)
        if row is None:
            raise NotFoundError("Shift not found.")
        payload = data.model_dump(exclude_unset=True)
        if (
            "name" in payload
            and payload["name"] is not None
            and payload["name"] != row.name
            and await self.repo.get_shift_by_name(organization_id, payload["name"])
        ):
            raise ConflictError("A shift with this name already exists.")
        for field, value in payload.items():
            if value is not None:
                setattr(row, field, value)
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("A shift with this name already exists.") from exc
        return row

    async def create_roster(self, organization_id: uuid.UUID, data: RosterCreate) -> HrmsRoster:
        await self._require_project(organization_id, data.project_id)
        shift = await self.repo.get_shift(organization_id, data.shift_id)
        if shift is None:
            raise NotFoundError("Shift not found.")
        if shift.status != "active":
            raise UnprocessableError("Cannot assign an inactive shift.")
        if await self.repo.has_overlapping_roster(
            organization_id, data.employee_code, data.start_date, data.end_date
        ):
            raise ConflictError("Employee already has an overlapping roster assignment.")
        row = HrmsRoster(organization_id=organization_id, **data.model_dump())
        await self.repo.add(row)
        await self.session.commit()
        return row

    async def list_rosters(
        self,
        organization_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[HrmsRoster], int]:
        return await self.repo.list_rosters(
            organization_id, project_id=project_id, status=status, limit=limit, offset=offset
        )

    async def update_roster(
        self, organization_id: uuid.UUID, roster_id: uuid.UUID, data: RosterUpdate
    ) -> HrmsRoster:
        row = await self.repo.get_roster(organization_id, roster_id)
        if row is None:
            raise NotFoundError("Roster assignment not found.")
        if row.status in ("completed", "cancelled"):
            raise UnprocessableError("Completed or cancelled rosters cannot be modified.")
        payload = data.model_dump(exclude_unset=True)
        if "project_id" in payload and payload["project_id"] is not None:
            await self._require_project(organization_id, payload["project_id"])
        if "shift_id" in payload and payload["shift_id"] is not None:
            shift = await self.repo.get_shift(organization_id, payload["shift_id"])
            if shift is None:
                raise NotFoundError("Shift not found.")
            if shift.status != "active":
                raise UnprocessableError("Cannot assign an inactive shift.")
        next_start = payload.get("start_date") or row.start_date
        next_end = payload.get("end_date") or row.end_date
        if next_end < next_start:
            raise UnprocessableError("end_date must be on or after start_date.")
        next_status = payload.get("status") or row.status
        if (
            next_status in ("scheduled", "active")
            and ("start_date" in payload or "end_date" in payload)
            and await self.repo.has_overlapping_roster(
                organization_id,
                row.employee_code,
                next_start,
                next_end,
                exclude_roster_id=row.id,
            )
        ):
            raise ConflictError("Employee already has an overlapping roster assignment.")
        nullable_fields = {"role_title", "supervisor_name", "notes"}
        for field, value in payload.items():
            if value is not None or field in nullable_fields:
                setattr(row, field, value)
        await self.session.commit()
        return row

    # --- Leave ----------------------------------------------------------------------------------

    async def create_leave_policy(
        self, organization_id: uuid.UUID, data: LeavePolicyCreate
    ) -> HrmsLeavePolicy:
        if await self.repo.get_leave_policy_by_name(organization_id, data.name):
            raise ConflictError("A leave policy with this name already exists.")
        row = HrmsLeavePolicy(organization_id=organization_id, **data.model_dump())
        try:
            await self.repo.add(row)
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("A leave policy with this name already exists.") from exc
        return row

    async def list_leave_policies(
        self, organization_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[Sequence[HrmsLeavePolicy], int]:
        return await self.repo.list_leave_policies(organization_id, limit=limit, offset=offset)

    async def create_leave_request(
        self, organization_id: uuid.UUID, data: LeaveRequestCreate
    ) -> HrmsLeaveRequest:
        return await self._save_leave_request(
            organization_id,
            policy_id=data.policy_id,
            employee_code=data.employee_code,
            employee_name=data.employee_name,
            employee_id=data.employee_id,
            user_id=data.user_id,
            start_date=data.start_date,
            end_date=data.end_date,
            days_count=data.days_count,
            is_half_day=data.is_half_day,
            half_day_session=data.half_day_session,
            handover_to=data.handover_to,
            contact_during_leave=data.contact_during_leave,
            reason=data.reason,
        )

    async def create_my_leave_request(
        self, organization_id: uuid.UUID, user_id: uuid.UUID, data: MyLeaveRequestCreate
    ) -> HrmsLeaveRequest:
        employee = await self.repo.employee_for_user(organization_id, user_id)
        if employee is None or employee.status == "exited":
            raise UnprocessableError(
                "Your account is not linked to an active employee record. Ask HR to link it."
            )
        manager_user_id = (
            await self.repo.manager_user_for_employee(organization_id, employee.manager_id)
            if employee.manager_id is not None
            else None
        )
        return await self._save_leave_request(
            organization_id,
            policy_id=data.policy_id,
            employee_code=employee.employee_code,
            employee_name=employee.full_name,
            employee_id=employee.id,
            user_id=user_id,
            start_date=data.start_date,
            end_date=data.end_date,
            days_count=data.days_count,
            is_half_day=data.is_half_day,
            half_day_session=data.half_day_session,
            handover_to=data.handover_to,
            contact_during_leave=data.contact_during_leave,
            reason=data.reason,
            actor_user_id=user_id,
            manager_user_id=manager_user_id,
        )

    async def _save_leave_request(
        self,
        organization_id: uuid.UUID,
        *,
        policy_id: uuid.UUID,
        employee_code: str,
        employee_name: str,
        employee_id: uuid.UUID | None,
        user_id: uuid.UUID | None,
        start_date: date,
        end_date: date,
        days_count: Decimal | None,
        is_half_day: bool = False,
        half_day_session: str | None = None,
        handover_to: str | None = None,
        contact_during_leave: str | None = None,
        reason: str | None,
        actor_user_id: uuid.UUID | None = None,
        manager_user_id: uuid.UUID | None = None,
    ) -> HrmsLeaveRequest:
        policy = await self.repo.get_leave_policy(organization_id, policy_id)
        if policy is None:
            raise NotFoundError("Leave policy not found.")
        if policy.status != "active":
            raise UnprocessableError("Leave policy is inactive.")
        if is_half_day and not policy.allow_half_day:
            raise UnprocessableError("Half-day leave is not enabled for this policy.")
        if await self.repo.has_overlapping_leave(
            organization_id, employee_code, start_date, end_date
        ):
            raise ConflictError("Employee already has a pending or approved leave on these dates.")
        holidays = await self.repo.holiday_dates_for_employee(
            organization_id, employee_id, start_date, end_date
        )
        if is_half_day:
            if start_date in holidays:
                raise UnprocessableError("Selected half-day falls on a holiday (0 working days).")
            days = Decimal("0.5")
        else:
            working_days = sum(
                1
                for offset in range((end_date - start_date).days + 1)
                if (start_date + timedelta(days=offset)) not in holidays
            )
            if working_days <= 0:
                raise UnprocessableError("Selected dates contain 0 working days (all holidays).")
            days = (
                min(days_count, Decimal(working_days))
                if days_count is not None
                else Decimal(working_days)
            ).quantize(Decimal("0.1"))
        row = HrmsLeaveRequest(
            organization_id=organization_id,
            policy_id=policy_id,
            employee_code=employee_code,
            employee_name=employee_name,
            employee_id=employee_id,
            user_id=user_id,
            start_date=start_date,
            end_date=end_date,
            days_count=days,
            is_half_day=is_half_day,
            half_day_session=half_day_session if is_half_day else None,
            handover_to=handover_to,
            contact_during_leave=contact_during_leave,
            reason=reason,
        )
        await self.repo.add(row)
        if actor_user_id is not None:
            notification_body = (
                f"{policy.name}: {start_date:%d %b %Y} to {end_date:%d %b %Y} ({days} days)"
            )
            key = event_key("leave-requested", row.id)
            if manager_user_id is not None and manager_user_id != actor_user_id:
                await tell_user(
                    self.session,
                    organization_id,
                    manager_user_id,
                    kind="leave_requested",
                    title=f"Leave request from {employee_name}",
                    body=notification_body,
                    link="/hrms",
                    key=key,
                    actor=actor_user_id,
                )
            else:
                await tell_hr(
                    self.session,
                    organization_id,
                    "hrms:leave",
                    kind="leave_requested",
                    title="Leave request needs review",
                    body=f"{employee_name} · {notification_body}",
                    link="/hrms/leave",
                    key=key,
                    actor=actor_user_id,
                )
        await self.session.commit()
        return row

    async def list_leave_requests(
        self, organization_id: uuid.UUID, *, status: str | None, limit: int, offset: int
    ) -> tuple[Sequence[HrmsLeaveRequest], int]:
        return await self.repo.list_leave_requests(
            organization_id, status=status, limit=limit, offset=offset
        )

    async def list_my_leave_requests(
        self,
        organization_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[HrmsLeaveRequest], int]:
        employee = await self.repo.employee_for_user(organization_id, user_id)
        if employee is None:
            return [], 0
        return await self.repo.list_employee_leave_requests(
            organization_id,
            employee.id,
            employee.employee_code,
            status=status,
            limit=limit,
            offset=offset,
        )

    async def review_leave_request(
        self,
        organization_id: uuid.UUID,
        reviewer_id: uuid.UUID,
        request_id: uuid.UUID,
        data: LeaveReview,
        *,
        scoped_employee_ids: set[uuid.UUID] | None = None,
    ) -> HrmsLeaveRequest:
        row = await self.repo.get_leave_request(organization_id, request_id)
        if row is None:
            raise NotFoundError("Leave request not found.")
        if scoped_employee_ids is not None:
            if row.user_id == reviewer_id:
                raise ForbiddenError("You cannot approve or reject your own leave request.")
            if row.employee_id is None or row.employee_id not in scoped_employee_ids:
                raise ForbiddenError("This leave request is outside your team or site scope.")
        if row.status != "pending":
            raise UnprocessableError("Only pending leave requests can be reviewed.")
        policy = await self.repo.get_leave_policy(organization_id, row.policy_id)
        if data.status == "approved":
            if policy is None:
                raise NotFoundError("Leave policy not found.")
            if policy.annual_quota_days > 0:
                used = await self.repo.approved_leave_days(
                    organization_id, row.policy_id, row.employee_code, row.start_date.year
                )
                if used + row.days_count > policy.annual_quota_days:
                    raise UnprocessableError("Annual leave quota exceeded for this employee.")
        row.status = data.status
        row.review_note = data.review_note
        row.reviewed_by = reviewer_id
        row.reviewed_at = datetime.now(UTC)

        target_user_id = row.user_id
        if target_user_id is None and row.employee_id is not None:
            target_user_id = await self.repo.manager_user_for_employee(
                organization_id, row.employee_id
            )
        if target_user_id is not None and target_user_id != reviewer_id:
            policy_name = policy.name if policy is not None else "Leave"
            verb = "approved" if data.status == "approved" else "rejected"
            body = (
                f"{policy_name}: {row.start_date:%d %b %Y} to {row.end_date:%d %b %Y} "
                f"({row.days_count} days)"
            )
            if data.review_note:
                body = f"{body} · {data.review_note}"
            await tell_user(
                self.session,
                organization_id,
                target_user_id,
                kind=f"leave_{data.status}",
                title=f"Leave request {verb}",
                body=body,
                link="/hrms/me/leave",
                key=event_key(f"leave-{data.status}", row.id),
                actor=reviewer_id,
            )

        await self.session.commit()
        return row

    # --- Timesheets -----------------------------------------------------------------------------

    async def create_timesheet(
        self, organization_id: uuid.UUID, data: TimesheetCreate
    ) -> HrmsTimesheet:
        await self._require_project(organization_id, data.project_id)
        if await self.repo.get_timesheet_by_day(
            organization_id, data.project_id, data.employee_code, data.work_date
        ):
            raise ConflictError("Timesheet entry for this employee, site, and date already exists.")
        initial_status = "submitted" if data.submit else "draft"
        payload = data.model_dump(exclude={"submit"})
        row = HrmsTimesheet(organization_id=organization_id, status=initial_status, **payload)
        try:
            await self.repo.add(row)
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(
                "Timesheet entry for this employee, site, and date already exists."
            ) from exc
        return row

    async def list_timesheets(
        self,
        organization_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None,
        status: str | None,
        limit: int,
        offset: int,
        scoped_project_ids: set[uuid.UUID] | None = None,
    ) -> tuple[list[TimesheetRead], int]:
        rows, total = await self.repo.list_scoped_timesheets(
            organization_id,
            project_ids=scoped_project_ids,
            project_id=project_id,
            status=status,
            limit=limit,
            offset=offset,
        )
        hours_map = await self.repo.attendance_hours_map(
            organization_id, [(r.employee_code, r.work_date) for r in rows]
        )
        items = [
            TimesheetRead.model_validate(r).model_copy(
                update={"attendance_hours": hours_map.get((r.employee_code, r.work_date))}
            )
            for r in rows
        ]
        return items, total

    async def update_timesheet_status(
        self,
        organization_id: uuid.UUID,
        approver_id: uuid.UUID,
        timesheet_id: uuid.UUID,
        data: TimesheetStatusUpdate,
        *,
        scoped_project_ids: set[uuid.UUID] | None = None,
    ) -> HrmsTimesheet:
        row = await self.repo.get_timesheet(organization_id, timesheet_id)
        if row is None:
            raise NotFoundError("Timesheet entry not found.")
        if scoped_project_ids is not None and row.project_id not in scoped_project_ids:
            raise ForbiddenError("Timesheet is outside your site scope.")
        if row.status == "approved":
            raise UnprocessableError("Approved timesheets cannot be modified.")
        row.status = data.status
        if data.status == "rejected":
            row.rejection_note = data.rejection_note
        elif data.status == "approved":
            row.rejection_note = None
            row.approved_by = approver_id
            row.approved_at = datetime.now(UTC)
        await self.session.commit()
        return row

    # --- Payroll & performance ------------------------------------------------------------------

    async def upsert_salary_structure(
        self, organization_id: uuid.UUID, data: SalaryStructureCreate
    ) -> HrmsSalaryStructure:
        existing = await self.repo.get_salary_by_code(organization_id, data.employee_code)
        if existing is not None:
            for field, value in data.model_dump().items():
                setattr(existing, field, value)
            existing.status = "active"
            await self.session.commit()
            return existing
        row = HrmsSalaryStructure(organization_id=organization_id, **data.model_dump())
        await self.repo.add(row)
        await self.session.commit()
        return row

    async def list_salary_structures(
        self, organization_id: uuid.UUID, *, status: str | None, limit: int, offset: int
    ) -> tuple[Sequence[HrmsSalaryStructure], int]:
        return await self.repo.list_salary_structures(
            organization_id, status=status, limit=limit, offset=offset
        )

    async def _populate_pay_run_payslips(
        self,
        organization_id: uuid.UUID,
        pay_run: HrmsPayRun,
        salaries: Sequence[HrmsSalaryStructure],
    ) -> None:
        next_month = _next_month(pay_run.pay_month)
        total_gross = Decimal("0.00")
        total_deductions = Decimal("0.00")
        total_net = Decimal("0.00")

        for sal in salaries:
            ot_hours = await self.repo.month_overtime_hours(
                organization_id, sal.employee_code, pay_run.pay_month, next_month
            )
            unpaid_days = await self.repo.month_unpaid_leave_days(
                organization_id, sal.employee_code, pay_run.pay_month, next_month
            )
            overtime_pay = (ot_hours * sal.overtime_hourly_rate).quantize(Decimal("0.01"))
            gross_pay = (sal.basic_pay + sal.allowances + overtime_pay).quantize(Decimal("0.01"))
            daily_base = (sal.basic_pay + sal.allowances) / Decimal("30")
            lop_deduction = (unpaid_days * daily_base).quantize(Decimal("0.01"))
            combined_deductions = (
                sal.epf_contribution + sal.professional_tax + sal.deductions + lop_deduction
            )
            net_pay = max(
                Decimal("0.00"), (gross_pay - combined_deductions).quantize(Decimal("0.01"))
            )

            payslip = HrmsPayslip(
                organization_id=organization_id,
                pay_run_id=pay_run.id,
                employee_code=sal.employee_code,
                employee_name=sal.employee_name,
                employee_id=sal.employee_id,
                basic_pay=sal.basic_pay,
                allowances=sal.allowances,
                overtime_hours=ot_hours,
                overtime_pay=overtime_pay,
                gross_pay=gross_pay,
                unpaid_leave_days=unpaid_days,
                lop_deduction=lop_deduction,
                epf_contribution=sal.epf_contribution,
                professional_tax=sal.professional_tax,
                other_deductions=sal.deductions,
                net_pay=net_pay,
            )
            await self.repo.add(payslip)
            total_gross += gross_pay
            total_deductions += combined_deductions
            total_net += net_pay

        pay_run.employee_count = len(salaries)
        pay_run.total_gross = total_gross.quantize(Decimal("0.01"))
        pay_run.total_deductions = total_deductions.quantize(Decimal("0.01"))
        pay_run.total_net = total_net.quantize(Decimal("0.01"))

    async def create_pay_run(self, organization_id: uuid.UUID, data: PayRunCreate) -> HrmsPayRun:
        if await self.repo.get_pay_run_by_month(organization_id, data.pay_month):
            raise ConflictError("Payroll run for this month already exists.")
        salaries = await self.repo.list_active_salaries(
            organization_id, data.pay_month, _next_month(data.pay_month)
        )
        if not salaries:
            raise UnprocessableError(
                "No employees active during this month have a salary structure set up."
            )

        pay_run = HrmsPayRun(organization_id=organization_id, pay_month=data.pay_month)
        await self.repo.add(pay_run)
        await self._populate_pay_run_payslips(organization_id, pay_run, salaries)
        await self.session.commit()
        return pay_run

    async def list_pay_runs(
        self, organization_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[Sequence[HrmsPayRun], int]:
        return await self.repo.list_pay_runs(organization_id, limit=limit, offset=offset)

    async def list_payslips(
        self, organization_id: uuid.UUID, pay_run_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[Sequence[HrmsPayslip], int]:
        if await self.repo.get_pay_run(organization_id, pay_run_id) is None:
            raise NotFoundError("Pay run not found.")
        return await self.repo.list_payslips(
            organization_id, pay_run_id, limit=limit, offset=offset
        )

    async def enrich_payslips(
        self, organization_id: uuid.UUID, rows: Sequence[HrmsPayslip]
    ) -> list[PayslipRead]:
        runs_by_id, by_id, by_code = await self.repo.payslip_context(organization_id, rows)
        out: list[PayslipRead] = []
        for row in rows:
            run = runs_by_id.get(row.pay_run_id)
            emp_pair = (
                by_id.get(row.employee_id) if row.employee_id is not None else None
            ) or by_code.get(row.employee_code)
            emp = emp_pair[0] if emp_pair else None
            dept_name = emp_pair[1] if emp_pair else None
            out.append(
                PayslipRead(
                    id=row.id,
                    pay_run_id=row.pay_run_id,
                    employee_id=emp.id if emp is not None else row.employee_id,
                    employee_code=row.employee_code,
                    employee_name=row.employee_name,
                    pay_month=run.pay_month if run is not None else None,
                    pay_run_status=run.status if run is not None else None,
                    paid_at=run.paid_at if run is not None else None,
                    designation=emp.designation if emp is not None else None,
                    department_name=dept_name,
                    employment_type=emp.employment_type if emp is not None else None,
                    joined_on=emp.joined_on if emp is not None else None,
                    statutory_uan=emp.statutory_uan if emp is not None else None,
                    pf_no=emp.pf_no if emp is not None else None,
                    esic_no=emp.esic_no if emp is not None else None,
                    pan_last4=emp.pan_last4 if emp is not None else None,
                    bank_name=emp.bank_name if emp is not None else None,
                    bank_ifsc=emp.bank_ifsc if emp is not None else None,
                    bank_account_last4=emp.bank_account_last4 if emp is not None else None,
                    basic_pay=row.basic_pay,
                    allowances=row.allowances,
                    overtime_hours=row.overtime_hours,
                    overtime_pay=row.overtime_pay,
                    gross_pay=row.gross_pay,
                    unpaid_leave_days=row.unpaid_leave_days,
                    lop_deduction=row.lop_deduction,
                    epf_contribution=row.epf_contribution,
                    professional_tax=row.professional_tax,
                    other_deductions=row.other_deductions,
                    total_deductions=(
                        row.lop_deduction
                        + row.epf_contribution
                        + row.professional_tax
                        + row.other_deductions
                    ).quantize(Decimal("0.01")),
                    net_pay=row.net_pay,
                )
            )
        return out

    async def list_payslips_enriched(
        self, organization_id: uuid.UUID, pay_run_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[list[PayslipRead], int]:
        rows, total = await self.list_payslips(
            organization_id, pay_run_id, limit=limit, offset=offset
        )
        return await self.enrich_payslips(organization_id, rows), total

    async def payslip_signatory(
        self, organization_id: uuid.UUID, storage: FileStorage
    ) -> Signatory | None:
        """Who signs the payslips. None when there is no signature, or a PDF cannot hold it."""
        found = await organization_signature_file(self.session, storage, organization_id)
        drawn = picture(found.data, found.content_type) if found else None
        return Signatory(drawn, found.name, found.title) if found and drawn else None

    async def _payslip_branding(
        self, organization_id: uuid.UUID, storage: FileStorage, *, signed: bool
    ) -> tuple[Picture | None, Signatory | None]:
        logo = await organization_logo(self.session, storage, organization_id)
        signatory = await self.payslip_signatory(organization_id, storage) if signed else None
        return (picture(*logo) if logo else None), signatory

    def _build_payslip_pdf(
        self,
        company_name: str,
        slip: PayslipRead,
        logo: Picture | None,
        signatory: Signatory | None,
    ) -> tuple[str, bytes]:
        if slip.pay_run_status not in ("approved", "paid"):
            signatory = None  # a draft can still be recalculated, so nobody has signed it
        doc = PayslipDocument(
            company=company_name,
            employee_code=slip.employee_code,
            employee_name=slip.employee_name,
            pay_month=slip.pay_month,
            pay_run_status=slip.pay_run_status,
            paid_at=slip.paid_at,
            designation=slip.designation,
            department_name=slip.department_name,
            employment_type=slip.employment_type,
            joined_on=slip.joined_on,
            statutory_uan=slip.statutory_uan,
            pf_no=slip.pf_no,
            esic_no=slip.esic_no,
            pan_last4=slip.pan_last4,
            bank_name=slip.bank_name,
            bank_ifsc=slip.bank_ifsc,
            bank_account_last4=slip.bank_account_last4,
            basic_pay=slip.basic_pay,
            allowances=slip.allowances,
            overtime_hours=slip.overtime_hours,
            overtime_pay=slip.overtime_pay,
            gross_pay=slip.gross_pay,
            unpaid_leave_days=slip.unpaid_leave_days,
            lop_deduction=slip.lop_deduction,
            epf_contribution=slip.epf_contribution,
            professional_tax=slip.professional_tax,
            other_deductions=slip.other_deductions,
            total_deductions=slip.total_deductions
            if slip.total_deductions is not None
            else (
                slip.lop_deduction
                + slip.epf_contribution
                + slip.professional_tax
                + slip.other_deductions
            ).quantize(Decimal("0.01")),
            net_pay=slip.net_pay,
        )
        code = re.sub(r"[^A-Za-z0-9._-]+", "-", slip.employee_code).strip("-") or "employee"
        period = slip.pay_month.strftime("%Y-%m") if slip.pay_month is not None else "payslip"
        filename = f"Payslip-{code}-{period}.pdf"
        return filename, payslip_pdf(doc, logo, signatory)

    async def render_payslip_pdf(
        self, auth: AuthContext, storage: FileStorage, slip: PayslipRead, *, signed: bool = True
    ) -> tuple[str, bytes]:
        branding = await self._payslip_branding(auth.organization.id, storage, signed=signed)
        return self._build_payslip_pdf(auth.organization.name, slip, *branding)

    async def pay_run_payslip_pdf(
        self,
        auth: AuthContext,
        storage: FileStorage,
        pay_run_id: uuid.UUID,
        payslip_id: uuid.UUID,
        *,
        signed: bool = True,
    ) -> tuple[str, bytes]:
        org_id = auth.organization.id
        if await self.repo.get_pay_run(org_id, pay_run_id) is None:
            raise NotFoundError("Pay run not found.")
        row = await self.repo.get_payslip(org_id, pay_run_id, payslip_id)
        if row is None:
            raise NotFoundError("Payslip not found.")
        enriched = (await self.enrich_payslips(org_id, [row]))[0]
        return await self.render_payslip_pdf(auth, storage, enriched, signed=signed)

    async def pay_run_payslips_zip(
        self,
        auth: AuthContext,
        storage: FileStorage,
        pay_run_id: uuid.UUID,
        *,
        signed: bool = True,
    ) -> tuple[str, bytes]:
        org_id = auth.organization.id
        run = await self.repo.get_pay_run(org_id, pay_run_id)
        if run is None:
            raise NotFoundError("Pay run not found.")
        rows = await self.repo.list_all_payslips(org_id, pay_run_id)
        if not rows:
            raise NotFoundError("No payslips found for this pay run.")
        enriched = await self.enrich_payslips(org_id, rows)
        branding = await self._payslip_branding(org_id, storage, signed=signed)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for slip in enriched:
                filename, pdf = self._build_payslip_pdf(auth.organization.name, slip, *branding)
                zf.writestr(filename, pdf)
        return f"Payslips-{run.pay_month:%Y-%m}.zip", buf.getvalue()

    async def update_pay_run_status(
        self, organization_id: uuid.UUID, pay_run_id: uuid.UUID, data: PayRunStatusUpdate
    ) -> HrmsPayRun:
        row = await self.repo.get_pay_run(organization_id, pay_run_id)
        if row is None:
            raise NotFoundError("Pay run not found.")
        if row.status == "paid":
            raise UnprocessableError("Paid payroll runs cannot be changed.")
        if data.status == "paid" and row.status != "approved":
            raise UnprocessableError("Pay run must be approved before marking paid.")
        now = datetime.now(UTC)
        row.status = data.status
        if data.status == "approved":
            row.approved_at = now
        elif data.status == "paid":
            row.paid_at = now
        await self.session.commit()
        return row

    async def recalculate_pay_run(
        self, organization_id: uuid.UUID, pay_run_id: uuid.UUID
    ) -> HrmsPayRun:
        pay_run = await self.repo.get_pay_run(organization_id, pay_run_id)
        if pay_run is None:
            raise NotFoundError("Pay run not found.")
        if pay_run.status != "draft":
            raise UnprocessableError("Only draft payroll runs can be recalculated.")
        salaries = await self.repo.list_active_salaries(
            organization_id, pay_run.pay_month, _next_month(pay_run.pay_month)
        )
        if not salaries:
            raise UnprocessableError(
                "No employees active during this month have a salary structure set up."
            )
        await self.repo.delete_pay_run_payslips(organization_id, pay_run.id)
        await self.session.flush()
        await self._populate_pay_run_payslips(organization_id, pay_run, salaries)
        await self.session.commit()
        await self.session.refresh(pay_run)
        return pay_run

    async def delete_pay_run(self, organization_id: uuid.UUID, pay_run_id: uuid.UUID) -> None:
        pay_run = await self.repo.get_pay_run(organization_id, pay_run_id)
        if pay_run is None:
            raise NotFoundError("Pay run not found.")
        if pay_run.status != "draft":
            raise UnprocessableError("Only draft payroll runs can be deleted.")
        await self.repo.delete_pay_run(pay_run)
        await self.session.commit()

    async def create_appraisal(
        self, organization_id: uuid.UUID, data: AppraisalCreate
    ) -> HrmsAppraisal:
        if data.project_id is not None:
            await self._require_project(organization_id, data.project_id)
        status = "manager_review" if data.self_rating is not None else "self_review"
        row = HrmsAppraisal(organization_id=organization_id, status=status, **data.model_dump())
        await self.repo.add(row)
        await self.session.commit()
        return row

    async def list_appraisals(
        self, organization_id: uuid.UUID, *, status: str | None, limit: int, offset: int
    ) -> tuple[Sequence[HrmsAppraisal], int]:
        return await self.repo.list_appraisals(
            organization_id, status=status, limit=limit, offset=offset
        )

    async def update_appraisal(
        self, organization_id: uuid.UUID, appraisal_id: uuid.UUID, data: AppraisalUpdate
    ) -> HrmsAppraisal:
        row = await self.repo.get_appraisal(organization_id, appraisal_id)
        if row is None:
            raise NotFoundError("Appraisal not found.")
        for field, value in data.model_dump(exclude_unset=True).items():
            if value is not None:
                setattr(row, field, value)
        await self.session.commit()
        return row

    # --- Biometric sync batches & ghost-labor signals ------------------------------------------

    async def create_sync_batch(
        self, organization_id: uuid.UUID, data: BiometricSyncBatchCreate
    ) -> BiometricSyncBatch:
        if await self.repo.get_device(organization_id, data.device_id) is None:
            raise NotFoundError("Biometric device not found.")
        if await self.repo.get_sync_batch_by_code(organization_id, data.batch_code) is not None:
            raise ConflictError("A sync batch with this code already exists.")
        batch_status = (
            "failed"
            if data.processed_count == 0 and data.failed_count > 0
            else "partial"
            if data.failed_count > 0
            else "success"
        )
        row = BiometricSyncBatch(
            organization_id=organization_id,
            device_id=data.device_id,
            batch_code=data.batch_code,
            received_count=data.received_count,
            processed_count=data.processed_count,
            failed_count=data.failed_count,
            status=batch_status,
            error_summary=data.error_summary,
        )
        await self.repo.add(row)
        await self.session.commit()
        return row

    async def list_sync_batches(
        self, organization_id: uuid.UUID, *, device_id: uuid.UUID | None, limit: int, offset: int
    ) -> tuple[Sequence[BiometricSyncBatch], int]:
        return await self.repo.list_sync_batches(
            organization_id, device_id=device_id, limit=limit, offset=offset
        )

    async def reconcile_sync_batch(
        self, organization_id: uuid.UUID, batch_id: uuid.UUID
    ) -> BiometricSyncBatch:
        row = await self.repo.get_sync_batch(organization_id, batch_id)
        if row is None:
            raise NotFoundError("Biometric sync batch not found.")
        if not row.reconciled:
            row.reconciled = True
            row.reconciled_at = datetime.now(UTC)
            await self.session.commit()
        return row

    async def ghost_signals(
        self, organization_id: uuid.UUID, *, project_id: uuid.UUID | None
    ) -> GhostSignalsOut:
        today_date = datetime.now(UTC).date()
        absences = await self.repo.ghost_roster_absences(
            organization_id, today_date=today_date, project_id=project_id
        )
        signals = [
            GhostSignalRead(
                employee_code=r["employee_code"],
                employee_name=r["employee_name"],
                project_id=r["project_id"],
                signal_type="missing_attendance",
                severity="warning",
                detail="Active site roster allocation today with no punch or approved leave.",
            )
            for r in absences
        ]
        batches = await self.repo.unreconciled_batches(organization_id)
        for batch in batches:
            signals.append(
                GhostSignalRead(
                    employee_code=batch.batch_code,
                    employee_name="Biometric device batch",
                    project_id=None,
                    signal_type="biometric_mismatch",
                    severity="warning",
                    detail=(
                        f"{batch.failed_count} failed template(s) awaiting reconciliation"
                        + (f" ({batch.error_summary})" if batch.error_summary else "")
                    ),
                )
            )
        return GhostSignalsOut(
            items=signals,
            advisory_note=(
                "Ghost-labor verification signals are advisory — they require human "
                "investigation, never automatic action."
            ),
        )

    # --- Holidays & Leave Balances ------------------------------------------------------------

    async def list_holidays(
        self,
        organization_id: uuid.UUID,
        *,
        year: int | None = None,
        project_id: uuid.UUID | None = None,
    ) -> Sequence[HrmsHoliday]:
        return await self.repo.list_holidays(organization_id, year=year, project_id=project_id)

    async def create_holiday(self, organization_id: uuid.UUID, data: HolidayCreate) -> HrmsHoliday:
        if data.project_id is not None:
            await self._require_project(organization_id, data.project_id)
        row = HrmsHoliday(organization_id=organization_id, **data.model_dump())
        await self.repo.add(row)
        await self.session.commit()
        return row

    async def delete_holiday(self, organization_id: uuid.UUID, holiday_id: uuid.UUID) -> None:
        row = await self.repo.get_holiday(organization_id, holiday_id)
        if row is None:
            raise NotFoundError("Holiday not found.")
        await self.session.delete(row)
        await self.session.commit()

    async def create_leave_adjustment(
        self, organization_id: uuid.UUID, actor_id: uuid.UUID, data: LeaveAdjustmentCreate
    ) -> HrmsLeaveAdjustment:
        policy = await self.repo.get_leave_policy(organization_id, data.policy_id)
        if policy is None:
            raise NotFoundError("Leave policy not found.")
        row = HrmsLeaveAdjustment(
            organization_id=organization_id,
            created_by=actor_id,
            **data.model_dump(),
        )
        await self.repo.add(row)
        await self.session.commit()
        return row

    async def compute_leave_balances(
        self,
        organization_id: uuid.UUID,
        *,
        year: int,
        employee_id: uuid.UUID | None = None,
    ) -> list[LeaveBalanceRow]:
        policies, _ = await self.repo.list_leave_policies(organization_id, limit=100, offset=0)
        active_policies = [p for p in policies if p.status == "active"]
        employees = await self.repo.list_active_employees(organization_id)
        if employee_id is not None:
            employees = [e for e in employees if e.id == employee_id]
        adjustments = await self.repo.list_leave_adjustments(
            organization_id, year=year, employee_id=employee_id
        )
        requests = await self.repo.list_year_leave_requests(organization_id, year)

        adj_map: dict[tuple[uuid.UUID, uuid.UUID], tuple[Decimal, Decimal]] = {}
        for a in adjustments:
            key = (a.employee_id, a.policy_id)
            prev_open, prev_adj = adj_map.get(key, (Decimal("0.0"), Decimal("0.0")))
            adj_map[key] = (
                a.opening_balance if a.opening_balance > 0 else prev_open,
                prev_adj + a.adjustment_days,
            )

        used_map: dict[tuple[str, uuid.UUID], Decimal] = {}
        pending_map: dict[tuple[str, uuid.UUID], Decimal] = {}
        for r in requests:
            req_key = (r.employee_code, r.policy_id)
            if r.status == "approved":
                used_map[req_key] = used_map.get(req_key, Decimal("0.0")) + r.days_count
            elif r.status == "pending":
                pending_map[req_key] = pending_map.get(req_key, Decimal("0.0")) + r.days_count

        rows: list[LeaveBalanceRow] = []
        for emp in employees:
            for pol in active_policies:
                opening, adj = adj_map.get(
                    (emp.id, pol.id), (pol.annual_quota_days, Decimal("0.0"))
                )
                used = used_map.get((emp.employee_code, pol.id), Decimal("0.0"))
                pending = pending_map.get((emp.employee_code, pol.id), Decimal("0.0"))
                available = max(Decimal("0.0"), opening + adj - used - pending)
                rows.append(
                    LeaveBalanceRow(
                        employee_id=emp.id,
                        employee_code=emp.employee_code,
                        employee_name=emp.full_name,
                        policy_id=pol.id,
                        policy_code=pol.code,
                        policy_name=pol.name,
                        year=year,
                        opening_balance=opening,
                        adjusted_days=adj,
                        used_days=used,
                        pending_days=pending,
                        available_days=available,
                    )
                )
        return rows

    # --- Employee /me/* Timesheets & Appraisals -----------------------------------------------

    async def list_my_timesheet_projects(
        self, organization_id: uuid.UUID, user_id: uuid.UUID
    ) -> list[dict[str, str]]:
        employee = await self.repo.employee_for_user(organization_id, user_id)
        if employee is None or employee.status == "exited":
            return []
        assigned = await self.repo.employee_project_ids(organization_id, employee.id)
        stmt = (
            select(Project.id, Project.name, Project.status)
            .where(Project.organization_id == organization_id, Project.status != "archived")
            .order_by(Project.name, Project.id)
        )
        if assigned:
            stmt = stmt.where(Project.id.in_(assigned))
        rows = (await self.session.execute(stmt)).all()
        return [{"id": str(r.id), "name": r.name, "status": r.status} for r in rows]

    async def create_my_timesheet(
        self, organization_id: uuid.UUID, user_id: uuid.UUID, data: MyTimesheetCreate
    ) -> HrmsTimesheet:
        employee = await self.repo.employee_for_user(organization_id, user_id)
        if employee is None or employee.status == "exited":
            raise UnprocessableError("Your login is not linked to an active employee record.")
        await self._require_project(organization_id, data.project_id)
        assigned_projects = await self.repo.employee_project_ids(organization_id, employee.id)
        if assigned_projects and data.project_id not in assigned_projects:
            raise ForbiddenError("You are not assigned to this project.")
        if await self.repo.get_timesheet_by_day(
            organization_id, data.project_id, employee.employee_code, data.work_date
        ):
            raise ConflictError("Timesheet entry for this site and date already exists.")
        initial_status = "submitted" if data.submit else "draft"
        row = HrmsTimesheet(
            organization_id=organization_id,
            project_id=data.project_id,
            employee_code=employee.employee_code,
            employee_name=employee.full_name,
            employee_id=employee.id,
            user_id=user_id,
            work_date=data.work_date,
            task_category=data.task_category,
            regular_hours=data.regular_hours,
            overtime_hours=data.overtime_hours,
            activity_id=data.activity_id,
            notes=data.notes,
            status=initial_status,
        )
        await self.repo.add(row)
        await self.session.commit()
        return row

    async def list_my_timesheets(
        self, organization_id: uuid.UUID, user_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[Sequence[HrmsTimesheet], int]:
        employee = await self.repo.employee_for_user(organization_id, user_id)
        if employee is None:
            raise NotFoundError("Your login is not linked to an employee record.")
        return await self.repo.list_my_timesheets(
            organization_id, employee.id, employee.employee_code, limit=limit, offset=offset
        )

    async def list_my_appraisals(
        self, organization_id: uuid.UUID, user_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[Sequence[HrmsAppraisal], int]:
        employee = await self.repo.employee_for_user(organization_id, user_id)
        if employee is None:
            raise NotFoundError("Your login is not linked to an employee record.")
        return await self.repo.list_my_appraisals(
            organization_id, employee.id, employee.employee_code, limit=limit, offset=offset
        )

    async def submit_my_appraisal_self_review(
        self,
        organization_id: uuid.UUID,
        user_id: uuid.UUID,
        appraisal_id: uuid.UUID,
        data: MyAppraisalSelfReview,
    ) -> HrmsAppraisal:
        employee = await self.repo.employee_for_user(organization_id, user_id)
        if employee is None:
            raise NotFoundError("Your login is not linked to an employee record.")
        row = await self.repo.get_appraisal(organization_id, appraisal_id)
        if row is None or (
            row.employee_id != employee.id and row.employee_code != employee.employee_code
        ):
            raise NotFoundError("Appraisal not found.")
        if row.status != "self_review":
            raise ConflictError("Self-review is locked once the cycle moves past self_review.")
        row.self_rating = data.self_rating
        row.self_assessment_notes = data.self_assessment_notes
        row.self_submitted_at = datetime.now(UTC)
        await self.session.commit()
        return row
