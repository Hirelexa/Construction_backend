"""Rules and transaction boundaries for daily worker attendance and generated muster rolls.

State flow of a muster roll: ``draft`` -> ``submitted`` -> ``hr_verified`` -> ``locked``.
HR can send a submitted roll back (``returned``), which frees its attendance for correction and
regeneration. The attendance rows of a roll move through the same states, and a locked row can no
longer change (a database trigger enforces that as well).
"""

import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.errors import (
    AppError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    UnprocessableError,
)
from app.modules.auth.auth_service import AuthContext
from app.modules.hrms.alerts import event_key, tell_hr, tell_site_managers
from app.modules.hrms.audit import Audit
from app.modules.hrms.billing_models import LabourCostEntry
from app.modules.hrms.labour_safety_models import MusterRoll
from app.modules.hrms.scope import SiteScope
from app.modules.hrms.site_models import (
    MusterRollLine,
    SiteAssignment,
    WorkerAttendance,
    WorkerAttendanceChange,
)
from app.modules.hrms.site_repository import SiteRepository
from app.modules.hrms.site_schemas import (
    AssignmentCreate,
    AssignmentOptions,
    AssignmentRead,
    AttendanceBulkItem,
    AttendanceBulkResult,
    AttendanceCreate,
    AttendanceRead,
    AttendanceUpdate,
    MusterGenerate,
)
from app.modules.hrms.workforce_models import (
    ContractorWorker,
    ContractorWorkOrder,
    Trade,
)
from app.modules.hrms.workforce_repository import WorkforceRepository

CENT = Decimal("0.01")
DEFAULT_HOURS = {"present": Decimal("8"), "half_day": Decimal("4"), "absent": Decimal("0")}
# Overtime above this many hours a day needs HR's approval; up to it, the site manager decides.
OVERTIME_HR_THRESHOLD = Decimal("2")
PAYABLE_DAYS = {"present": Decimal("1"), "half_day": Decimal("0.5"), "absent": Decimal("0")}


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


