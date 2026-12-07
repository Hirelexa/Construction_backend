"""Business rules and transactions for HRMS shifts, rosters, leave, timesheets & payroll."""

import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext
from app.modules.hrms.base import team_scope
from app.modules.hrms.ops_models import (
    BiometricSyncBatch,
    HrmsAppraisal,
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
    LeavePolicyCreate,
    LeaveRequestCreate,
    LeaveReview,
    MyLeaveRequestCreate,
    PayRunCreate,
    PayRunStatusUpdate,
    RosterCreate,
    RosterUpdate,
    SalaryStructureCreate,
    ShiftCreate,
    ShiftUpdate,
    TimesheetCreate,
    TimesheetStatusUpdate,
)
from app.modules.projects.interface import project_exists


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

    async def _in_scope(
        self, ctx: AuthContext, employee_id: uuid.UUID | None, user_id: uuid.UUID | None
    ) -> bool:
        """Whether the caller may act on a record about this person: anyone for a company-wide
        caller, only their direct reports (never themselves) for a team-only one."""
        team = await team_scope(self.session, ctx)
        return team is None or team.covers(employee_id, user_id)

    async def _require_admitted(
        self,
        ctx: AuthContext,
        employee_id: uuid.UUID | None,
        employee_code: str,
        user_id: uuid.UUID | None,
    ) -> None:
        """A team-only caller creates records only for one of their reports, named consistently;
        anyone else (themselves included) reads as not found."""
        team = await team_scope(self.session, ctx)
        if team is not None and not team.admits(employee_id, employee_code, user_id):
            raise NotFoundError("Employee not found.")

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
        for field, value in data.model_dump(exclude_unset=True).items():
            if value is not None:
                setattr(row, field, value)
        await self.session.commit()
        return row

    async def create_roster(self, ctx: AuthContext, data: RosterCreate) -> HrmsRoster:
        organization_id = ctx.organization.id
        await self._require_admitted(ctx, data.employee_id, data.employee_code, data.user_id)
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
        self, ctx: AuthContext, roster_id: uuid.UUID, data: RosterUpdate
    ) -> HrmsRoster:
        row = await self.repo.get_roster(ctx.organization.id, roster_id)
        if row is None or not await self._in_scope(ctx, row.employee_id, row.user_id):
            raise NotFoundError("Roster assignment not found.")
        if row.status in ("completed", "cancelled"):
            raise UnprocessableError("Completed or cancelled rosters cannot be modified.")
        row.status = data.status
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
        self, ctx: AuthContext, data: LeaveRequestCreate
    ) -> HrmsLeaveRequest:
        await self._require_admitted(ctx, data.employee_id, data.employee_code, data.user_id)
        return await self._save_leave_request(
            ctx.organization.id,
            policy_id=data.policy_id,
            employee_code=data.employee_code,
            employee_name=data.employee_name,
            employee_id=data.employee_id,
            user_id=data.user_id,
            start_date=data.start_date,
            end_date=data.end_date,
            days_count=data.days_count,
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
            reason=data.reason,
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
        reason: str | None,
    ) -> HrmsLeaveRequest:
        policy = await self.repo.get_leave_policy(organization_id, policy_id)
        if policy is None:
            raise NotFoundError("Leave policy not found.")
        if policy.status != "active":
            raise UnprocessableError("Leave policy is inactive.")
        if await self.repo.has_overlapping_leave(
            organization_id, employee_code, start_date, end_date
        ):
            raise ConflictError("Employee already has a pending or approved leave on these dates.")
        days = (days_count or Decimal((end_date - start_date).days + 1)).quantize(Decimal("0.1"))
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
            reason=reason,
        )
        await self.repo.add(row)
        await self.session.commit()
        return row

    async def list_leave_requests(
        self, ctx: AuthContext, *, status: str | None, limit: int, offset: int
    ) -> tuple[Sequence[HrmsLeaveRequest], int]:
        """A team-only caller sees their reports' requests; someone who decides leave company-wide
        sees everyone's; anyone else sees their own."""
        organization_id = ctx.organization.id
        team = await team_scope(self.session, ctx)
        if team is not None:
            if team.empty:
                return [], 0
            return await self.repo.list_leave_requests(
                organization_id,
                status=status,
                limit=limit,
                offset=offset,
                employee_ids=team.employee_ids,
                user_ids=team.user_ids,
            )
        if "hrms:leave" in ctx.permissions:
            return await self.repo.list_leave_requests(
                organization_id, status=status, limit=limit, offset=offset
            )
        return await self.list_my_leave_requests(
            organization_id, ctx.user.id, status=status, limit=limit, offset=offset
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
        self, ctx: AuthContext, request_id: uuid.UUID, data: LeaveReview
    ) -> HrmsLeaveRequest:
        organization_id = ctx.organization.id
        row = await self.repo.get_leave_request(organization_id, request_id)
        if row is None or not await self._in_scope(ctx, row.employee_id, row.user_id):
            raise NotFoundError("Leave request not found.")
        if row.status != "pending":
            raise UnprocessableError("Only pending leave requests can be reviewed.")
        if data.status == "approved":
            policy = await self.repo.get_leave_policy(organization_id, row.policy_id)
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
        row.reviewed_by = ctx.user.id
        row.reviewed_at = datetime.now(UTC)
        await self.session.commit()
        return row

    # --- Timesheets -----------------------------------------------------------------------------

    async def create_timesheet(self, ctx: AuthContext, data: TimesheetCreate) -> HrmsTimesheet:
        organization_id = ctx.organization.id
        await self._require_admitted(ctx, data.employee_id, data.employee_code, data.user_id)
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
        ctx: AuthContext,
        *,
        project_id: uuid.UUID | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[HrmsTimesheet], int]:
        team = await team_scope(self.session, ctx)
        if team is not None and team.empty:
            return [], 0
        return await self.repo.list_timesheets(
            ctx.organization.id,
            project_id=project_id,
            status=status,
            limit=limit,
            offset=offset,
            employee_ids=None if team is None else team.employee_ids,
            user_ids=() if team is None else team.user_ids,
        )

    async def update_timesheet_status(
        self, ctx: AuthContext, timesheet_id: uuid.UUID, data: TimesheetStatusUpdate
    ) -> HrmsTimesheet:
        row = await self.repo.get_timesheet(ctx.organization.id, timesheet_id)
        if row is None or not await self._in_scope(ctx, row.employee_id, row.user_id):
            raise NotFoundError("Timesheet entry not found.")
        if row.status == "approved":
            raise UnprocessableError("Approved timesheets cannot be modified.")
        row.status = data.status
        if data.status == "approved":
            row.approved_by = ctx.user.id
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

    async def create_pay_run(self, organization_id: uuid.UUID, data: PayRunCreate) -> HrmsPayRun:
        if await self.repo.get_pay_run_by_month(organization_id, data.pay_month):
            raise ConflictError("Payroll run for this month already exists.")
        salaries = await self.repo.list_active_salaries(organization_id)
        if not salaries:
            raise UnprocessableError(
                "Add at least one active salary structure before running payroll."
            )

        pay_run = HrmsPayRun(organization_id=organization_id, pay_month=data.pay_month)
        await self.repo.add(pay_run)

        next_month = _next_month(data.pay_month)
        total_gross = Decimal("0.00")
        total_deductions = Decimal("0.00")
        total_net = Decimal("0.00")

        for sal in salaries:
            ot_hours = await self.repo.month_overtime_hours(
                organization_id, sal.employee_code, data.pay_month, next_month
            )
            unpaid_days = await self.repo.month_unpaid_leave_days(
                organization_id, sal.employee_code, data.pay_month, next_month
            )
            overtime_pay = (ot_hours * sal.overtime_hourly_rate).quantize(Decimal("0.01"))
            gross_pay = (sal.basic_pay + sal.allowances + overtime_pay).quantize(Decimal("0.01"))
            daily_base = (sal.basic_pay + sal.allowances) / Decimal("30")
            lop_deduction = (unpaid_days * daily_base).quantize(Decimal("0.01"))
            combined_deductions = sal.deductions + lop_deduction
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

    async def create_appraisal(self, ctx: AuthContext, data: AppraisalCreate) -> HrmsAppraisal:
        organization_id = ctx.organization.id
        await self._require_admitted(ctx, data.employee_id, data.employee_code, None)
        if data.project_id is not None:
            await self._require_project(organization_id, data.project_id)
        status = "manager_review" if data.self_rating is not None else "self_review"
        row = HrmsAppraisal(organization_id=organization_id, status=status, **data.model_dump())
        await self.repo.add(row)
        await self.session.commit()
        return row

    async def list_appraisals(
        self, ctx: AuthContext, *, status: str | None, limit: int, offset: int
    ) -> tuple[Sequence[HrmsAppraisal], int]:
        team = await team_scope(self.session, ctx)
        if team is not None and team.empty:
            return [], 0
        return await self.repo.list_appraisals(
            ctx.organization.id,
            status=status,
            limit=limit,
            offset=offset,
            employee_ids=None if team is None else team.employee_ids,
        )

    async def update_appraisal(
        self, ctx: AuthContext, appraisal_id: uuid.UUID, data: AppraisalUpdate
    ) -> HrmsAppraisal:
        row = await self.repo.get_appraisal(ctx.organization.id, appraisal_id)
        if row is None or not await self._in_scope(ctx, row.employee_id, None):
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
