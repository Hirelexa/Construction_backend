"""HR decides attendance corrections: an employee's regularisation or a contractor's dispute.

Approving applies the proposed check-in / check-out to the attendance it points at and keeps the
history: contract workers through ``worker_attendance_changes`` (append-only), employees through the
``corrected_*`` columns HR's own corrections already use. A locked day is never reopened.
"""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.hrms.alerts import event_key, tell_site_managers, tell_user
from app.modules.hrms.audit import Audit
from app.modules.hrms.corrections_schemas import CorrectionDecision, CorrectionRead
from app.modules.hrms.models import AttendanceRecord, Employee
from app.modules.hrms.site_models import (
    AttendanceCorrectionRequest,
    WorkerAttendance,
    WorkerAttendanceChange,
)
from app.modules.hrms.workforce_models import ContractorWorker

TIME_FIELDS = ("check_in_at", "check_out_at")


def _times(changes: dict[str, Any]) -> dict[str, datetime]:
    return {
        key: datetime.fromisoformat(str(value))
        for key, value in changes.items()
        if key in TIME_FIELDS and value is not None
    }


class CorrectionService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list(
        self, org: uuid.UUID, status: str | None, limit: int, offset: int
    ) -> tuple[list[CorrectionRead], int]:
        filters = [AttendanceCorrectionRequest.organization_id == org]
        if status:
            filters.append(AttendanceCorrectionRequest.status == status)
        total = await self.session.scalar(
            select(func.count()).select_from(AttendanceCorrectionRequest).where(*filters)
        )
        rows: Sequence[AttendanceCorrectionRequest] = (
            await self.session.scalars(
                select(AttendanceCorrectionRequest)
                .where(*filters)
                .order_by(
                    (AttendanceCorrectionRequest.status == "pending").desc(),
                    AttendanceCorrectionRequest.created_at.desc(),
                )
                .limit(limit)
                .offset(offset)
            )
        ).all()
        return [await self._read(org, row) for row in rows], total or 0

    async def decide(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        user_id: uuid.UUID,
        request_id: uuid.UUID,
        data: CorrectionDecision,
        audit: Audit,
    ) -> CorrectionRead:
        request = await self.session.scalar(
            select(AttendanceCorrectionRequest)
            .where(
                AttendanceCorrectionRequest.organization_id == org,
                AttendanceCorrectionRequest.id == request_id,
            )
            .with_for_update()
        )
        if request is None:
            raise NotFoundError("Correction request not found.")
        if request.status != "pending":
            raise ConflictError("This request has already been decided.")
        if data.approve:
            await self._apply(org, account_id, user_id, request)
        request.status = "approved" if data.approve else "rejected"
        request.decided_by = account_id
        request.decided_at = datetime.now(UTC)
        request.decision_note = data.note
        read = await self._read(org, request)
        await audit(
            "Correction approved" if data.approve else "Correction rejected",
            f"{read.subject_code}: {request.reason}",
            request.id,
            "attendance_correction",
        )
        outcome = "approved" if data.approve else "rejected"
        await tell_user(
            self.session,
            org,
            request.raised_by,
            kind=f"correction_{outcome}",
            title=f"Your attendance correction was {outcome}",
            body=data.note or request.reason,
            link="/hrms/me/regularisation"
            if request.raised_as == "employee"
            else "/hrms/contractor/disputes",
            key=event_key(f"correction-{outcome}", request.id),
            actor=user_id,
        )
        if request.target_attendance_id is not None:
            project_id = await self.session.scalar(
                select(WorkerAttendance.project_id).where(
                    WorkerAttendance.organization_id == org,
                    WorkerAttendance.id == request.target_attendance_id,
                )
            )
            if project_id is not None:
                await tell_site_managers(
                    self.session,
                    org,
                    project_id,
                    kind=f"correction_{outcome}",
                    title=f"Attendance dispute {outcome}",
                    body=f"{read.subject_name}: {data.note or request.reason}",
                    link="/hrms/site/corrections",
                    key=event_key(f"dispute-{outcome}", request.id),
                )
        await self.session.commit()
        return read

    async def _apply(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        user_id: uuid.UUID,
        request: AttendanceCorrectionRequest,
    ) -> None:
        changes = _times(request.proposed_changes)
        if request.target_attendance_id is not None:
            await self._apply_to_worker(org, account_id, request, changes)
        elif request.target_record_id is not None:
            await self._apply_to_employee(org, user_id, request, changes)
        else:
            raise UnprocessableError("This request does not point at any attendance.")

    async def _apply_to_worker(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        request: AttendanceCorrectionRequest,
        changes: dict[str, datetime],
    ) -> None:
        row = await self.session.scalar(
            select(WorkerAttendance)
            .where(
                WorkerAttendance.organization_id == org,
                WorkerAttendance.id == request.target_attendance_id,
            )
            .with_for_update()
        )
        if row is None:
            raise NotFoundError("The attendance this request points at no longer exists.")
        if row.state == "locked":
            raise ConflictError("This day is locked. A locked attendance cannot be changed.")
        start = changes.get("check_in_at", row.check_in_at)
        end = changes.get("check_out_at", row.check_out_at)
        if start is not None and end is not None and end <= start:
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
                    new_value=str(value),
                    reason=request.reason,
                    changed_by=account_id,
                    correction_request_id=request.id,
                )
            )
            setattr(row, field, value)

    async def _apply_to_employee(
        self,
        org: uuid.UUID,
        user_id: uuid.UUID,
        request: AttendanceCorrectionRequest,
        changes: dict[str, datetime],
    ) -> None:
        record = await self.session.scalar(
            select(AttendanceRecord)
            .where(
                AttendanceRecord.organization_id == org,
                AttendanceRecord.id == request.target_record_id,
            )
            .with_for_update()
        )
        if record is None:
            raise NotFoundError("The attendance this request points at no longer exists.")
        start = changes.get("check_in_at", record.check_in_at)
        end = changes.get("check_out_at", record.check_out_at)
        if end is not None and end <= start:
            raise UnprocessableError("The check-out must be after the check-in.")
        overlap = await self.session.scalar(
            select(AttendanceRecord.id).where(
                AttendanceRecord.organization_id == org,
                AttendanceRecord.employee_id == record.employee_id,
                AttendanceRecord.id != record.id,
                AttendanceRecord.check_in_at < (end or datetime.max.replace(tzinfo=UTC)),
                func.coalesce(AttendanceRecord.check_out_at, datetime.max.replace(tzinfo=UTC))
                > start,
            )
        )
        if overlap is not None:
            raise ConflictError("This person has other attendance covering part of that time.")
        record.check_in_at = start
        record.check_out_at = end
        record.work_date = start.astimezone(UTC).date()
        record.corrected_by = user_id
        record.corrected_at = datetime.now(UTC)
        record.corrected_reason = request.reason

    async def _read(self, org: uuid.UUID, row: AttendanceCorrectionRequest) -> CorrectionRead:
        base: dict[str, Any] = {
            "id": row.id,
            "raised_as": row.raised_as,
            "proposed_changes": row.proposed_changes,
            "reason": row.reason,
            "status": row.status,
            "decision_note": row.decision_note,
            "created_at": row.created_at,
            "decided_at": row.decided_at,
        }
        if row.target_attendance_id is not None:
            found = (
                await self.session.execute(
                    select(WorkerAttendance, ContractorWorker)
                    .join(
                        ContractorWorker,
                        (ContractorWorker.id == WorkerAttendance.worker_id)
                        & (ContractorWorker.organization_id == WorkerAttendance.organization_id),
                    )
                    .where(
                        WorkerAttendance.organization_id == org,
                        WorkerAttendance.id == row.target_attendance_id,
                    )
                )
            ).first()
            if found is not None:
                attendance, worker = found
                return CorrectionRead(
                    **base,
                    subject_kind="worker",
                    subject_name=worker.full_name,
                    subject_code=worker.worker_code,
                    context=attendance.attendance_code,
                    work_date=attendance.work_date,
                    current_check_in_at=attendance.check_in_at,
                    current_check_out_at=attendance.check_out_at,
                )
        elif row.target_record_id is not None:
            emp_found = (
                await self.session.execute(
                    select(AttendanceRecord, Employee)
                    .join(
                        Employee,
                        (Employee.id == AttendanceRecord.employee_id)
                        & (Employee.organization_id == AttendanceRecord.organization_id),
                    )
                    .where(
                        AttendanceRecord.organization_id == org,
                        AttendanceRecord.id == row.target_record_id,
                    )
                )
            ).first()
            if emp_found is not None:
                record, employee = emp_found
                return CorrectionRead(
                    **base,
                    subject_kind="employee",
                    subject_name=employee.full_name,
                    subject_code=employee.employee_code,
                    work_date=record.work_date,
                    current_check_in_at=record.check_in_at,
                    current_check_out_at=record.check_out_at,
                )
        return CorrectionRead(
            **base, subject_kind="employee", subject_name="Unknown", subject_code="-"
        )
