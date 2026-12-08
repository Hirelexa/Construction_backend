"""Site assignment checks and worker attendance transaction rules."""

import uuid
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.auth_service import AuthContext
from app.modules.hrms.labour_safety_models import (
    ConstructionActivity,
    ContractorWorker,
    ContractorWorkOrder,
    SiteAssignment,
    SiteLocation,
    WorkerAllocation,
    WorkerAttendance,
    WorkerAttendanceChange,
    WorkOrderRate,
)
from app.modules.hrms.models import WorkSite
from app.modules.hrms.ops_models import HrmsShift
from app.modules.hrms.site_schemas import SiteAttendanceCreate, SiteAttendanceUpdate


class SiteService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def has_site_access(
        self,
        auth: AuthContext,
        *,
        project_id: uuid.UUID,
        work_site_id: uuid.UUID,
        on: date,
    ) -> bool:
        if auth.account is None:
            return False
        assignment_id = await self.session.scalar(
            select(SiteAssignment.id).where(
                SiteAssignment.organization_id == auth.organization.id,
                SiteAssignment.account_id == auth.account.id,
                SiteAssignment.project_id == project_id,
                or_(
                    SiteAssignment.work_site_id.is_(None),
                    SiteAssignment.work_site_id == work_site_id,
                ),
                SiteAssignment.status == "active",
                SiteAssignment.valid_from <= on,
                or_(SiteAssignment.valid_to.is_(None), SiteAssignment.valid_to >= on),
            )
        )
        return assignment_id is not None

    async def record_attendance(
        self, auth: AuthContext, data: SiteAttendanceCreate
    ) -> tuple[WorkerAttendance, bool]:
        organization_id = auth.organization.id
        if not await self.has_site_access(
            auth,
            project_id=data.project_id,
            work_site_id=data.work_site_id,
            on=data.work_date,
        ):
            raise NotFoundError("The requested site is outside your active assignment.")

        duplicate = await self.session.scalar(
            select(WorkerAttendance).where(
                WorkerAttendance.organization_id == organization_id,
                WorkerAttendance.client_ref == data.client_ref,
            )
        )
        if duplicate is not None:
            if (
                duplicate.project_id != data.project_id
                or duplicate.work_site_id != data.work_site_id
                or duplicate.location_id != data.location_id
                or duplicate.activity_id != data.activity_id
                or duplicate.contractor_id != data.contractor_id
                or duplicate.work_order_id != data.work_order_id
                or duplicate.worker_id != data.worker_id
                or duplicate.work_date != data.work_date
                or duplicate.shift_id != data.shift_id
                or duplicate.status != data.status
                or duplicate.check_in_at != data.check_in_at
                or duplicate.check_out_at != data.check_out_at
                or duplicate.break_minutes != data.break_minutes
                or duplicate.overtime_hours != data.overtime_hours
                or duplicate.remarks != data.remarks
                or duplicate.evidence_key != data.evidence_key
            ):
                raise ConflictError("This client_ref was already used for a different attendance.")
            return duplicate, False

        existing = await self.session.scalar(
            select(WorkerAttendance.id).where(
                WorkerAttendance.organization_id == organization_id,
                WorkerAttendance.worker_id == data.worker_id,
                WorkerAttendance.work_date == data.work_date,
                WorkerAttendance.shift_id == data.shift_id,
            )
        )
        if existing is not None:
            raise ConflictError("Attendance already exists for this worker, date and shift.")

        site = await self.session.scalar(
            select(WorkSite).where(
                WorkSite.id == data.work_site_id,
                WorkSite.project_id == data.project_id,
                WorkSite.organization_id == organization_id,
                WorkSite.is_active.is_(True),
            )
        )
        if site is None:
            raise NotFoundError("Active work site not found.")
        worker = await self.session.scalar(
            select(ContractorWorker).where(
                ContractorWorker.id == data.worker_id,
                ContractorWorker.organization_id == organization_id,
                ContractorWorker.contractor_id == data.contractor_id,
                ContractorWorker.status == "active",
            )
        )
        if worker is None:
            raise UnprocessableError("Worker must be active and belong to the selected contractor.")
        work_order = await self.session.scalar(
            select(ContractorWorkOrder).where(
                ContractorWorkOrder.id == data.work_order_id,
                ContractorWorkOrder.organization_id == organization_id,
                ContractorWorkOrder.project_id == data.project_id,
                ContractorWorkOrder.contractor_id == data.contractor_id,
                ContractorWorkOrder.status == "active",
                ContractorWorkOrder.start_date <= data.work_date,
                or_(
                    ContractorWorkOrder.end_date.is_(None),
                    ContractorWorkOrder.end_date >= data.work_date,
                ),
            )
        )
        if work_order is None:
            raise UnprocessableError(
                "An active work order for this contractor and date is required."
            )
        allocation = await self.session.scalar(
            select(WorkerAllocation.id).where(
                WorkerAllocation.organization_id == organization_id,
                WorkerAllocation.worker_id == worker.id,
                WorkerAllocation.project_id == data.project_id,
                WorkerAllocation.work_order_id == work_order.id,
                or_(
                    WorkerAllocation.shift_id.is_(None), WorkerAllocation.shift_id == data.shift_id
                ),
                or_(
                    WorkerAllocation.work_site_id.is_(None),
                    WorkerAllocation.work_site_id == data.work_site_id,
                ),
                WorkerAllocation.status == "active",
                WorkerAllocation.start_date <= data.work_date,
                or_(
                    WorkerAllocation.end_date.is_(None),
                    WorkerAllocation.end_date >= data.work_date,
                ),
            )
        )
        if allocation is None:
            raise UnprocessableError(
                "Worker has no active allocation for this site and work order."
            )
        shift = await self.session.scalar(
            select(HrmsShift).where(
                HrmsShift.id == data.shift_id,
                HrmsShift.organization_id == organization_id,
                HrmsShift.status == "active",
            )
        )
        if shift is None:
            raise NotFoundError("Active shift not found.")
        if data.location_id is not None:
            location = await self.session.scalar(
                select(SiteLocation.id).where(
                    SiteLocation.id == data.location_id,
                    SiteLocation.organization_id == organization_id,
                    SiteLocation.work_site_id == data.work_site_id,
                )
            )
            if location is None:
                raise NotFoundError("Location not found for this site.")
        if data.activity_id is not None:
            activity = await self.session.scalar(
                select(ConstructionActivity.id).where(
                    ConstructionActivity.id == data.activity_id,
                    ConstructionActivity.organization_id == organization_id,
                    ConstructionActivity.project_id == data.project_id,
                    ConstructionActivity.status == "active",
                )
            )
            if activity is None:
                raise NotFoundError("Activity not found for this project.")

        payable_days = {
            "present": Decimal("1.0"),
            "half_day": Decimal("0.5"),
            "absent": Decimal("0.0"),
        }[data.status]
        regular_hours = Decimal("0.00")
        daily_rate: Decimal | None = None
        overtime_rate: Decimal | None = None
        total_wage: Decimal | None = None
        overtime_status = "not_applicable"
        overtime_hours = data.overtime_hours
        if data.status != "absent":
            if data.check_in_at is None or data.check_out_at is None:
                raise UnprocessableError("Present attendance requires both punch timestamps.")
            worked_minutes = int((data.check_out_at - data.check_in_at).total_seconds() // 60)
            worked_minutes -= data.break_minutes
            if worked_minutes <= 0 or worked_minutes > 1440:
                raise UnprocessableError(
                    "Work time after break must be between 1 minute and 24 hours."
                )
            worked_hours = (Decimal(worked_minutes) / Decimal(60)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if overtime_hours > worked_hours:
                raise UnprocessableError("Overtime cannot exceed the recorded working hours.")
            regular_hours = worked_hours - overtime_hours
            rate = await self.session.scalar(
                select(WorkOrderRate).where(
                    WorkOrderRate.organization_id == organization_id,
                    WorkOrderRate.work_order_id == work_order.id,
                    WorkOrderRate.trade_id == worker.trade_id,
                    WorkOrderRate.skill_level == worker.skill_level,
                    WorkOrderRate.effective_from <= data.work_date,
                    or_(
                        WorkOrderRate.effective_to.is_(None),
                        WorkOrderRate.effective_to >= data.work_date,
                    ),
                )
            )
            if rate is None:
                raise UnprocessableError(
                    "No effective wage rate exists for this worker and work order."
                )
            daily_rate = rate.daily_rate
            overtime_rate = rate.overtime_rate
            if overtime_hours > 0:
                overtime_status = (
                    "pending_hr"
                    if (
                        overtime_hours > work_order.max_overtime_hours_per_day
                        or "hrms:overtime_approve" not in auth.permissions
                    )
                    else "approved"
                )
            total_wage = payable_days * daily_rate
            if overtime_status == "approved":
                total_wage += overtime_hours * overtime_rate

        row = WorkerAttendance(
            organization_id=organization_id,
            attendance_code=f"WA-{uuid.uuid4().hex[:12].upper()}",
            client_ref=data.client_ref,
            work_date=data.work_date,
            project_id=data.project_id,
            work_site_id=data.work_site_id,
            location_id=data.location_id,
            contractor_id=data.contractor_id,
            work_order_id=work_order.id,
            worker_id=worker.id,
            trade_id=worker.trade_id,
            activity_id=data.activity_id,
            shift_id=data.shift_id,
            status=data.status,
            check_in_at=data.check_in_at,
            check_out_at=data.check_out_at,
            break_minutes=data.break_minutes,
            regular_hours=regular_hours,
            overtime_hours=overtime_hours,
            payable_days=payable_days,
            daily_rate=daily_rate,
            overtime_rate=overtime_rate,
            total_wage=total_wage,
            overtime_status=overtime_status,
            source="manual",
            remarks=data.remarks,
            evidence_key=data.evidence_key,
            recorded_by=auth.user.id,
            state="recorded",
        )
        self.session.add(row)
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(
                "Attendance conflicts with an existing worker shift or punch."
            ) from exc
        await self.session.refresh(row)
        return row, True

    async def update_recorded_attendance(
        self,
        auth: AuthContext,
        attendance_id: uuid.UUID,
        data: SiteAttendanceUpdate,
    ) -> WorkerAttendance:
        visible = await self.visible_attendance_filter(auth)
        row = await self.session.scalar(
            select(WorkerAttendance).where(
                WorkerAttendance.id == attendance_id,
                WorkerAttendance.organization_id == auth.organization.id,
                visible,
            )
        )
        if row is None:
            raise NotFoundError("Attendance record not found.")
        if row.state != "recorded":
            raise ConflictError(
                "Submitted attendance must be changed through a correction request."
            )

        updates: dict[str, object] = {
            field: getattr(data, field) for field in data.model_fields_set if field != "reason"
        }
        status_value = updates.get("status", row.status)
        if not isinstance(status_value, str):
            raise UnprocessableError("Attendance status cannot be empty.")
        check_in = updates.get("check_in_at", row.check_in_at)
        check_out = updates.get("check_out_at", row.check_out_at)
        break_minutes = updates.get("break_minutes", row.break_minutes or 0)
        overtime_hours = updates.get("overtime_hours", row.overtime_hours)
        if not isinstance(break_minutes, int) or break_minutes < 0:
            raise UnprocessableError("Break minutes must be zero or greater.")
        if not isinstance(overtime_hours, Decimal):
            overtime_hours = Decimal("0")

        if status_value == "absent":
            if updates.get("check_in_at") is not None or updates.get("check_out_at") is not None:
                raise UnprocessableError("Absent attendance cannot include punch times.")
            requested_overtime = updates.get("overtime_hours")
            if isinstance(requested_overtime, Decimal) and requested_overtime > 0:
                raise UnprocessableError("Absent attendance cannot include overtime.")
            updates.update(
                check_in_at=None,
                check_out_at=None,
                overtime_hours=Decimal("0"),
                regular_hours=Decimal("0"),
                payable_days=Decimal("0"),
                daily_rate=None,
                overtime_rate=None,
                total_wage=None,
                overtime_status="not_applicable",
            )
        else:
            if not isinstance(check_in, datetime) or not isinstance(check_out, datetime):
                raise UnprocessableError("Present attendance requires both punch timestamps.")
            if check_out <= check_in:
                raise UnprocessableError("Check-out must be later than check-in.")
            worked_minutes = int((check_out - check_in).total_seconds() // 60) - break_minutes
            if worked_minutes <= 0 or worked_minutes > 1440:
                raise UnprocessableError(
                    "Work time after break must be between 1 minute and 24 hours."
                )
            worked_hours = (Decimal(worked_minutes) / Decimal(60)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if overtime_hours > worked_hours:
                raise UnprocessableError("Overtime cannot exceed the recorded working hours.")
            work_order = await self.session.scalar(
                select(ContractorWorkOrder).where(
                    ContractorWorkOrder.id == row.work_order_id,
                    ContractorWorkOrder.organization_id == auth.organization.id,
                    ContractorWorkOrder.project_id == row.project_id,
                )
            )
            worker = await self.session.scalar(
                select(ContractorWorker).where(
                    ContractorWorker.id == row.worker_id,
                    ContractorWorker.organization_id == auth.organization.id,
                )
            )
            if work_order is None or worker is None:
                raise UnprocessableError(
                    "The attendance work order or worker is no longer available."
                )
            daily_rate = row.daily_rate
            overtime_rate = row.overtime_rate
            if daily_rate is None or overtime_rate is None:
                rate = await self.session.scalar(
                    select(WorkOrderRate).where(
                        WorkOrderRate.organization_id == auth.organization.id,
                        WorkOrderRate.work_order_id == work_order.id,
                        WorkOrderRate.trade_id == worker.trade_id,
                        WorkOrderRate.skill_level == worker.skill_level,
                        WorkOrderRate.effective_from <= row.work_date,
                        or_(
                            WorkOrderRate.effective_to.is_(None),
                            WorkOrderRate.effective_to >= row.work_date,
                        ),
                    )
                )
                if rate is None:
                    raise UnprocessableError(
                        "No effective wage rate exists for this worker and work order."
                    )
                daily_rate = rate.daily_rate
                overtime_rate = rate.overtime_rate
            overtime_status = "not_applicable"
            if overtime_hours > 0:
                overtime_status = (
                    "approved"
                    if (
                        overtime_hours <= work_order.max_overtime_hours_per_day
                        and "hrms:overtime_approve" in auth.permissions
                    )
                    else "pending_hr"
                )
            payable_days = Decimal("0.5") if status_value == "half_day" else Decimal("1.0")
            total_wage = payable_days * daily_rate
            if overtime_status == "approved":
                total_wage += overtime_hours * overtime_rate
            updates.update(
                check_in_at=check_in,
                check_out_at=check_out,
                break_minutes=break_minutes,
                overtime_hours=overtime_hours,
                regular_hours=worked_hours - overtime_hours,
                payable_days=payable_days,
                daily_rate=daily_rate,
                overtime_rate=overtime_rate,
                total_wage=total_wage,
                overtime_status=overtime_status,
            )

        updates["status"] = status_value
        for field, new_value in updates.items():
            previous_value = getattr(row, field)
            if previous_value == new_value:
                continue
            change = WorkerAttendanceChange(
                organization_id=auth.organization.id,
                attendance_id=row.id,
                field=field,
                previous_value=self._history_value(previous_value),
                new_value=self._history_value(new_value),
                reason=data.reason,
                changed_by=auth.user.id,
            )
            self.session.add(change)
            setattr(row, field, new_value)
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(
                "Attendance change conflicts with a worker shift or punch."
            ) from exc
        await self.session.refresh(row)
        return row

    @staticmethod
    def _history_value(value: object) -> str | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.isoformat()
        return str(value)

    async def visible_attendance_filter(self, auth: AuthContext) -> ColumnElement[bool]:
        if auth.account is None:
            raise ForbiddenError("A linked account is required for site access.")
        return (
            select(SiteAssignment.id)
            .where(
                SiteAssignment.organization_id == auth.organization.id,
                SiteAssignment.account_id == auth.account.id,
                SiteAssignment.project_id == WorkerAttendance.project_id,
                or_(
                    SiteAssignment.work_site_id.is_(None),
                    SiteAssignment.work_site_id == WorkerAttendance.work_site_id,
                ),
                SiteAssignment.status == "active",
                SiteAssignment.valid_from <= WorkerAttendance.work_date,
                or_(
                    SiteAssignment.valid_to.is_(None),
                    SiteAssignment.valid_to >= WorkerAttendance.work_date,
                ),
            )
            .exists()
        )
