"""Site muster generation, submission, and HR review transitions."""

import uuid
from collections import defaultdict
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    UnprocessableError,
)
from app.modules.auth.auth_service import AuthContext
from app.modules.hrms.labour_safety_models import (
    LabourContractor,
    SiteMusterRoll,
    SiteMusterRollLine,
)
from app.modules.hrms.ops_models import HrmsShift
from app.modules.hrms.site_models import (
    SiteAssignment,
    WorkerAttendance,
)
from app.modules.hrms.site_schemas import (
    SiteMusterGenerate,
    SiteMusterRollLineRead,
    SiteMusterRollRead,
)
from app.modules.hrms.site_service import SiteService
from app.modules.hrms.workforce_models import (
    ContractorWorker,
    ContractorWorkOrder,
    Trade,
)

type MusterRecord = tuple[WorkerAttendance, str, str, str, str, str, str]


class SiteMusterService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def generate(
        self, auth: AuthContext, data: SiteMusterGenerate
    ) -> list[SiteMusterRollRead]:
        site_service = SiteService(self.session)
        if not await site_service.has_site_access(
            auth,
            project_id=data.project_id,
            work_site_id=data.work_site_id,
            on=data.work_date,
        ):
            raise NotFoundError("The requested site is outside your active assignment.")
        visible = await site_service.visible_attendance_filter(auth)
        rows = await self.session.execute(
            select(
                WorkerAttendance,
                ContractorWorker.worker_code,
                ContractorWorker.full_name,
                Trade.name,
                LabourContractor.name,
                ContractorWorkOrder.work_order_no,
                HrmsShift.name,
            )
            .join(
                ContractorWorker,
                (ContractorWorker.id == WorkerAttendance.worker_id)
                & (ContractorWorker.organization_id == WorkerAttendance.organization_id),
            )
            .join(
                Trade,
                (Trade.id == WorkerAttendance.trade_id)
                & (Trade.organization_id == WorkerAttendance.organization_id),
            )
            .join(
                LabourContractor,
                (LabourContractor.id == WorkerAttendance.contractor_id)
                & (LabourContractor.organization_id == WorkerAttendance.organization_id),
            )
            .join(
                ContractorWorkOrder,
                (ContractorWorkOrder.id == WorkerAttendance.work_order_id)
                & (ContractorWorkOrder.organization_id == WorkerAttendance.organization_id),
            )
            .join(
                HrmsShift,
                (HrmsShift.id == WorkerAttendance.shift_id)
                & (HrmsShift.organization_id == WorkerAttendance.organization_id),
            )
            .where(
                WorkerAttendance.organization_id == auth.organization.id,
                WorkerAttendance.project_id == data.project_id,
                WorkerAttendance.work_site_id == data.work_site_id,
                WorkerAttendance.work_date == data.work_date,
                WorkerAttendance.state == "recorded",
                visible,
            )
            .order_by(
                LabourContractor.name,
                ContractorWorkOrder.work_order_no,
                HrmsShift.name,
                ContractorWorker.full_name,
            )
            .with_for_update(of=WorkerAttendance)
        )
        records: list[MusterRecord] = [
            (
                attendance,
                worker_code,
                worker_name,
                trade_name,
                contractor_name,
                work_order_no,
                shift_name,
            )
            for (
                attendance,
                worker_code,
                worker_name,
                trade_name,
                contractor_name,
                work_order_no,
                shift_name,
            ) in rows.tuples()
        ]
        if not records:
            raise UnprocessableError("No recorded attendance is available for this site and date.")
        if any(
            (
                row.status in ("present", "half_day")
                and (row.check_in_at is None or row.check_out_at is None)
            )
            or row.overtime_state == "pending_hr"
            for row, *_ in records
        ):
            raise UnprocessableError(
                "Resolve missing-punch and pending-overtime exceptions before generating a muster."
            )

        grouped: dict[tuple[uuid.UUID, uuid.UUID, uuid.UUID], list[MusterRecord]] = defaultdict(
            list
        )
        for record in records:
            attendance = record[0]
            if attendance.work_order_id is None:
                raise UnprocessableError("Recorded attendance must have a work order.")
            grouped[
                (attendance.contractor_id, attendance.work_order_id, attendance.shift_id)
            ].append(record)

        generated: list[SiteMusterRoll] = []
        try:
            for (contractor_id, work_order_id, shift_id), items in grouped.items():
                roll = await self.session.scalar(
                    select(SiteMusterRoll).where(
                        SiteMusterRoll.organization_id == auth.organization.id,
                        SiteMusterRoll.project_id == data.project_id,
                        SiteMusterRoll.work_site_id == data.work_site_id,
                        SiteMusterRoll.contractor_id == contractor_id,
                        SiteMusterRoll.work_order_id == work_order_id,
                        SiteMusterRoll.shift_id == shift_id,
                        SiteMusterRoll.work_date == data.work_date,
                    )
                )
                if roll is not None and roll.status != "returned":
                    raise ConflictError(
                        "A muster already exists for this contractor, shift, and date."
                    )
                if roll is None:
                    roll = SiteMusterRoll(
                        organization_id=auth.organization.id,
                        project_id=data.project_id,
                        work_site_id=data.work_site_id,
                        contractor_id=contractor_id,
                        work_order_id=work_order_id,
                        shift_id=shift_id,
                        work_date=data.work_date,
                        attendance_count=0,
                        present_count=0,
                        absent_count=0,
                        half_day_count=0,
                        total_payable_days=Decimal("0"),
                        total_regular_hours=Decimal("0"),
                        total_overtime_hours=Decimal("0"),
                        total_wage=Decimal("0"),
                        created_by=auth.user.id,
                    )
                    self.session.add(roll)
                    await self.session.flush()
                else:
                    await self.session.execute(
                        delete(SiteMusterRollLine).where(
                            SiteMusterRollLine.organization_id == auth.organization.id,
                            SiteMusterRollLine.muster_roll_id == roll.id,
                        )
                    )
                    roll.status = "draft"
                    roll.return_reason = None
                    roll.returned_by = None
                    roll.returned_at = None

                attendances = [item[0] for item in items]
                roll.attendance_count = len(attendances)
                roll.present_count = sum(row.status == "present" for row in attendances)
                roll.absent_count = sum(row.status == "absent" for row in attendances)
                roll.half_day_count = sum(row.status == "half_day" for row in attendances)
                roll.total_payable_days = sum(
                    (row.payable_days for row in attendances), start=Decimal("0")
                )
                roll.total_regular_hours = sum(
                    (row.regular_hours for row in attendances), start=Decimal("0")
                )
                roll.total_overtime_hours = sum(
                    (row.overtime_hours for row in attendances), start=Decimal("0")
                )
                roll.total_wage = sum(
                    (row.total_wage or Decimal("0") for row in attendances),
                    start=Decimal("0"),
                )

                for (
                    attendance,
                    worker_code,
                    worker_name,
                    trade_name,
                    contractor_name,
                    work_order_no,
                    shift_name,
                ) in items:
                    line = SiteMusterRollLine(
                        organization_id=auth.organization.id,
                        muster_roll_id=roll.id,
                        attendance_id=attendance.id,
                        attendance_code=attendance.attendance_code,
                        worker_id=attendance.worker_id,
                        worker_code=worker_code,
                        worker_name=worker_name,
                        trade_id=attendance.trade_id,
                        trade_name=trade_name,
                        contractor_name=contractor_name,
                        work_order_no=work_order_no,
                        shift_name=shift_name,
                        status=attendance.status,
                        check_in_at=attendance.check_in_at,
                        check_out_at=attendance.check_out_at,
                        break_minutes=attendance.break_minutes,
                        payable_days=attendance.payable_days,
                        regular_hours=attendance.regular_hours,
                        overtime_hours=attendance.overtime_hours,
                        overtime_status=attendance.overtime_state,
                        daily_rate=attendance.daily_rate,
                        overtime_rate=attendance.overtime_rate,
                        total_wage=attendance.total_wage or Decimal("0"),
                    )
                    self.session.add(line)
                    attendance.muster_roll_id = roll.id
                generated.append(roll)
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("Attendance has already been included in another muster.") from exc

        return [await self._read(auth, row) for row in generated]

    async def list(
        self,
        auth: AuthContext,
        *,
        work_date: date | None = None,
    ) -> list[SiteMusterRollRead]:
        is_hr_reviewer = bool(
            auth.permissions & {"hrms:muster_verify", "hrms:muster_lock", "hrms:manage"}
        )
        filters = [SiteMusterRoll.organization_id == auth.organization.id]
        if not is_hr_reviewer:
            if auth.account is None:
                raise ForbiddenError("A linked account is required for site access.")
            filters.append(
                select(SiteAssignment.id)
                .where(
                    SiteAssignment.organization_id == auth.organization.id,
                    SiteAssignment.account_id == auth.account.id,
                    SiteAssignment.project_id == SiteMusterRoll.project_id,
                    (
                        SiteAssignment.work_site_id.is_(None)
                        | (SiteAssignment.work_site_id == SiteMusterRoll.work_site_id)
                    ),
                    SiteAssignment.status == "active",
                    SiteAssignment.valid_from <= SiteMusterRoll.work_date,
                    (
                        SiteAssignment.valid_to.is_(None)
                        | (SiteAssignment.valid_to >= SiteMusterRoll.work_date)
                    ),
                )
                .exists()
            )
        if work_date is not None:
            filters.append(SiteMusterRoll.work_date == work_date)
        rolls = await self.session.scalars(
            select(SiteMusterRoll)
            .where(*filters)
            .order_by(SiteMusterRoll.work_date.desc(), SiteMusterRoll.created_at.desc())
        )
        return [await self._read(auth, row) for row in rolls]

    async def submit(self, auth: AuthContext, roll_id: uuid.UUID) -> SiteMusterRollRead:
        roll = await self._get_scoped(auth, roll_id, lock=True)
        if roll.status != "draft":
            raise ConflictError("Only a draft muster can be submitted.")
        lines = await self.session.scalars(
            select(SiteMusterRollLine).where(
                SiteMusterRollLine.organization_id == auth.organization.id,
                SiteMusterRollLine.muster_roll_id == roll.id,
            )
        )
        if not list(lines):
            raise UnprocessableError("A muster must contain attendance lines before submission.")
        now = datetime.now(UTC)
        roll.status = "submitted"
        roll.submitted_by = auth.user.id
        roll.submitted_at = now
        await self.session.execute(
            update(WorkerAttendance)
            .where(
                WorkerAttendance.organization_id == auth.organization.id,
                WorkerAttendance.muster_roll_id == roll.id,
                WorkerAttendance.state == "recorded",
            )
            .values(state="submitted")
        )
        await self.session.commit()
        await self.session.refresh(roll)
        return await self._read(auth, roll)

    async def verify(self, auth: AuthContext, roll_id: uuid.UUID) -> SiteMusterRollRead:
        roll = await self._get_scoped(auth, roll_id, lock=True)
        if roll.status != "submitted":
            raise ConflictError("Only a submitted muster can be verified.")
        now = datetime.now(UTC)
        roll.status = "hr_verified"
        roll.verified_by = auth.user.id
        roll.verified_at = now
        await self.session.execute(
            update(WorkerAttendance)
            .where(
                WorkerAttendance.organization_id == auth.organization.id,
                WorkerAttendance.muster_roll_id == roll.id,
                WorkerAttendance.state == "submitted",
            )
            .values(state="hr_verified", verified_by=auth.user.id, verified_at=now)
        )
        await self.session.commit()
        await self.session.refresh(roll)
        return await self._read(auth, roll)

    async def lock(self, auth: AuthContext, roll_id: uuid.UUID) -> SiteMusterRollRead:
        roll = await self._get_scoped(auth, roll_id, lock=True)
        if roll.status != "hr_verified":
            raise ConflictError("Only an HR-verified muster can be locked.")
        now = datetime.now(UTC)
        roll.status = "locked"
        roll.locked_by = auth.user.id
        roll.locked_at = now
        await self.session.execute(
            update(WorkerAttendance)
            .where(
                WorkerAttendance.organization_id == auth.organization.id,
                WorkerAttendance.muster_roll_id == roll.id,
                WorkerAttendance.state == "hr_verified",
            )
            .values(state="locked", locked_by=auth.user.id, locked_at=now)
        )
        await self.session.commit()
        await self.session.refresh(roll)
        return await self._read(auth, roll)

    async def return_to_site(
        self, auth: AuthContext, roll_id: uuid.UUID, reason: str
    ) -> SiteMusterRollRead:
        roll = await self._get_scoped(auth, roll_id, lock=True)
        if roll.status not in ("submitted", "hr_verified"):
            raise ConflictError("Only a submitted or verified muster can be returned.")
        now = datetime.now(UTC)
        roll.status = "returned"
        roll.return_reason = reason
        roll.returned_by = auth.user.id
        roll.returned_at = now
        await self.session.execute(
            update(WorkerAttendance)
            .where(
                WorkerAttendance.organization_id == auth.organization.id,
                WorkerAttendance.muster_roll_id == roll.id,
                WorkerAttendance.state.in_(("submitted", "hr_verified")),
            )
            .values(
                state="recorded",
                verified_by=None,
                verified_at=None,
                locked_by=None,
                locked_at=None,
            )
        )
        await self.session.commit()
        await self.session.refresh(roll)
        return await self._read(auth, roll)

    async def _get_scoped(
        self, auth: AuthContext, roll_id: uuid.UUID, *, lock: bool = False
    ) -> SiteMusterRoll:
        query = select(SiteMusterRoll).where(
            SiteMusterRoll.id == roll_id,
            SiteMusterRoll.organization_id == auth.organization.id,
        )
        if lock:
            query = query.with_for_update()
        roll = await self.session.scalar(query)
        if roll is None:
            raise NotFoundError("Muster roll not found.")
        is_hr_reviewer = bool(
            auth.permissions & {"hrms:muster_verify", "hrms:muster_lock", "hrms:manage"}
        )
        if not is_hr_reviewer and not await SiteService(self.session).has_site_access(
            auth,
            project_id=roll.project_id,
            work_site_id=roll.work_site_id,
            on=roll.work_date,
        ):
            raise NotFoundError("Muster roll not found.")
        return roll

    async def _read(self, auth: AuthContext, roll: SiteMusterRoll) -> SiteMusterRollRead:
        contractor = await self.session.scalar(
            select(LabourContractor).where(
                LabourContractor.id == roll.contractor_id,
                LabourContractor.organization_id == roll.organization_id,
            )
        )
        work_order = await self.session.scalar(
            select(ContractorWorkOrder).where(
                ContractorWorkOrder.id == roll.work_order_id,
                ContractorWorkOrder.organization_id == roll.organization_id,
            )
        )
        shift = await self.session.scalar(
            select(HrmsShift).where(
                HrmsShift.id == roll.shift_id,
                HrmsShift.organization_id == roll.organization_id,
            )
        )
        if contractor is None or work_order is None or shift is None:
            raise NotFoundError("Muster roll reference data is no longer available.")
        lines = await self.session.scalars(
            select(SiteMusterRollLine)
            .where(
                SiteMusterRollLine.organization_id == auth.organization.id,
                SiteMusterRollLine.muster_roll_id == roll.id,
            )
            .order_by(SiteMusterRollLine.attendance_code)
        )
        can_view_wages = "hrms:wage_view" in auth.permissions
        return SiteMusterRollRead(
            id=roll.id,
            project_id=roll.project_id,
            work_site_id=roll.work_site_id,
            contractor_id=roll.contractor_id,
            contractor_name=contractor.name,
            work_order_id=roll.work_order_id,
            work_order_no=work_order.work_order_no,
            shift_id=roll.shift_id,
            shift_name=shift.name,
            work_date=roll.work_date,
            attendance_count=roll.attendance_count,
            present_count=roll.present_count,
            absent_count=roll.absent_count,
            half_day_count=roll.half_day_count,
            total_payable_days=roll.total_payable_days,
            total_regular_hours=roll.total_regular_hours,
            total_overtime_hours=roll.total_overtime_hours,
            total_wage=roll.total_wage if can_view_wages else None,
            status=roll.status,
            return_reason=roll.return_reason,
            created_at=roll.created_at,
            lines=[
                SiteMusterRollLineRead(
                    id=line.id,
                    attendance_id=line.attendance_id,
                    attendance_code=line.attendance_code,
                    worker_id=line.worker_id,
                    worker_code=line.worker_code,
                    worker_name=line.worker_name,
                    trade_name=line.trade_name,
                    status=line.status,
                    payable_days=line.payable_days,
                    regular_hours=line.regular_hours,
                    overtime_hours=line.overtime_hours,
                    overtime_status=line.overtime_status,
                    daily_rate=line.daily_rate if can_view_wages else None,
                    total_wage=line.total_wage if can_view_wages else None,
                )
                for line in lines
            ],
        )