class SiteService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = SiteRepository(session)
        self.workforce = WorkforceRepository(session)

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

    # ---- attendance ----------------------------------------------------------------------------

    async def record_attendance(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        data: AttendanceCreate,
        scope: SiteScope,
        *,
        commit: bool = True,
    ) -> WorkerAttendance:
        today = datetime.now(UTC).date()
        if data.work_date > today:
            raise UnprocessableError("Attendance cannot be recorded for a future date.")
        worker = await self.workforce.get(ContractorWorker, org, data.worker_id)
        if worker is None:
            raise NotFoundError("Worker not found.")
        if worker.status != "active":
            raise UnprocessableError("Attendance can be recorded only for an active worker.")
        if worker.trade_id is None:
            raise UnprocessableError("Attendance cannot be recorded until HR assigns a trade.")
        allocation = await self.workforce.allocation_on(org, worker.id, data.work_date)
        if allocation is None:
            raise UnprocessableError("The worker is not allocated to a work order on this date.")
        work_site_id = data.work_site_id or allocation.work_site_id
        if work_site_id is None:
            raise UnprocessableError("Choose the work site: the allocation does not name one.")
        scope.require(allocation.project_id, work_site_id)
        work_order = await self.workforce.get(ContractorWorkOrder, org, allocation.work_order_id)
        if work_order is None or work_order.status != "active":
            raise UnprocessableError("The work order is not active.")
        if data.overtime_hours > work_order.max_overtime_hours_per_day:
            raise UnprocessableError(
                f"Overtime is limited to {work_order.max_overtime_hours_per_day} hours a day "
                "on this work order."
            )

        daily_rate = overtime_rate = total_wage = None
        payable = PAYABLE_DAYS[data.status]
        if data.status != "absent":
            rate = await self.workforce.rate_on(
                org, work_order.id, worker.trade_id, worker.skill_level or "", data.work_date
            )
            if rate is None:
                raise UnprocessableError(
                    "No rate is set for this worker's trade on the work order for that date."
                )
            daily_rate, overtime_rate = rate.daily_rate, rate.overtime_rate
            total_wage = money(payable * daily_rate + data.overtime_hours * overtime_rate)
        else:
            total_wage = Decimal("0.00")

        number = await self.workforce.next_number(org, "attendance")
        row = WorkerAttendance(
            organization_id=org,
            attendance_code=f"A-{number:07d}",
            work_date=data.work_date,
            project_id=allocation.project_id,
            work_site_id=work_site_id,
            location_id=data.location_id,
            contractor_id=work_order.contractor_id,
            work_order_id=work_order.id,
            worker_id=worker.id,
            trade_id=worker.trade_id,
            activity_id=data.activity_id,
            shift_id=data.shift_id,
            status=data.status,
            check_in_at=data.check_in_at,
            check_out_at=data.check_out_at,
            break_minutes=data.break_minutes,
            regular_hours=data.regular_hours
            if data.regular_hours is not None
            else DEFAULT_HOURS[data.status],
            overtime_hours=data.overtime_hours,
            overtime_state="approved" if data.overtime_hours > 0 else "none",
            payable_days=payable,
            daily_rate=daily_rate,
            overtime_rate=overtime_rate,
            total_wage=total_wage,
            remarks=data.remarks,
            recorded_by=account_id,
            client_ref=data.client_ref,
        )
        try:
            await self.workforce.add(row)
            if commit:
                await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            text = str(exc.orig)
            if "ex_worker_attendance_no_overlap" in text:
                raise ConflictError("The worker's hours overlap another record that day.") from exc
            raise ConflictError(
                "Attendance for this worker, date and shift is already recorded."
            ) from exc
        return row

    async def record_once(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        data: AttendanceCreate,
        scope: SiteScope,
    ) -> tuple[WorkerAttendance, bool]:
        """Record a day, or hand back the record a retry of the same request already made.

        A phone that lost its connection sends the same ``client_ref`` again; that is not an error.
        The same ``client_ref`` on a different record is."""
        if data.client_ref is not None:
            earlier = await self.session.scalar(
                select(WorkerAttendance).where(
                    WorkerAttendance.organization_id == org,
                    WorkerAttendance.client_ref == data.client_ref,
                )
            )
            if earlier is not None:
                if (earlier.worker_id, earlier.work_date, earlier.shift_id, earlier.status) != (
                    data.worker_id,
                    data.work_date,
                    data.shift_id,
                    data.status,
                ):
                    raise ConflictError("This request id was already used for a different record.")
                scope.require(earlier.project_id, earlier.work_site_id)
                return earlier, False
        return await self.record_attendance(org, account_id, data, scope), True

    async def record_bulk(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        items: Sequence[AttendanceCreate],
        scope: SiteScope,
        *,
        show_rates: bool,
    ) -> AttendanceBulkResult:
        results: list[AttendanceBulkItem] = []
        for index, item in enumerate(items):
            try:
                row = await self.record_attendance(org, account_id, item, scope)
            except AppError as exc:
                results.append(AttendanceBulkItem(index=index, ok=False, error=exc.message))
                continue
            read = AttendanceRead.model_validate(row)
            results.append(
                AttendanceBulkItem(
                    index=index, ok=True, attendance=mask_attendance(read, show_rates=show_rates)
                )
            )
        created = sum(1 for r in results if r.ok)
        return AttendanceBulkResult(created=created, failed=len(results) - created, items=results)

    async def get_attendance(
        self, org: uuid.UUID, attendance_id: uuid.UUID, scope: SiteScope
    ) -> WorkerAttendance:
        row = await self.workforce.get(WorkerAttendance, org, attendance_id)
        if row is None or not scope.allows(row.project_id, row.work_site_id):
            raise NotFoundError("Attendance record not found.")
        return row

    async def update_attendance(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        attendance_id: uuid.UUID,
        data: AttendanceUpdate,
        scope: SiteScope,
        audit: Audit,
    ) -> WorkerAttendance:
        row = await self.get_attendance(org, attendance_id, scope)
        if row.state != "recorded":
            raise ConflictError(
                "This day is already submitted. Raise a correction request instead."
            )
        changes = data.model_dump(exclude_unset=True, exclude={"reason"})
        status = changes.get("status", row.status)
        overtime = changes.get("overtime_hours", row.overtime_hours)
        if status == "absent" and overtime > 0:
            raise UnprocessableError("An absent worker cannot have overtime.")
        work_order = await self.workforce.get(ContractorWorkOrder, org, row.work_order_id)
        if work_order and overtime > work_order.max_overtime_hours_per_day:
            raise UnprocessableError("Overtime is above the work order's daily limit.")
        check_in = changes.get("check_in_at", row.check_in_at)
        check_out = changes.get("check_out_at", row.check_out_at)
        if check_in is not None and check_out is not None and check_out <= check_in:
            raise UnprocessableError("The check-out must be after the check-in.")
        for field, value in changes.items():
            old = getattr(row, field)
            if old == value:
                continue
            self.session.add(
                WorkerAttendanceChange(
                    organization_id=org,
                    attendance_id=row.id,
                    field=field,
                    previous_value=None if old is None else str(old),
                    new_value=None if value is None else str(value),
                    reason=data.reason,
                    changed_by=account_id,
                )
            )
            setattr(row, field, value)
        row.payable_days = PAYABLE_DAYS[row.status]
        if row.status == "absent":
            row.daily_rate = row.overtime_rate = None
            row.total_wage = Decimal("0.00")
        elif row.daily_rate is not None:
            row.total_wage = money(
                row.payable_days * row.daily_rate + row.overtime_hours * (row.overtime_rate or 0)
            )
        row.overtime_state = "approved" if row.overtime_hours > 0 else "none"
        await audit(
            "Attendance corrected", f"{row.attendance_code}: {data.reason}", row.id, "attendance"
        )
        await self.session.commit()
        return row

    async def list_attendance(
        self,
        org: uuid.UUID,
        scope: SiteScope,
        *,
        work_date: date | None,
        work_order_id: uuid.UUID | None,
        worker_id: uuid.UUID | None,
        state: str | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[WorkerAttendance], int]:
        filters = [WorkerAttendance.organization_id == org]
        if (projects := scope.project_ids()) is not None:
            filters.append(WorkerAttendance.project_id.in_(projects))
        if work_date:
            filters.append(WorkerAttendance.work_date == work_date)
        if work_order_id:
            filters.append(WorkerAttendance.work_order_id == work_order_id)
        if worker_id:
            filters.append(WorkerAttendance.worker_id == worker_id)
        if state:
            filters.append(WorkerAttendance.state == state)
        return await self.workforce.page(
            WorkerAttendance,
            filters,
            [WorkerAttendance.work_date.desc(), WorkerAttendance.attendance_code],
            limit,
            offset,
        )

    # ---- muster rolls --------------------------------------------------------------------------

    async def list_musters(
        self,
        org: uuid.UUID,
        scope: SiteScope,
        *,
        status: str | None,
        work_order_id: uuid.UUID | None,
        work_date: date | None,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[MusterRoll], int]:
        filters = [MusterRoll.organization_id == org, MusterRoll.source == "generated"]
        if (projects := scope.project_ids()) is not None:
            filters.append(MusterRoll.project_id.in_(projects))
        if status:
            filters.append(MusterRoll.status == status)
        if work_order_id:
            filters.append(MusterRoll.work_order_id == work_order_id)
        if work_date:
            filters.append(MusterRoll.work_date == work_date)
        return await self.workforce.page(
            MusterRoll,
            filters,
            [MusterRoll.work_date.desc(), MusterRoll.created_at.desc()],
            limit,
            offset,
        )

    async def get_muster(
        self, org: uuid.UUID, muster_id: uuid.UUID, scope: SiteScope
    ) -> MusterRoll:
        row = await self.repo.muster(org, muster_id)
        if row is None or not scope.allows(row.project_id):
            raise NotFoundError("Muster roll not found.")
        return row

    async def muster_lines(self, org: uuid.UUID, muster_id: uuid.UUID) -> Sequence[MusterRollLine]:
        return await self.repo.lines(org, muster_id)

    async def generate_muster(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        data: MusterGenerate,
        scope: SiteScope,
        audit: Audit,
    ) -> MusterRoll:
        work_order = await self.workforce.get(ContractorWorkOrder, org, data.work_order_id)
        if work_order is None:
            raise NotFoundError("Work order not found.")
        scope.require(work_order.project_id)
        roll = await self.repo.existing_muster(org, work_order.id, data.work_date, data.shift_id)
        if roll is not None and roll.status != "returned":
            raise ConflictError("A muster roll already exists for this work order, date and shift.")
        records = await self.repo.attendance_for_roll(
            org, work_order.id, data.work_date, data.shift_id
        )
        if not records:
            raise UnprocessableError(
                "No attendance is recorded for this work order, date and shift."
            )

        now = datetime.now(UTC)
        if roll is None:
            roll = MusterRoll(
                organization_id=org,
                project_id=work_order.project_id,
                work_date=data.work_date,
                contractor_id=work_order.contractor_id,
                work_order_id=work_order.id,
                shift_id=data.shift_id,
                source="generated",
                status="draft",
                total_wage=Decimal("0"),
            )
            self.session.add(roll)
            await self.session.flush()
        else:
            roll.version += 1
            await self.repo.drop_lines_and_unlink(org, roll.id)
            roll.status = "draft"
            roll.return_reason = None

        trades: dict[uuid.UUID, str] = {}
        workers: dict[uuid.UUID, ContractorWorker] = {}
        regular_wages = overtime_wages = Decimal("0")
        regular_hours = overtime_hours = Decimal("0")
        present = absent = half = 0
        for record in records:
            if record.trade_id not in trades:
                trade = await self.workforce.get(Trade, org, record.trade_id)
                trades[record.trade_id] = trade.name if trade else ""
            worker = workers.get(record.worker_id) or await self.workforce.get(
                ContractorWorker, org, record.worker_id
            )
            assert worker is not None  # noqa: S101 - the composite foreign key guarantees it
            workers[record.worker_id] = worker
            regular_amount = (
                money(record.payable_days * record.daily_rate)
                if record.daily_rate is not None
                else None
            )
            overtime_amount = (
                money(record.overtime_hours * (record.overtime_rate or Decimal("0")))
                if record.daily_rate is not None
                else None
            )
            total_amount = (
                regular_amount + overtime_amount
                if regular_amount is not None and overtime_amount is not None
                else None
            )
            regular_wages += regular_amount or Decimal("0")
            overtime_wages += overtime_amount or Decimal("0")
            regular_hours += record.regular_hours
            overtime_hours += record.overtime_hours
            present += record.status == "present"
            absent += record.status == "absent"
            half += record.status == "half_day"
            self.session.add(
                MusterRollLine(
                    organization_id=org,
                    muster_roll_id=roll.id,
                    attendance_id=record.id,
                    worker_id=record.worker_id,
                    worker_code=worker.worker_code,
                    worker_name=worker.full_name,
                    trade_name=trades[record.trade_id],
                    status=record.status,
                    payable_days=record.payable_days,
                    check_in_at=record.check_in_at,
                    check_out_at=record.check_out_at,
                    regular_hours=record.regular_hours,
                    overtime_hours=record.overtime_hours,
                    daily_rate=record.daily_rate,
                    overtime_rate=record.overtime_rate,
                    regular_amount=regular_amount,
                    overtime_amount=overtime_amount,
                    total_amount=total_amount,
                )
            )
            record.muster_roll_id = roll.id

        roll.generated_at = now
        roll.worker_count = len(records)
        roll.present_count, roll.absent_count, roll.half_day_count = present, absent, half
        roll.regular_hours, roll.total_overtime_hours = regular_hours, overtime_hours
        roll.overtime_hours = overtime_hours
        roll.regular_wages, roll.overtime_wages = money(regular_wages), money(overtime_wages)
        roll.total_wage = money(regular_wages + overtime_wages)
        try:
            await audit(
                "Muster roll generated", f"{data.work_date} v{roll.version}", roll.id, "muster_roll"
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("A muster roll already exists for this scope.") from exc
        return roll

    async def _move(
        self,
        org: uuid.UUID,
        muster_id: uuid.UUID,
        scope: SiteScope,
        *,
        allowed_from: tuple[str, ...],
        to_status: str,
        message: str,
    ) -> MusterRoll:
        roll = await self.get_muster(org, muster_id, scope)
        if roll.status not in allowed_from:
            raise ConflictError(message)
        roll.status = to_status
        return roll

    async def submit_muster(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        muster_id: uuid.UUID,
        scope: SiteScope,
        audit: Audit,
    ) -> MusterRoll:
        roll = await self._move(
            org,
            muster_id,
            scope,
            allowed_from=("draft",),
            to_status="submitted",
            message="Only a draft muster roll can be submitted.",
        )
        roll.submitted_by, roll.submitted_at = account_id, datetime.now(UTC)
        for record in await self.repo.attendance_of_roll(org, roll.id):
            record.state = "submitted"
        await audit("Muster roll submitted", str(roll.work_date), roll.id, "muster_roll")
        await tell_hr(
            self.session,
            org,
            "hrms:muster_verify",
            kind="muster_submitted",
            title="Muster roll waiting for verification",
            body=f"Muster roll for {roll.work_date:%d %b %Y} was submitted.",
            link="/hrms/site-attendance",
            key=event_key("muster-submitted", roll.id),
            project_id=roll.project_id,
            actor=account_id,
        )
        await self.session.commit()
        return roll

    async def verify_muster(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        muster_id: uuid.UUID,
        scope: SiteScope,
        audit: Audit,
    ) -> MusterRoll:
        roll = await self._move(
            org,
            muster_id,
            scope,
            allowed_from=("submitted",),
            to_status="hr_verified",
            message="Only a submitted muster roll can be verified.",
        )
        now = datetime.now(UTC)
        roll.verified_by, roll.verified_at = account_id, now
        lines = await self.repo.attendance_of_roll(org, roll.id)
        if any(line.overtime_state == "pending_hr" for line in lines):
            raise ConflictError("Some overtime is still waiting for HR approval. Decide it first.")
        for record in lines:
            record.state = "hr_verified"
            record.verified_by, record.verified_at = account_id, now
            if record.overtime_hours > 0:
                record.overtime_state = "verified"
        await audit("Muster roll verified", str(roll.work_date), roll.id, "muster_roll")
        await tell_site_managers(
            self.session,
            org,
            roll.project_id,
            kind="muster_verified",
            title="Muster roll verified by HR",
            body=f"Muster roll for {roll.work_date:%d %b %Y} was verified.",
            link="/hrms/site/muster",
            key=event_key("muster-verified", roll.id),
        )
        await self.session.commit()
        return roll

    async def return_muster(
        self,
        org: uuid.UUID,
        muster_id: uuid.UUID,
        reason: str,
        scope: SiteScope,
        audit: Audit,
    ) -> MusterRoll:
        roll = await self._move(
            org,
            muster_id,
            scope,
            allowed_from=("submitted", "hr_verified"),
            to_status="returned",
            message="Only a submitted or verified muster roll can be returned.",
        )
        roll.return_reason = reason
        roll.verified_by = roll.verified_at = roll.submitted_by = roll.submitted_at = None
        await self.repo.drop_lines_and_unlink(org, roll.id)
        await audit("Muster roll returned", reason, roll.id, "muster_roll")
        await tell_site_managers(
            self.session,
            org,
            roll.project_id,
            kind="muster_returned",
            title="Muster roll returned by HR",
            body=f"{roll.work_date:%d %b %Y}: {reason}",
            link="/hrms/site/muster",
            key=event_key("muster-returned", roll.id),
        )
        await self.session.commit()
        return roll

    async def lock_muster(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        muster_id: uuid.UUID,
        scope: SiteScope,
        audit: Audit,
    ) -> MusterRoll:
        roll = await self._move(
            org,
            muster_id,
            scope,
            allowed_from=("hr_verified",),
            to_status="locked",
            message="Only a verified muster roll can be locked.",
        )
        now = datetime.now(UTC)
        roll.locked_by, roll.locked_at = account_id, now
        for record in await self.repo.attendance_of_roll(org, roll.id):
            record.state = "locked"
            record.locked_at = now
        if roll.work_order_id is not None:
            self.session.add(
                LabourCostEntry(
                    organization_id=org,
                    project_id=roll.project_id,
                    work_order_id=roll.work_order_id,
                    muster_roll_id=roll.id,
                    period=roll.work_date,
                    regular_wages=roll.regular_wages or Decimal("0"),
                    overtime_wages=roll.overtime_wages or Decimal("0"),
                    total=roll.total_wage,
                )
            )
        await audit("Muster roll locked", str(roll.work_date), roll.id, "muster_roll")
        await tell_site_managers(
            self.session,
            org,
            roll.project_id,
            kind="muster_locked",
            title="Muster roll locked",
            body=f"Muster roll for {roll.work_date:%d %b %Y} is locked and ready to invoice.",
            link="/hrms/site/muster",
            key=event_key("muster-locked", roll.id),
        )
        await self.session.commit()
        return roll

    # ---- overtime ---------------------------------------------------------------------------

    async def set_overtime(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        attendance_id: uuid.UUID,
        hours: Decimal,
        reason: str,
        scope: SiteScope,
        audit: Audit,
    ) -> WorkerAttendance:
        """Record a worker's overtime for the day. Within the work order's daily limit it counts
        at once; above ``OVERTIME_HR_THRESHOLD`` the extra hours wait for HR."""
        row = await self.get_attendance(org, attendance_id, scope)
        if row.state != "recorded":
            raise ConflictError(
                "This day is already submitted. Raise a correction request instead."
            )
        if row.status == "absent" and hours > 0:
            raise UnprocessableError("An absent worker cannot have overtime.")
        work_order = await self.workforce.get(ContractorWorkOrder, org, row.work_order_id)
        if work_order and hours > work_order.max_overtime_hours_per_day:
            raise UnprocessableError(
                f"Overtime is above the work order's daily limit of "
                f"{work_order.max_overtime_hours_per_day} hours."
            )
        if hours == row.overtime_hours:
            return row
        self.session.add(
            WorkerAttendanceChange(
                organization_id=org,
                attendance_id=row.id,
                field="overtime_hours",
                previous_value=str(row.overtime_hours),
                new_value=str(hours),
                reason=reason,
                changed_by=account_id,
            )
        )
        row.overtime_hours = hours
        self._reprice(row)
        if hours == 0:
            row.overtime_state = "none"
        elif hours > OVERTIME_HR_THRESHOLD:
            row.overtime_state = "pending_hr"
        else:
            row.overtime_state = "approved"
        await audit(
            "Overtime recorded", f"{row.attendance_code}: {hours} h, {reason}", row.id, "attendance"
        )
        if row.overtime_state == "pending_hr":
            await tell_hr(
                self.session,
                org,
                "hrms:muster_verify",
                kind="overtime_pending",
                title="Overtime waiting for HR approval",
                body=f"{row.attendance_code}: {hours} hours. {reason}",
                link="/hrms/site-attendance",
                key=event_key("overtime", row.id),
                project_id=row.project_id,
                actor=account_id,
            )
        await self.session.commit()
        return row

    async def decide_overtime(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        attendance_id: uuid.UUID,
        approve: bool,
        note: str | None,
        audit: Audit,
    ) -> WorkerAttendance:
        """HR approves or rejects overtime above the threshold. A rejection removes the hours."""
        row = await self.get_attendance(org, attendance_id, SiteScope(None))
        if row.overtime_state != "pending_hr" or row.state != "recorded":
            raise ConflictError("This overtime is not waiting for approval.")
        if approve:
            row.overtime_state = "approved"
        else:
            if not note:
                raise UnprocessableError("Say why the overtime is being rejected.")
            self.session.add(
                WorkerAttendanceChange(
                    organization_id=org,
                    attendance_id=row.id,
                    field="overtime_hours",
                    previous_value=str(row.overtime_hours),
                    new_value="0",
                    reason=f"HR rejected overtime: {note}",
                    changed_by=account_id,
                )
            )
            row.overtime_hours = Decimal("0")
            row.overtime_state = "none"
            self._reprice(row)
        outcome = "approved" if approve else "rejected"
        await audit(
            f"Overtime {outcome}", f"{row.attendance_code}: {note or ''}", row.id, "attendance"
        )
        await tell_site_managers(
            self.session,
            org,
            row.project_id,
            kind=f"overtime_{outcome}",
            title=f"Overtime {outcome} by HR",
            body=f"{row.attendance_code}: {note or 'Approved'}",
            link="/hrms/site/overtime",
            key=event_key(f"overtime-{outcome}", row.id),
        )
        await self.session.commit()
        return row

    @staticmethod
    def _reprice(row: WorkerAttendance) -> None:
        if row.status == "absent":
            row.total_wage = Decimal("0.00")
        elif row.daily_rate is not None:
            row.total_wage = money(
                row.payable_days * row.daily_rate + row.overtime_hours * (row.overtime_rate or 0)
            )

    # ---- who works where --------------------------------------------------------------------

    async def assignments(self, org: uuid.UUID) -> list[AssignmentRead]:
        return [AssignmentRead.model_validate(dict(r)) for r in await self.repo.assignments(org)]

    async def assignment_options(self, org: uuid.UUID) -> AssignmentOptions:
        return AssignmentOptions.model_validate(
            {
                "people": [dict(r) for r in await self.repo.assignment_people(org)],
                "projects": [dict(r) for r in await self.repo.assignment_projects(org)],
                "sites": [dict(r) for r in await self.repo.assignment_sites(org)],
            }
        )

    async def create_assignment(
        self, org: uuid.UUID, data: AssignmentCreate, audit: Audit
    ) -> AssignmentRead:
        people = {p["account_id"] for p in await self.repo.assignment_people(org)}
        if data.account_id not in people:
            raise UnprocessableError(
                "That person's HRMS role does not record attendance, so there is nothing to assign."
            )
        projects = {p["id"] for p in await self.repo.assignment_projects(org)}
        if data.project_id not in projects:
            raise NotFoundError("Project not found.")
        if data.work_site_id is not None:
            sites = {s["id"]: s["project_id"] for s in await self.repo.assignment_sites(org)}
            if sites.get(data.work_site_id) != data.project_id:
                raise UnprocessableError("That site is not part of the project.")
        if await self.repo.active_assignment_exists(
            org, data.account_id, data.project_id, data.work_site_id, data.role
        ):
            raise ConflictError("This person already works there.")
        row = SiteAssignment(
            organization_id=org,
            account_id=data.account_id,
            project_id=data.project_id,
            work_site_id=data.work_site_id,
            role=data.role,
            valid_from=data.valid_from or datetime.now(UTC).date(),
            valid_to=data.valid_to,
        )
        self.session.add(row)
        await self.session.flush()
        await audit("Site assignment added", f"{data.role} on a project", row.id, "site_assignment")
        await self.session.commit()
        return next(a for a in await self.assignments(org) if a.id == row.id)

    async def revoke_assignment(
        self, org: uuid.UUID, assignment_id: uuid.UUID, audit: Audit
    ) -> None:
        row = await self.repo.get_assignment(org, assignment_id)
        if row is None or row.status != "active":
            raise NotFoundError("Assignment not found.")
        row.status = "revoked"
        await audit("Site assignment ended", row.role, row.id, "site_assignment")
        await self.session.commit()


def mask_attendance(read: AttendanceRead, *, show_rates: bool) -> AttendanceRead:
    if show_rates:
        return read
    return read.model_copy(update={"daily_rate": None, "overtime_rate": None, "total_wage": None})
