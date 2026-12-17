"""Tenant-scoped queries for HRMS shifts, rosters, leave, timesheets, payroll, appraisals."""

import uuid
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import ColumnElement, and_, delete, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.hrms.models import (
    AttendanceRecord,
    BiometricDevice,
    Department,
    Employee,
    EmployeeProject,
)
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


class HrmsOpsRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _list_page[T](
        self,
        model: type[T],
        *filters: ColumnElement[bool],
        order_by: tuple[Any, ...],
        limit: int,
        offset: int,
    ) -> tuple[Sequence[T], int]:
        total = (
            await self.session.scalar(select(func.count()).select_from(model).where(*filters)) or 0
        )
        rows = await self.session.scalars(
            select(model).where(*filters).order_by(*order_by).limit(limit).offset(offset)
        )
        return rows.all(), total

    async def add(self, row: Any) -> Any:
        self.session.add(row)
        await self.session.flush()
        return row

    async def employee_for_user(
        self, organization_id: uuid.UUID, user_id: uuid.UUID
    ) -> Employee | None:
        return await self.session.scalar(
            select(Employee).where(
                Employee.organization_id == organization_id,
                Employee.user_id == user_id,
            )
        )

    async def manager_user_for_employee(
        self, organization_id: uuid.UUID, manager_id: uuid.UUID
    ) -> uuid.UUID | None:
        return await self.session.scalar(
            select(Employee.user_id).where(
                Employee.organization_id == organization_id,
                Employee.id == manager_id,
                Employee.status != "exited",
            )
        )

    async def get_shift(self, organization_id: uuid.UUID, shift_id: uuid.UUID) -> HrmsShift | None:
        return await self.session.scalar(
            select(HrmsShift).where(
                HrmsShift.id == shift_id, HrmsShift.organization_id == organization_id
            )
        )

    async def get_shift_by_name(self, organization_id: uuid.UUID, name: str) -> HrmsShift | None:
        return await self.session.scalar(
            select(HrmsShift).where(
                HrmsShift.organization_id == organization_id, HrmsShift.name == name
            )
        )

    async def list_shifts(
        self, organization_id: uuid.UUID, *, status: str | None, limit: int, offset: int
    ) -> tuple[Sequence[HrmsShift], int]:
        filters: list[ColumnElement[bool]] = [HrmsShift.organization_id == organization_id]
        if status is not None:
            filters.append(HrmsShift.status == status)
        return await self._list_page(
            HrmsShift, *filters, order_by=(HrmsShift.name, HrmsShift.id), limit=limit, offset=offset
        )

    async def has_overlapping_roster(
        self,
        organization_id: uuid.UUID,
        employee_code: str,
        start_date: date,
        end_date: date,
        *,
        exclude_roster_id: uuid.UUID | None = None,
    ) -> bool:
        filters: list[ColumnElement[bool]] = [
            HrmsRoster.organization_id == organization_id,
            HrmsRoster.employee_code == employee_code,
            HrmsRoster.status.in_(("scheduled", "active")),
            HrmsRoster.start_date <= end_date,
            HrmsRoster.end_date >= start_date,
        ]
        if exclude_roster_id is not None:
            filters.append(HrmsRoster.id != exclude_roster_id)
        hit = await self.session.scalar(select(HrmsRoster.id).where(*filters))
        return hit is not None

    async def get_roster(
        self, organization_id: uuid.UUID, roster_id: uuid.UUID
    ) -> HrmsRoster | None:
        return await self.session.scalar(
            select(HrmsRoster).where(
                HrmsRoster.id == roster_id, HrmsRoster.organization_id == organization_id
            )
        )

    async def list_rosters(
        self,
        organization_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[HrmsRoster], int]:
        filters: list[ColumnElement[bool]] = [HrmsRoster.organization_id == organization_id]
        if project_id is not None:
            filters.append(HrmsRoster.project_id == project_id)
        if status is not None:
            filters.append(HrmsRoster.status == status)
        return await self._list_page(
            HrmsRoster,
            *filters,
            order_by=(HrmsRoster.start_date.desc(), HrmsRoster.id),
            limit=limit,
            offset=offset,
        )

    async def get_leave_policy(
        self, organization_id: uuid.UUID, policy_id: uuid.UUID
    ) -> HrmsLeavePolicy | None:
        return await self.session.scalar(
            select(HrmsLeavePolicy).where(
                HrmsLeavePolicy.id == policy_id,
                HrmsLeavePolicy.organization_id == organization_id,
            )
        )

    async def get_leave_policy_by_name(
        self, organization_id: uuid.UUID, name: str
    ) -> HrmsLeavePolicy | None:
        return await self.session.scalar(
            select(HrmsLeavePolicy).where(
                HrmsLeavePolicy.organization_id == organization_id, HrmsLeavePolicy.name == name
            )
        )

    async def list_leave_policies(
        self, organization_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[Sequence[HrmsLeavePolicy], int]:
        return await self._list_page(
            HrmsLeavePolicy,
            HrmsLeavePolicy.organization_id == organization_id,
            order_by=(HrmsLeavePolicy.name, HrmsLeavePolicy.id),
            limit=limit,
            offset=offset,
        )

    async def has_overlapping_leave(
        self,
        organization_id: uuid.UUID,
        employee_code: str,
        start_date: date,
        end_date: date,
        *,
        exclude_id: uuid.UUID | None = None,
    ) -> bool:
        filters: list[ColumnElement[bool]] = [
            HrmsLeaveRequest.organization_id == organization_id,
            HrmsLeaveRequest.employee_code == employee_code,
            HrmsLeaveRequest.status.in_(("pending", "approved")),
            HrmsLeaveRequest.start_date <= end_date,
            HrmsLeaveRequest.end_date >= start_date,
        ]
        if exclude_id is not None:
            filters.append(HrmsLeaveRequest.id != exclude_id)
        return await self.session.scalar(select(HrmsLeaveRequest.id).where(*filters)) is not None

    async def approved_leave_days(
        self,
        organization_id: uuid.UUID,
        policy_id: uuid.UUID,
        employee_code: str,
        year: int,
    ) -> Decimal:
        year_start = date(year, 1, 1)
        year_end = date(year, 12, 31)
        used = await self.session.scalar(
            select(func.coalesce(func.sum(HrmsLeaveRequest.days_count), 0)).where(
                HrmsLeaveRequest.organization_id == organization_id,
                HrmsLeaveRequest.policy_id == policy_id,
                HrmsLeaveRequest.employee_code == employee_code,
                HrmsLeaveRequest.status == "approved",
                HrmsLeaveRequest.start_date >= year_start,
                HrmsLeaveRequest.start_date <= year_end,
            )
        )
        return Decimal(str(used or 0))

    async def get_leave_request(
        self, organization_id: uuid.UUID, request_id: uuid.UUID
    ) -> HrmsLeaveRequest | None:
        return await self.session.scalar(
            select(HrmsLeaveRequest).where(
                HrmsLeaveRequest.id == request_id,
                HrmsLeaveRequest.organization_id == organization_id,
            )
        )

    async def list_leave_requests(
        self, organization_id: uuid.UUID, *, status: str | None, limit: int, offset: int
    ) -> tuple[Sequence[HrmsLeaveRequest], int]:
        filters: list[ColumnElement[bool]] = [HrmsLeaveRequest.organization_id == organization_id]
        if status is not None:
            filters.append(HrmsLeaveRequest.status == status)
        return await self._list_page(
            HrmsLeaveRequest,
            *filters,
            order_by=(HrmsLeaveRequest.start_date.desc(), HrmsLeaveRequest.id),
            limit=limit,
            offset=offset,
        )

    async def list_employee_leave_requests(
        self,
        organization_id: uuid.UUID,
        employee_id: uuid.UUID,
        employee_code: str,
        *,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[HrmsLeaveRequest], int]:
        filters: list[ColumnElement[bool]] = [
            HrmsLeaveRequest.organization_id == organization_id,
            or_(
                HrmsLeaveRequest.employee_id == employee_id,
                (
                    HrmsLeaveRequest.employee_id.is_(None)
                    & (HrmsLeaveRequest.employee_code == employee_code)
                ),
            ),
        ]
        if status is not None:
            filters.append(HrmsLeaveRequest.status == status)
        return await self._list_page(
            HrmsLeaveRequest,
            *filters,
            order_by=(HrmsLeaveRequest.start_date.desc(), HrmsLeaveRequest.id),
            limit=limit,
            offset=offset,
        )

    async def get_timesheet_by_day(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        employee_code: str,
        work_date: date,
    ) -> HrmsTimesheet | None:
        return await self.session.scalar(
            select(HrmsTimesheet).where(
                HrmsTimesheet.organization_id == organization_id,
                HrmsTimesheet.project_id == project_id,
                HrmsTimesheet.employee_code == employee_code,
                HrmsTimesheet.work_date == work_date,
            )
        )

    async def get_timesheet(
        self, organization_id: uuid.UUID, timesheet_id: uuid.UUID
    ) -> HrmsTimesheet | None:
        return await self.session.scalar(
            select(HrmsTimesheet).where(
                HrmsTimesheet.id == timesheet_id,
                HrmsTimesheet.organization_id == organization_id,
            )
        )

    async def list_timesheets(
        self,
        organization_id: uuid.UUID,
        *,
        project_id: uuid.UUID | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[HrmsTimesheet], int]:
        filters: list[ColumnElement[bool]] = [HrmsTimesheet.organization_id == organization_id]
        if project_id is not None:
            filters.append(HrmsTimesheet.project_id == project_id)
        if status is not None:
            filters.append(HrmsTimesheet.status == status)
        return await self._list_page(
            HrmsTimesheet,
            *filters,
            order_by=(HrmsTimesheet.work_date.desc(), HrmsTimesheet.id),
            limit=limit,
            offset=offset,
        )

    async def get_salary_by_code(
        self, organization_id: uuid.UUID, employee_code: str
    ) -> HrmsSalaryStructure | None:
        return await self.session.scalar(
            select(HrmsSalaryStructure).where(
                HrmsSalaryStructure.organization_id == organization_id,
                HrmsSalaryStructure.employee_code == employee_code,
            )
        )

    async def list_salary_structures(
        self, organization_id: uuid.UUID, *, status: str | None, limit: int, offset: int
    ) -> tuple[Sequence[HrmsSalaryStructure], int]:
        filters: list[ColumnElement[bool]] = [
            HrmsSalaryStructure.organization_id == organization_id
        ]
        if status is not None:
            filters.append(HrmsSalaryStructure.status == status)
        return await self._list_page(
            HrmsSalaryStructure,
            *filters,
            order_by=(HrmsSalaryStructure.employee_code, HrmsSalaryStructure.id),
            limit=limit,
            offset=offset,
        )

    async def list_active_salaries(
        self, organization_id: uuid.UUID, pay_month: date, next_month: date
    ) -> Sequence[HrmsSalaryStructure]:
        rows = await self.session.scalars(
            select(HrmsSalaryStructure)
            .outerjoin(
                Employee,
                and_(
                    Employee.organization_id == organization_id,
                    or_(
                        Employee.id == HrmsSalaryStructure.employee_id,
                        Employee.employee_code == HrmsSalaryStructure.employee_code,
                    ),
                ),
            )
            .where(
                HrmsSalaryStructure.organization_id == organization_id,
                HrmsSalaryStructure.status == "active",
                or_(
                    and_(
                        Employee.id.is_(None),
                        HrmsSalaryStructure.effective_from < next_month,
                    ),
                    and_(
                        Employee.id.is_not(None),
                        Employee.joined_on < next_month,
                        or_(Employee.exited_on.is_(None), Employee.exited_on >= pay_month),
                    ),
                ),
            )
            .order_by(HrmsSalaryStructure.employee_code)
            .limit(500)
        )
        return rows.unique().all()

    async def month_overtime_hours(
        self, organization_id: uuid.UUID, employee_code: str, month_start: date, next_month: date
    ) -> Decimal:
        total = await self.session.scalar(
            select(func.coalesce(func.sum(HrmsTimesheet.overtime_hours), 0)).where(
                HrmsTimesheet.organization_id == organization_id,
                HrmsTimesheet.employee_code == employee_code,
                HrmsTimesheet.status == "approved",
                HrmsTimesheet.work_date >= month_start,
                HrmsTimesheet.work_date < next_month,
            )
        )
        return Decimal(str(total or 0))

    async def month_unpaid_leave_days(
        self, organization_id: uuid.UUID, employee_code: str, month_start: date, next_month: date
    ) -> Decimal:
        total = await self.session.scalar(
            select(func.coalesce(func.sum(HrmsLeaveRequest.days_count), 0))
            .join(
                HrmsLeavePolicy,
                (HrmsLeaveRequest.policy_id == HrmsLeavePolicy.id)
                & (HrmsLeaveRequest.organization_id == HrmsLeavePolicy.organization_id),
            )
            .where(
                HrmsLeaveRequest.organization_id == organization_id,
                HrmsLeaveRequest.employee_code == employee_code,
                HrmsLeaveRequest.status == "approved",
                HrmsLeavePolicy.is_paid.is_(False),
                HrmsLeaveRequest.start_date >= month_start,
                HrmsLeaveRequest.start_date < next_month,
            )
        )
        return Decimal(str(total or 0))

    async def get_pay_run_by_month(
        self, organization_id: uuid.UUID, pay_month: date
    ) -> HrmsPayRun | None:
        return await self.session.scalar(
            select(HrmsPayRun).where(
                HrmsPayRun.organization_id == organization_id,
                HrmsPayRun.pay_month == pay_month,
            )
        )

    async def get_pay_run(
        self, organization_id: uuid.UUID, pay_run_id: uuid.UUID
    ) -> HrmsPayRun | None:
        return await self.session.scalar(
            select(HrmsPayRun).where(
                HrmsPayRun.id == pay_run_id, HrmsPayRun.organization_id == organization_id
            )
        )

    async def delete_pay_run_payslips(
        self, organization_id: uuid.UUID, pay_run_id: uuid.UUID
    ) -> None:
        await self.session.execute(
            delete(HrmsPayslip).where(
                HrmsPayslip.organization_id == organization_id,
                HrmsPayslip.pay_run_id == pay_run_id,
            )
        )

    async def delete_pay_run(self, row: HrmsPayRun) -> None:
        await self.session.delete(row)

    async def list_pay_runs(
        self, organization_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[Sequence[HrmsPayRun], int]:
        return await self._list_page(
            HrmsPayRun,
            HrmsPayRun.organization_id == organization_id,
            order_by=(HrmsPayRun.pay_month.desc(), HrmsPayRun.id),
            limit=limit,
            offset=offset,
        )

    async def list_payslips(
        self, organization_id: uuid.UUID, pay_run_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[Sequence[HrmsPayslip], int]:
        return await self._list_page(
            HrmsPayslip,
            HrmsPayslip.organization_id == organization_id,
            HrmsPayslip.pay_run_id == pay_run_id,
            order_by=(HrmsPayslip.employee_code, HrmsPayslip.id),
            limit=limit,
            offset=offset,
        )

    async def list_all_payslips(
        self, organization_id: uuid.UUID, pay_run_id: uuid.UUID
    ) -> Sequence[HrmsPayslip]:
        return (
            await self.session.scalars(
                select(HrmsPayslip)
                .where(
                    HrmsPayslip.organization_id == organization_id,
                    HrmsPayslip.pay_run_id == pay_run_id,
                )
                .order_by(HrmsPayslip.employee_code, HrmsPayslip.id)
            )
        ).all()

    async def get_payslip(
        self, organization_id: uuid.UUID, pay_run_id: uuid.UUID, payslip_id: uuid.UUID
    ) -> HrmsPayslip | None:
        return await self.session.scalar(
            select(HrmsPayslip).where(
                HrmsPayslip.id == payslip_id,
                HrmsPayslip.pay_run_id == pay_run_id,
                HrmsPayslip.organization_id == organization_id,
            )
        )

    async def payslip_context(
        self, organization_id: uuid.UUID, rows: Sequence[HrmsPayslip]
    ) -> tuple[
        dict[uuid.UUID, HrmsPayRun],
        dict[uuid.UUID, tuple[Employee, str | None]],
        dict[str, tuple[Employee, str | None]],
    ]:
        if not rows:
            return {}, {}, {}
        run_ids = {row.pay_run_id for row in rows}
        runs = (
            await self.session.scalars(
                select(HrmsPayRun).where(
                    HrmsPayRun.organization_id == organization_id,
                    HrmsPayRun.id.in_(run_ids),
                )
            )
        ).all()
        runs_by_id = {run.id: run for run in runs}

        emp_ids = {row.employee_id for row in rows if row.employee_id is not None}
        emp_codes = {row.employee_code for row in rows if row.employee_code}
        filters: list[ColumnElement[bool]] = []
        if emp_ids:
            filters.append(Employee.id.in_(emp_ids))
        if emp_codes:
            filters.append(Employee.employee_code.in_(emp_codes))
        by_id: dict[uuid.UUID, tuple[Employee, str | None]] = {}
        by_code: dict[str, tuple[Employee, str | None]] = {}
        if filters:
            emp_rows = (
                await self.session.execute(
                    select(Employee, Department.name)
                    .outerjoin(
                        Department,
                        (Department.id == Employee.department_id)
                        & (Department.organization_id == Employee.organization_id),
                    )
                    .where(
                        Employee.organization_id == organization_id,
                        or_(*filters),
                    )
                )
            ).all()
            for emp, dept_name in emp_rows:
                pair = (emp, dept_name)
                by_id[emp.id] = pair
                by_code[emp.employee_code] = pair
        return runs_by_id, by_id, by_code

    async def get_appraisal(
        self, organization_id: uuid.UUID, appraisal_id: uuid.UUID
    ) -> HrmsAppraisal | None:
        return await self.session.scalar(
            select(HrmsAppraisal).where(
                HrmsAppraisal.id == appraisal_id, HrmsAppraisal.organization_id == organization_id
            )
        )

    async def list_appraisals(
        self,
        organization_id: uuid.UUID,
        *,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[HrmsAppraisal], int]:
        filters: list[ColumnElement[bool]] = [HrmsAppraisal.organization_id == organization_id]
        if status is not None:
            filters.append(HrmsAppraisal.status == status)
        return await self._list_page(
            HrmsAppraisal,
            *filters,
            order_by=(HrmsAppraisal.created_at.desc(), HrmsAppraisal.id),
            limit=limit,
            offset=offset,
        )

    async def ops_summary_counts(
        self, organization_id: uuid.UUID, *, project_id: uuid.UUID | None = None
    ) -> dict[str, int]:
        roster_filters: list[ColumnElement[bool]] = [
            HrmsRoster.organization_id == organization_id,
            HrmsRoster.status.in_(("scheduled", "active")),
        ]
        ts_filters: list[ColumnElement[bool]] = [
            HrmsTimesheet.organization_id == organization_id,
            HrmsTimesheet.status == "submitted",
        ]
        if project_id is not None:
            roster_filters.append(HrmsRoster.project_id == project_id)
            ts_filters.append(HrmsTimesheet.project_id == project_id)

        return {
            "scheduled_rosters": (
                await self.session.scalar(
                    select(func.count()).select_from(HrmsRoster).where(*roster_filters)
                )
                or 0
            ),
            "pending_leave_requests": (
                await self.session.scalar(
                    select(func.count())
                    .select_from(HrmsLeaveRequest)
                    .where(
                        HrmsLeaveRequest.organization_id == organization_id,
                        HrmsLeaveRequest.status == "pending",
                    )
                )
                or 0
            ),
            "pending_timesheets": (
                await self.session.scalar(
                    select(func.count()).select_from(HrmsTimesheet).where(*ts_filters)
                )
                or 0
            ),
            "pay_runs": (
                await self.session.scalar(
                    select(func.count())
                    .select_from(HrmsPayRun)
                    .where(HrmsPayRun.organization_id == organization_id)
                )
                or 0
            ),
            "open_appraisals": (
                await self.session.scalar(
                    select(func.count())
                    .select_from(HrmsAppraisal)
                    .where(
                        HrmsAppraisal.organization_id == organization_id,
                        HrmsAppraisal.status != "completed",
                    )
                )
                or 0
            ),
        }

    # --- Biometric sync batches ----------------------------------------------------------------

    async def get_device(
        self, organization_id: uuid.UUID, device_id: uuid.UUID
    ) -> BiometricDevice | None:
        return await self.session.scalar(
            select(BiometricDevice).where(
                BiometricDevice.organization_id == organization_id,
                BiometricDevice.id == device_id,
            )
        )

    async def get_sync_batch_by_code(
        self, organization_id: uuid.UUID, batch_code: str
    ) -> BiometricSyncBatch | None:
        return await self.session.scalar(
            select(BiometricSyncBatch).where(
                BiometricSyncBatch.organization_id == organization_id,
                BiometricSyncBatch.batch_code == batch_code,
            )
        )

    async def get_sync_batch(
        self, organization_id: uuid.UUID, batch_id: uuid.UUID
    ) -> BiometricSyncBatch | None:
        return await self.session.scalar(
            select(BiometricSyncBatch).where(
                BiometricSyncBatch.organization_id == organization_id,
                BiometricSyncBatch.id == batch_id,
            )
        )

    async def list_sync_batches(
        self, organization_id: uuid.UUID, *, device_id: uuid.UUID | None, limit: int, offset: int
    ) -> tuple[Sequence[BiometricSyncBatch], int]:
        filters: list[ColumnElement[bool]] = [BiometricSyncBatch.organization_id == organization_id]
        if device_id is not None:
            filters.append(BiometricSyncBatch.device_id == device_id)
        return await self._list_page(
            BiometricSyncBatch,
            *filters,
            order_by=(BiometricSyncBatch.synced_at.desc(),),
            limit=limit,
            offset=offset,
        )

    async def ghost_roster_absences(
        self, organization_id: uuid.UUID, *, today_date: date, project_id: uuid.UUID | None
    ) -> list[dict[str, Any]]:
        sql = text(
            "SELECT r.employee_code, r.employee_name, r.project_id "
            "FROM hrms_rosters r "
            "JOIN employees e ON e.organization_id = r.organization_id "
            "AND e.employee_code = r.employee_code AND e.status <> 'exited' "
            "WHERE r.organization_id = :org AND r.status = 'active' "
            "AND CAST(:day AS date) BETWEEN r.start_date AND r.end_date "
            "AND (CAST(:project_id AS uuid) IS NULL OR r.project_id = CAST(:project_id AS uuid)) "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM attendance_records a WHERE a.organization_id = r.organization_id "
            "  AND a.employee_id = e.id AND a.work_date = CAST(:day AS date)"
            ") "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM hrms_leave_requests l WHERE l.organization_id = r.organization_id "
            "  AND l.employee_code = r.employee_code AND l.status = 'approved' "
            "  AND CAST(:day AS date) BETWEEN l.start_date AND l.end_date"
            ") "
            "ORDER BY r.employee_name LIMIT 25"
        )
        rows = (
            (
                await self.session.execute(
                    sql, {"org": organization_id, "day": today_date, "project_id": project_id}
                )
            )
            .mappings()
            .all()
        )
        return [dict(r) for r in rows]

    async def unreconciled_batches(
        self, organization_id: uuid.UUID
    ) -> Sequence[BiometricSyncBatch]:
        rows = await self.session.scalars(
            select(BiometricSyncBatch)
            .where(
                BiometricSyncBatch.organization_id == organization_id,
                BiometricSyncBatch.failed_count > 0,
                BiometricSyncBatch.reconciled.is_(False),
            )
            .order_by(BiometricSyncBatch.synced_at.desc())
            .limit(10)
        )
        return rows.all()

    # --- Holidays & leave balances ------------------------------------------------------------

    async def list_holidays(
        self,
        organization_id: uuid.UUID,
        *,
        year: int | None = None,
        project_id: uuid.UUID | None = None,
    ) -> Sequence[HrmsHoliday]:
        filters: list[ColumnElement[bool]] = [
            HrmsHoliday.organization_id == organization_id,
            HrmsHoliday.status == "active",
        ]
        if year is not None:
            filters.append(HrmsHoliday.holiday_date >= date(year, 1, 1))
            filters.append(HrmsHoliday.holiday_date <= date(year, 12, 31))
        if project_id is not None:
            filters.append(
                or_(HrmsHoliday.project_id.is_(None), HrmsHoliday.project_id == project_id)
            )
        rows = await self.session.scalars(
            select(HrmsHoliday).where(*filters).order_by(HrmsHoliday.holiday_date)
        )
        return rows.all()

    async def get_holiday(
        self, organization_id: uuid.UUID, holiday_id: uuid.UUID
    ) -> HrmsHoliday | None:
        return await self.session.scalar(
            select(HrmsHoliday).where(
                HrmsHoliday.organization_id == organization_id,
                HrmsHoliday.id == holiday_id,
            )
        )

    async def employee_project_ids(
        self, organization_id: uuid.UUID, employee_id: uuid.UUID
    ) -> set[uuid.UUID]:
        rows = await self.session.scalars(
            select(EmployeeProject.project_id).where(
                EmployeeProject.organization_id == organization_id,
                EmployeeProject.employee_id == employee_id,
            )
        )
        return set(rows.all())

    async def holiday_dates_for_employee(
        self,
        organization_id: uuid.UUID,
        employee_id: uuid.UUID | None,
        start: date,
        end: date,
    ) -> set[date]:
        project_ids = (
            await self.employee_project_ids(organization_id, employee_id)
            if employee_id is not None
            else set()
        )
        proj_filter: ColumnElement[bool] = (
            or_(HrmsHoliday.project_id.is_(None), HrmsHoliday.project_id.in_(project_ids))
            if project_ids
            else HrmsHoliday.project_id.is_(None)
        )
        rows = await self.session.scalars(
            select(HrmsHoliday.holiday_date).where(
                HrmsHoliday.organization_id == organization_id,
                HrmsHoliday.status == "active",
                HrmsHoliday.holiday_date >= start,
                HrmsHoliday.holiday_date <= end,
                proj_filter,
            )
        )
        return set(rows.all())

    async def list_holidays_for_employee(
        self, organization_id: uuid.UUID, employee_id: uuid.UUID, year: int
    ) -> Sequence[HrmsHoliday]:
        project_ids = await self.employee_project_ids(organization_id, employee_id)
        proj_filter: ColumnElement[bool] = (
            or_(HrmsHoliday.project_id.is_(None), HrmsHoliday.project_id.in_(project_ids))
            if project_ids
            else HrmsHoliday.project_id.is_(None)
        )
        rows = await self.session.scalars(
            select(HrmsHoliday)
            .where(
                HrmsHoliday.organization_id == organization_id,
                HrmsHoliday.status == "active",
                HrmsHoliday.holiday_date >= date(year, 1, 1),
                HrmsHoliday.holiday_date <= date(year, 12, 31),
                proj_filter,
            )
            .order_by(HrmsHoliday.holiday_date)
        )
        return rows.all()

    async def list_leave_adjustments(
        self, organization_id: uuid.UUID, *, year: int, employee_id: uuid.UUID | None = None
    ) -> Sequence[HrmsLeaveAdjustment]:
        filters: list[ColumnElement[bool]] = [
            HrmsLeaveAdjustment.organization_id == organization_id,
            HrmsLeaveAdjustment.year == year,
        ]
        if employee_id is not None:
            filters.append(HrmsLeaveAdjustment.employee_id == employee_id)
        rows = await self.session.scalars(select(HrmsLeaveAdjustment).where(*filters))
        return rows.all()

    async def list_active_employees(self, organization_id: uuid.UUID) -> Sequence[Employee]:
        rows = await self.session.scalars(
            select(Employee)
            .where(Employee.organization_id == organization_id, Employee.status != "exited")
            .order_by(Employee.employee_code)
        )
        return rows.all()

    async def list_year_leave_requests(
        self, organization_id: uuid.UUID, year: int
    ) -> Sequence[HrmsLeaveRequest]:
        rows = await self.session.scalars(
            select(HrmsLeaveRequest).where(
                HrmsLeaveRequest.organization_id == organization_id,
                HrmsLeaveRequest.status.in_(("approved", "pending")),
                HrmsLeaveRequest.start_date >= date(year, 1, 1),
                HrmsLeaveRequest.start_date <= date(year, 12, 31),
            )
        )
        return rows.all()

    # --- Scoped Site Manager leave & timesheets + Employee /me/* -------------------------------

    async def scoped_employee_ids(
        self,
        organization_id: uuid.UUID,
        caller_employee_id: uuid.UUID | None,
        project_ids: set[uuid.UUID] | None,
    ) -> set[uuid.UUID]:
        if project_ids is None:
            # Unrestricted scope
            rows = await self.session.scalars(
                select(Employee.id).where(Employee.organization_id == organization_id)
            )
            return set(rows.all())
        conditions: list[ColumnElement[bool]] = []
        if caller_employee_id is not None:
            conditions.append(Employee.manager_id == caller_employee_id)
        if project_ids:
            ep_sub = select(EmployeeProject.employee_id).where(
                EmployeeProject.organization_id == organization_id,
                EmployeeProject.project_id.in_(project_ids),
            )
            conditions.append(Employee.id.in_(ep_sub))
        if not conditions:
            return set()
        rows = await self.session.scalars(
            select(Employee.id).where(
                Employee.organization_id == organization_id,
                or_(*conditions),
            )
        )
        return set(rows.all())

    async def list_scoped_leave_requests(
        self,
        organization_id: uuid.UUID,
        *,
        employee_ids: set[uuid.UUID],
        exclude_user_id: uuid.UUID,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[HrmsLeaveRequest], int]:
        if not employee_ids:
            return [], 0
        filters: list[ColumnElement[bool]] = [
            HrmsLeaveRequest.organization_id == organization_id,
            HrmsLeaveRequest.employee_id.in_(employee_ids),
            or_(
                HrmsLeaveRequest.user_id.is_(None),
                HrmsLeaveRequest.user_id != exclude_user_id,
            ),
        ]
        if status:
            filters.append(HrmsLeaveRequest.status == status)
        return await self._list_page(
            HrmsLeaveRequest,
            *filters,
            order_by=(HrmsLeaveRequest.created_at.desc(), HrmsLeaveRequest.id),
            limit=limit,
            offset=offset,
        )

    async def list_scoped_timesheets(
        self,
        organization_id: uuid.UUID,
        *,
        project_ids: set[uuid.UUID] | None,
        project_id: uuid.UUID | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[HrmsTimesheet], int]:
        filters: list[ColumnElement[bool]] = [HrmsTimesheet.organization_id == organization_id]
        if project_ids is not None:
            if not project_ids:
                return [], 0
            filters.append(HrmsTimesheet.project_id.in_(project_ids))
        if project_id is not None:
            filters.append(HrmsTimesheet.project_id == project_id)
        if status:
            filters.append(HrmsTimesheet.status == status)
        return await self._list_page(
            HrmsTimesheet,
            *filters,
            order_by=(
                HrmsTimesheet.work_date.desc(),
                HrmsTimesheet.created_at.desc(),
                HrmsTimesheet.id,
            ),
            limit=limit,
            offset=offset,
        )

    async def list_my_timesheets(
        self,
        organization_id: uuid.UUID,
        employee_id: uuid.UUID,
        employee_code: str,
        *,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[HrmsTimesheet], int]:
        filters: list[ColumnElement[bool]] = [
            HrmsTimesheet.organization_id == organization_id,
            or_(
                HrmsTimesheet.employee_id == employee_id,
                HrmsTimesheet.employee_code == employee_code,
            ),
        ]
        return await self._list_page(
            HrmsTimesheet,
            *filters,
            order_by=(
                HrmsTimesheet.work_date.desc(),
                HrmsTimesheet.created_at.desc(),
                HrmsTimesheet.id,
            ),
            limit=limit,
            offset=offset,
        )

    async def list_my_appraisals(
        self,
        organization_id: uuid.UUID,
        employee_id: uuid.UUID,
        employee_code: str,
        *,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[HrmsAppraisal], int]:
        filters: list[ColumnElement[bool]] = [
            HrmsAppraisal.organization_id == organization_id,
            or_(
                HrmsAppraisal.employee_id == employee_id,
                HrmsAppraisal.employee_code == employee_code,
            ),
        ]
        return await self._list_page(
            HrmsAppraisal,
            *filters,
            order_by=(HrmsAppraisal.created_at.desc(), HrmsAppraisal.id),
            limit=limit,
            offset=offset,
        )

    async def attendance_hours_map(
        self,
        organization_id: uuid.UUID,
        pairs: list[tuple[str, date]],
    ) -> dict[tuple[str, date], Decimal]:
        if not pairs:
            return {}
        dates = {d for _, d in pairs}
        stmt = (
            select(
                Employee.employee_code,
                AttendanceRecord.work_date,
                func.sum(
                    func.extract(
                        "epoch",
                        AttendanceRecord.check_out_at - AttendanceRecord.check_in_at,
                    )
                    / 3600.0
                ).label("hours"),
            )
            .join(
                Employee,
                (Employee.id == AttendanceRecord.employee_id)
                & (Employee.organization_id == AttendanceRecord.organization_id),
            )
            .where(
                AttendanceRecord.organization_id == organization_id,
                AttendanceRecord.work_date.in_(dates),
                AttendanceRecord.check_out_at.is_not(None),
            )
            .group_by(Employee.employee_code, AttendanceRecord.work_date)
        )
        rows = (await self.session.execute(stmt)).all()
        return {
            (r.employee_code, r.work_date): Decimal(str(round(float(r.hours), 2)))
            for r in rows
            if r.hours is not None
        }
