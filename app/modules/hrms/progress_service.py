"""Business logic for daily progress logs, progress photos, productivity, and shift handovers."""

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.files import (
    MAX_FILE_BYTES,
    FileStorage,
    Upload,
    detect_content_type,
    new_key,
    read_bounded,
)
from app.modules.auth.models import User
from app.modules.hrms.audit import Audit
from app.modules.hrms.models import WorkSite
from app.modules.hrms.ops_models import HrmsShift
from app.modules.hrms.progress_models import DailyProgressLog, SiteHandover
from app.modules.hrms.progress_schemas import (
    HandoverAck,
    HandoverCreate,
    HandoverRead,
    ProductivityRow,
    ProgressCreate,
    ProgressRead,
    SiteActivityCreate,
    SiteActivityRead,
    SiteActivityUpdate,
    SiteLocationCreate,
    SiteLocationRead,
    SiteLocationUpdate,
)
from app.modules.hrms.scope import SiteScope
from app.modules.hrms.site_models import ConstructionActivity, SiteLocation, WorkerAttendance
from app.modules.projects.models import Project

MAX_PROGRESS_PHOTOS = 5
ALLOWED_IMAGE_TYPES = ("image/png", "image/jpeg")
IMAGE_EXT = {"image/png": "png", "image/jpeg": "jpg"}


@dataclass(frozen=True)
class PhotoFile:
    chunks: AsyncIterator[bytes]
    content_type: str
    name: str


def _location_label(loc: SiteLocation | None) -> str | None:
    if loc is None:
        return None
    parts = [p for p in (loc.tower, loc.floor, loc.zone) if p]
    return " / ".join(parts) if parts else None


def _scope_filter(project_col: Any, site_col: Any, scope: SiteScope) -> Any:
    if scope.grants is None:
        return True
    parts = [
        project_col == project if site is None else and_(project_col == project, site_col == site)
        for project, site in scope.grants
    ]
    return or_(*parts) if parts else False


class SiteProgressService:
    """Service layer for daily physical progress, productivity aggregation, and shift handovers."""

    def __init__(self, session: AsyncSession, storage: FileStorage | None = None) -> None:
        self.session = session
        self.storage = storage

    # ---- daily progress ------------------------------------------------------------------------

    async def record_progress(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        data: ProgressCreate,
        scope: SiteScope,
        audit: Audit,
    ) -> ProgressRead:
        today = datetime.now(UTC).date()
        if data.work_date > today:
            raise UnprocessableError("Progress cannot be logged for a future date.")
        scope.require(data.project_id, data.work_site_id)

        project = await self.session.scalar(
            select(Project).where(Project.id == data.project_id, Project.organization_id == org)
        )
        if project is None:
            raise NotFoundError("Project not found.")

        work_site = await self.session.scalar(
            select(WorkSite).where(
                WorkSite.id == data.work_site_id,
                WorkSite.organization_id == org,
                WorkSite.project_id == data.project_id,
                WorkSite.is_active.is_(True),
            )
        )
        if work_site is None:
            raise UnprocessableError("Active work site not found for this project.")

        activity = await self.session.scalar(
            select(ConstructionActivity).where(
                ConstructionActivity.id == data.activity_id,
                ConstructionActivity.organization_id == org,
                ConstructionActivity.project_id == data.project_id,
                ConstructionActivity.status == "active",
            )
        )
        if activity is None:
            raise UnprocessableError("Active construction activity not found for this project.")

        location: SiteLocation | None = None
        if data.location_id is not None:
            location = await self.session.scalar(
                select(SiteLocation).where(
                    SiteLocation.id == data.location_id,
                    SiteLocation.organization_id == org,
                    SiteLocation.work_site_id == data.work_site_id,
                )
            )
            if location is None:
                raise UnprocessableError("Site location does not belong to this work site.")

        hours_sum = await self.session.scalar(
            select(
                func.coalesce(
                    func.sum(WorkerAttendance.regular_hours + WorkerAttendance.overtime_hours), 0
                )
            ).where(
                WorkerAttendance.organization_id == org,
                WorkerAttendance.work_site_id == data.work_site_id,
                WorkerAttendance.activity_id == data.activity_id,
                WorkerAttendance.work_date == data.work_date,
                WorkerAttendance.status != "absent",
            )
        )

        row = DailyProgressLog(
            organization_id=org,
            project_id=data.project_id,
            work_site_id=data.work_site_id,
            location_id=data.location_id,
            activity_id=data.activity_id,
            work_date=data.work_date,
            planned_qty=data.planned_qty,
            completed_qty=data.completed_qty,
            uom=activity.uom or "unit",
            labour_hours_snapshot=Decimal(str(hours_sum or 0)).quantize(Decimal("0.01")),
            delay_reason=data.delay_reason,
            notes=data.notes,
            photo_keys=[],
            recorded_by=account_id,
        )
        self.session.add(row)
        try:
            await self.session.flush()
            await audit(
                "Daily progress recorded",
                f"{activity.code} {data.work_date}: {data.completed_qty} {row.uom}",
                row.id,
                "daily_progress",
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(
                "Daily progress for this site, activity, location, and date already exists."
            ) from exc
        return ProgressRead(
            id=row.id,
            project_id=row.project_id,
            project_name=project.name,
            work_site_id=row.work_site_id,
            work_site_name=work_site.name,
            location_id=row.location_id,
            location_label=_location_label(location),
            activity_id=row.activity_id,
            activity_code=activity.code,
            activity_name=activity.name,
            work_date=row.work_date,
            planned_qty=row.planned_qty,
            completed_qty=row.completed_qty,
            uom=row.uom,
            labour_hours_snapshot=row.labour_hours_snapshot,
            delay_reason=row.delay_reason,
            notes=row.notes,
            photo_keys=list(row.photo_keys),
            recorded_by=row.recorded_by,
            created_at=row.created_at,
        )

    async def list_progress(
        self,
        org: uuid.UUID,
        scope: SiteScope,
        *,
        project_id: uuid.UUID | None,
        work_site_id: uuid.UUID | None,
        activity_id: uuid.UUID | None,
        date_from: date | None,
        date_to: date | None,
        limit: int,
        offset: int,
    ) -> tuple[list[ProgressRead], int]:
        filters: list[Any] = [
            DailyProgressLog.organization_id == org,
            _scope_filter(DailyProgressLog.project_id, DailyProgressLog.work_site_id, scope),
        ]
        if project_id:
            filters.append(DailyProgressLog.project_id == project_id)
        if work_site_id:
            filters.append(DailyProgressLog.work_site_id == work_site_id)
        if activity_id:
            filters.append(DailyProgressLog.activity_id == activity_id)
        if date_from:
            filters.append(DailyProgressLog.work_date >= date_from)
        if date_to:
            filters.append(DailyProgressLog.work_date <= date_to)

        total = await self.session.scalar(
            select(func.count()).select_from(DailyProgressLog).where(*filters)
        )
        rows = (
            await self.session.execute(
                select(
                    DailyProgressLog,
                    Project.name,
                    WorkSite.name,
                    ConstructionActivity.code,
                    ConstructionActivity.name,
                    SiteLocation,
                )
                .join(Project, Project.id == DailyProgressLog.project_id)
                .join(WorkSite, WorkSite.id == DailyProgressLog.work_site_id)
                .join(
                    ConstructionActivity,
                    ConstructionActivity.id == DailyProgressLog.activity_id,
                )
                .outerjoin(SiteLocation, SiteLocation.id == DailyProgressLog.location_id)
                .where(*filters)
                .order_by(DailyProgressLog.work_date.desc(), DailyProgressLog.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
        ).all()
        items = [
            ProgressRead(
                id=row.id,
                project_id=row.project_id,
                project_name=project_name,
                work_site_id=row.work_site_id,
                work_site_name=site_name,
                location_id=row.location_id,
                location_label=_location_label(loc),
                activity_id=row.activity_id,
                activity_code=activity_code,
                activity_name=activity_name,
                work_date=row.work_date,
                planned_qty=row.planned_qty,
                completed_qty=row.completed_qty,
                uom=row.uom,
                labour_hours_snapshot=row.labour_hours_snapshot,
                delay_reason=row.delay_reason,
                notes=row.notes,
                photo_keys=list(row.photo_keys or []),
                recorded_by=row.recorded_by,
                created_at=row.created_at,
            )
            for row, project_name, site_name, activity_code, activity_name, loc in rows
        ]
        return items, int(total or 0)

    async def _progress_row(
        self, org: uuid.UUID, progress_id: uuid.UUID, scope: SiteScope, *, lock: bool = False
    ) -> DailyProgressLog:
        stmt = select(DailyProgressLog).where(
            DailyProgressLog.id == progress_id, DailyProgressLog.organization_id == org
        )
        if lock:
            stmt = stmt.with_for_update()
        row = await self.session.scalar(stmt)
        if row is None or not scope.allows(row.project_id, row.work_site_id):
            raise NotFoundError("Progress log not found.")
        return row

    async def attach_photo(
        self,
        org: uuid.UUID,
        progress_id: uuid.UUID,
        upload: Upload,
        scope: SiteScope,
        audit: Audit,
    ) -> ProgressRead:
        if self.storage is None:
            raise RuntimeError("File storage is not configured.")
        row = await self._progress_row(org, progress_id, scope, lock=True)
        existing = list(row.photo_keys or [])
        if len(existing) >= MAX_PROGRESS_PHOTOS:
            raise ConflictError(f"At most {MAX_PROGRESS_PHOTOS} photos can be attached per log.")
        data, _, _ = await read_bounded(
            upload, max_bytes=MAX_FILE_BYTES, allowed=ALLOWED_IMAGE_TYPES
        )
        key = new_key(org)
        await self.storage.put(key, data)
        try:
            row.photo_keys = [*existing, key]
            await audit("Daily progress photo attached", key, row.id, "daily_progress")
            await self.session.commit()
        except Exception:
            await self.storage.delete(key)
            raise
        items, _ = await self.list_progress(
            org,
            scope,
            project_id=row.project_id,
            work_site_id=row.work_site_id,
            activity_id=row.activity_id,
            date_from=row.work_date,
            date_to=row.work_date,
            limit=20,
            offset=0,
        )
        for item in items:
            if item.id == row.id:
                return item
        raise NotFoundError("Progress log not found.")

    async def open_photo(
        self,
        org: uuid.UUID,
        progress_id: uuid.UUID,
        photo_key: str,
        scope: SiteScope,
    ) -> PhotoFile:
        if self.storage is None:
            raise RuntimeError("File storage is not configured.")
        row = await self._progress_row(org, progress_id, scope)
        if photo_key not in (row.photo_keys or []) or not photo_key.startswith(f"{org}/"):
            raise NotFoundError("Photo not found.")
        stream = self.storage.stream(photo_key)
        try:
            first = await anext(stream)
        except (FileNotFoundError, StopAsyncIteration):
            raise NotFoundError("The photo file is missing.") from None
        content_type = detect_content_type(first[:16]) or "application/octet-stream"

        async def chunks() -> AsyncIterator[bytes]:
            yield first
            async for chunk in stream:
                yield chunk

        ext = IMAGE_EXT.get(content_type, "bin")
        return PhotoFile(chunks(), content_type, f"progress-{row.work_date:%Y%m%d}.{ext}")

    # ---- labour productivity -------------------------------------------------------------------

    async def labour_productivity(
        self,
        org: uuid.UUID,
        scope: SiteScope,
        *,
        project_id: uuid.UUID | None,
        date_from: date | None,
        date_to: date | None,
        show_costs: bool,
    ) -> list[ProductivityRow]:
        prog_filters: list[Any] = [
            DailyProgressLog.organization_id == org,
            _scope_filter(DailyProgressLog.project_id, DailyProgressLog.work_site_id, scope),
        ]
        att_filters: list[Any] = [
            WorkerAttendance.organization_id == org,
            WorkerAttendance.activity_id.is_not(None),
            WorkerAttendance.status != "absent",
            _scope_filter(WorkerAttendance.project_id, WorkerAttendance.work_site_id, scope),
        ]
        if project_id:
            prog_filters.append(DailyProgressLog.project_id == project_id)
            att_filters.append(WorkerAttendance.project_id == project_id)
        if date_from:
            prog_filters.append(DailyProgressLog.work_date >= date_from)
            att_filters.append(WorkerAttendance.work_date >= date_from)
        if date_to:
            prog_filters.append(DailyProgressLog.work_date <= date_to)
            att_filters.append(WorkerAttendance.work_date <= date_to)

        progress_rows = (
            await self.session.execute(
                select(
                    DailyProgressLog.project_id,
                    Project.name,
                    DailyProgressLog.activity_id,
                    ConstructionActivity.code,
                    ConstructionActivity.name,
                    ConstructionActivity.uom,
                    func.coalesce(func.sum(DailyProgressLog.planned_qty), 0),
                    func.coalesce(func.sum(DailyProgressLog.completed_qty), 0),
                )
                .join(Project, Project.id == DailyProgressLog.project_id)
                .join(
                    ConstructionActivity,
                    ConstructionActivity.id == DailyProgressLog.activity_id,
                )
                .where(*prog_filters)
                .group_by(
                    DailyProgressLog.project_id,
                    Project.name,
                    DailyProgressLog.activity_id,
                    ConstructionActivity.code,
                    ConstructionActivity.name,
                    ConstructionActivity.uom,
                )
            )
        ).all()

        attendance_rows = (
            await self.session.execute(
                select(
                    WorkerAttendance.project_id,
                    Project.name,
                    WorkerAttendance.activity_id,
                    ConstructionActivity.code,
                    ConstructionActivity.name,
                    ConstructionActivity.uom,
                    func.count(WorkerAttendance.id),
                    func.coalesce(func.sum(WorkerAttendance.regular_hours), 0),
                    func.coalesce(func.sum(WorkerAttendance.overtime_hours), 0),
                    func.coalesce(func.sum(WorkerAttendance.total_wage), 0),
                )
                .join(Project, Project.id == WorkerAttendance.project_id)
                .join(
                    ConstructionActivity,
                    ConstructionActivity.id == WorkerAttendance.activity_id,
                )
                .where(*att_filters)
                .group_by(
                    WorkerAttendance.project_id,
                    Project.name,
                    WorkerAttendance.activity_id,
                    ConstructionActivity.code,
                    ConstructionActivity.name,
                    ConstructionActivity.uom,
                )
            )
        ).all()

        merged: dict[tuple[uuid.UUID, uuid.UUID], dict[str, Any]] = {}
        for pid, pname, aid, acode, aname, auom, planned, completed in progress_rows:
            merged[(pid, aid)] = {
                "project_id": pid,
                "project_name": pname,
                "activity_id": aid,
                "activity_code": acode,
                "activity_name": aname,
                "uom": auom or "unit",
                "planned_qty": Decimal(str(planned or 0)).quantize(Decimal("0.001")),
                "completed_qty": Decimal(str(completed or 0)).quantize(Decimal("0.001")),
                "worker_days": 0,
                "regular_hours": Decimal("0.00"),
                "overtime_hours": Decimal("0.00"),
                "total_wage": Decimal("0.00"),
            }

        for pid, pname, att_aid, acode, aname, auom, wdays, reg_h, ot_h, wage in attendance_rows:
            if att_aid is None:
                continue
            entry = merged.setdefault(
                (pid, att_aid),
                {
                    "project_id": pid,
                    "project_name": pname,
                    "activity_id": att_aid,
                    "activity_code": acode,
                    "activity_name": aname,
                    "uom": auom or "unit",
                    "planned_qty": Decimal("0.000"),
                    "completed_qty": Decimal("0.000"),
                    "worker_days": 0,
                    "regular_hours": Decimal("0.00"),
                    "overtime_hours": Decimal("0.00"),
                    "total_wage": Decimal("0.00"),
                },
            )
            entry["worker_days"] = int(wdays or 0)
            entry["regular_hours"] = Decimal(str(reg_h or 0)).quantize(Decimal("0.01"))
            entry["overtime_hours"] = Decimal(str(ot_h or 0)).quantize(Decimal("0.01"))
            entry["total_wage"] = Decimal(str(wage or 0)).quantize(Decimal("0.01"))

        out: list[ProductivityRow] = []
        for entry in merged.values():
            total_hours = (entry["regular_hours"] + entry["overtime_hours"]).quantize(
                Decimal("0.01")
            )
            completed_qty: Decimal = entry["completed_qty"]
            hours_per_unit = (
                (total_hours / completed_qty).quantize(Decimal("0.01"))
                if completed_qty > 0
                else None
            )
            total_wage = entry["total_wage"] if show_costs else None
            cost_per_unit = (
                (entry["total_wage"] / completed_qty).quantize(Decimal("0.01"))
                if show_costs and completed_qty > 0
                else None
            )
            out.append(
                ProductivityRow(
                    project_id=entry["project_id"],
                    project_name=entry["project_name"],
                    activity_id=entry["activity_id"],
                    activity_code=entry["activity_code"],
                    activity_name=entry["activity_name"],
                    uom=entry["uom"],
                    planned_qty=entry["planned_qty"],
                    completed_qty=completed_qty,
                    worker_days=entry["worker_days"],
                    regular_hours=entry["regular_hours"],
                    overtime_hours=entry["overtime_hours"],
                    total_hours=total_hours,
                    total_wage=total_wage,
                    hours_per_unit=hours_per_unit,
                    cost_per_unit=cost_per_unit,
                )
            )
        out.sort(key=lambda r: (r.project_name.lower(), r.activity_code.lower()))
        return out

    # ---- shift handovers -----------------------------------------------------------------------

    async def _account_names(
        self, org: uuid.UUID, account_ids: set[uuid.UUID]
    ) -> dict[uuid.UUID, str]:
        if not account_ids:
            return {}
        rows = (
            await self.session.execute(
                select(User.account_id, User.name).where(
                    User.organization_id == org, User.account_id.in_(account_ids)
                )
            )
        ).all()
        return {acc_id: name for acc_id, name in rows if acc_id is not None}

    async def create_handover(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        data: HandoverCreate,
        scope: SiteScope,
        audit: Audit,
    ) -> HandoverRead:
        today = datetime.now(UTC).date()
        if data.handover_date > today:
            raise UnprocessableError("Shift handover cannot be created for a future date.")
        scope.require(data.project_id, data.work_site_id)

        project = await self.session.scalar(
            select(Project).where(Project.id == data.project_id, Project.organization_id == org)
        )
        if project is None:
            raise NotFoundError("Project not found.")

        work_site = await self.session.scalar(
            select(WorkSite).where(
                WorkSite.id == data.work_site_id,
                WorkSite.organization_id == org,
                WorkSite.project_id == data.project_id,
                WorkSite.is_active.is_(True),
            )
        )
        if work_site is None:
            raise UnprocessableError("Active work site not found for this project.")

        shift = await self.session.scalar(
            select(HrmsShift).where(
                HrmsShift.id == data.shift_id,
                HrmsShift.organization_id == org,
                HrmsShift.status == "active",
            )
        )
        if shift is None:
            raise UnprocessableError("Active shift not found.")

        manpower_summary = data.manpower_summary
        if not manpower_summary:
            counts = (
                await self.session.execute(
                    select(
                        func.count(WorkerAttendance.id).filter(
                            WorkerAttendance.status == "present"
                        ),
                        func.count(WorkerAttendance.id).filter(
                            WorkerAttendance.status == "half_day"
                        ),
                        func.count(WorkerAttendance.id).filter(WorkerAttendance.status == "absent"),
                    ).where(
                        WorkerAttendance.organization_id == org,
                        WorkerAttendance.work_site_id == data.work_site_id,
                        WorkerAttendance.shift_id == data.shift_id,
                        WorkerAttendance.work_date == data.handover_date,
                    )
                )
            ).one()
            manpower_summary = f"{counts[0]} present, {counts[1]} half-day, {counts[2]} absent"

        row = SiteHandover(
            organization_id=org,
            project_id=data.project_id,
            work_site_id=data.work_site_id,
            shift_id=data.shift_id,
            handover_date=data.handover_date,
            outgoing_account_id=account_id,
            active_activities_summary=data.active_activities_summary,
            manpower_summary=manpower_summary,
            open_issues=data.open_issues,
            status="submitted",
        )
        self.session.add(row)
        try:
            await self.session.flush()
            await audit(
                "Shift handover submitted",
                f"{work_site.name} · {shift.name} ({data.handover_date})",
                row.id,
                "site_handover",
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(
                "A shift handover for this site, shift, and date already exists."
            ) from exc

        names = await self._account_names(org, {account_id})
        return HandoverRead(
            id=row.id,
            project_id=row.project_id,
            project_name=project.name,
            work_site_id=row.work_site_id,
            work_site_name=work_site.name,
            shift_id=row.shift_id,
            shift_name=shift.name,
            handover_date=row.handover_date,
            outgoing_account_id=row.outgoing_account_id,
            outgoing_name=names.get(row.outgoing_account_id, "Supervisor"),
            incoming_account_id=None,
            incoming_name=None,
            active_activities_summary=row.active_activities_summary,
            manpower_summary=row.manpower_summary,
            open_issues=row.open_issues,
            status=row.status,
            acknowledged_at=row.acknowledged_at,
            acknowledgement_note=row.acknowledgement_note,
            created_at=row.created_at,
        )

    async def list_handovers(
        self,
        org: uuid.UUID,
        scope: SiteScope,
        *,
        project_id: uuid.UUID | None,
        work_site_id: uuid.UUID | None,
        handover_status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[HandoverRead], int]:
        filters: list[Any] = [
            SiteHandover.organization_id == org,
            _scope_filter(SiteHandover.project_id, SiteHandover.work_site_id, scope),
        ]
        if project_id:
            filters.append(SiteHandover.project_id == project_id)
        if work_site_id:
            filters.append(SiteHandover.work_site_id == work_site_id)
        if handover_status:
            filters.append(SiteHandover.status == handover_status)

        total = await self.session.scalar(
            select(func.count()).select_from(SiteHandover).where(*filters)
        )
        rows = (
            await self.session.execute(
                select(SiteHandover, Project.name, WorkSite.name, HrmsShift.name)
                .join(Project, Project.id == SiteHandover.project_id)
                .join(WorkSite, WorkSite.id == SiteHandover.work_site_id)
                .join(HrmsShift, HrmsShift.id == SiteHandover.shift_id)
                .where(*filters)
                .order_by(SiteHandover.handover_date.desc(), SiteHandover.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
        ).all()

        account_ids = {row.outgoing_account_id for row, *_ in rows} | {
            row.incoming_account_id for row, *_ in rows if row.incoming_account_id is not None
        }
        names = await self._account_names(org, account_ids)
        items = [
            HandoverRead(
                id=row.id,
                project_id=row.project_id,
                project_name=project_name,
                work_site_id=row.work_site_id,
                work_site_name=site_name,
                shift_id=row.shift_id,
                shift_name=shift_name,
                handover_date=row.handover_date,
                outgoing_account_id=row.outgoing_account_id,
                outgoing_name=names.get(row.outgoing_account_id, "Supervisor"),
                incoming_account_id=row.incoming_account_id,
                incoming_name=(
                    names.get(row.incoming_account_id, "Supervisor")
                    if row.incoming_account_id is not None
                    else None
                ),
                active_activities_summary=row.active_activities_summary,
                manpower_summary=row.manpower_summary,
                open_issues=row.open_issues,
                status=row.status,
                acknowledged_at=row.acknowledged_at,
                acknowledgement_note=row.acknowledgement_note,
                created_at=row.created_at,
            )
            for row, project_name, site_name, shift_name in rows
        ]
        return items, int(total or 0)

    async def acknowledge_handover(
        self,
        org: uuid.UUID,
        account_id: uuid.UUID,
        handover_id: uuid.UUID,
        data: HandoverAck,
        scope: SiteScope,
        audit: Audit,
    ) -> HandoverRead:
        row = await self.session.scalar(
            select(SiteHandover)
            .where(SiteHandover.id == handover_id, SiteHandover.organization_id == org)
            .with_for_update()
        )
        if row is None or not scope.allows(row.project_id, row.work_site_id):
            raise NotFoundError("Shift handover not found.")
        if row.status != "submitted":
            raise ConflictError("This shift handover has already been acknowledged.")
        if row.outgoing_account_id == account_id:
            raise ConflictError("Another supervisor must acknowledge this shift handover.")

        row.status = "acknowledged"
        row.incoming_account_id = account_id
        row.acknowledged_at = datetime.now(UTC)
        row.acknowledgement_note = data.note
        await audit("Shift handover acknowledged", data.note or "", row.id, "site_handover")
        await self.session.commit()

        items, _ = await self.list_handovers(
            org,
            scope,
            project_id=row.project_id,
            work_site_id=row.work_site_id,
            handover_status="acknowledged",
            limit=20,
            offset=0,
        )
        for item in items:
            if item.id == row.id:
                return item
        raise NotFoundError("Shift handover not found.")

    # ---- site locations & construction activities (Site setup) -------------------------------

    async def list_locations(
        self, org: uuid.UUID, scope: SiteScope, *, work_site_id: uuid.UUID | None = None
    ) -> list[SiteLocationRead]:
        stmt = (
            select(SiteLocation, WorkSite.project_id)
            .join(WorkSite, WorkSite.id == SiteLocation.work_site_id)
            .where(SiteLocation.organization_id == org)
            .order_by(SiteLocation.tower, SiteLocation.floor, SiteLocation.zone)
        )
        if work_site_id is not None:
            stmt = stmt.where(SiteLocation.work_site_id == work_site_id)
        rows = (await self.session.execute(stmt)).all()
        return [
            SiteLocationRead(
                id=loc.id,
                work_site_id=loc.work_site_id,
                tower=loc.tower,
                floor=loc.floor,
                zone=loc.zone,
                label=_location_label(loc) or "",
                created_at=loc.created_at,
            )
            for loc, project_id in rows
            if scope.allows(project_id, loc.work_site_id)
        ]

    async def create_location(
        self,
        org: uuid.UUID,
        data: SiteLocationCreate,
        scope: SiteScope,
        audit: Audit,
    ) -> SiteLocationRead:
        work_site = await self.session.scalar(
            select(WorkSite).where(
                WorkSite.id == data.work_site_id,
                WorkSite.organization_id == org,
                WorkSite.is_active.is_(True),
            )
        )
        if work_site is None:
            raise NotFoundError("Active work site not found.")
        scope.require(work_site.project_id, work_site.id)

        row = SiteLocation(
            organization_id=org,
            work_site_id=work_site.id,
            tower=data.tower,
            floor=data.floor,
            zone=data.zone,
        )
        self.session.add(row)
        try:
            await self.session.flush()
            label = _location_label(row) or ""
            await audit("Site location created", label, row.id, "site_location")
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("This site location already exists.") from exc
        return SiteLocationRead(
            id=row.id,
            work_site_id=row.work_site_id,
            tower=row.tower,
            floor=row.floor,
            zone=row.zone,
            label=label,
            created_at=row.created_at,
        )

    async def update_location(
        self,
        org: uuid.UUID,
        location_id: uuid.UUID,
        data: SiteLocationUpdate,
        scope: SiteScope,
        audit: Audit,
    ) -> SiteLocationRead:
        pair = (
            await self.session.execute(
                select(SiteLocation, WorkSite.project_id)
                .join(WorkSite, WorkSite.id == SiteLocation.work_site_id)
                .where(SiteLocation.id == location_id, SiteLocation.organization_id == org)
            )
        ).first()
        if pair is None:
            raise NotFoundError("Site location not found.")
        row, project_id = pair
        scope.require(project_id, row.work_site_id)

        updates = data.model_dump(exclude_unset=True)
        for field, value in updates.items():
            setattr(row, field, value)
        if not any((row.tower, row.floor, row.zone)):
            raise UnprocessableError("Specify at least a tower, floor, or zone.")

        try:
            label = _location_label(row) or ""
            await audit("Site location updated", label, row.id, "site_location")
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("This site location already exists.") from exc
        return SiteLocationRead(
            id=row.id,
            work_site_id=row.work_site_id,
            tower=row.tower,
            floor=row.floor,
            zone=row.zone,
            label=label,
            created_at=row.created_at,
        )

    async def _validate_activity_parent(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        parent_id: uuid.UUID | None,
        *,
        self_id: uuid.UUID | None = None,
    ) -> None:
        if parent_id is None:
            return
        if self_id is not None and parent_id == self_id:
            raise UnprocessableError("An activity cannot be its own parent.")
        cursor: uuid.UUID | None = parent_id
        seen: set[uuid.UUID] = {self_id} if self_id is not None else set()
        while cursor is not None:
            if cursor in seen:
                raise UnprocessableError("Parent activity cannot form a cycle.")
            seen.add(cursor)
            parent = await self.session.scalar(
                select(ConstructionActivity).where(
                    ConstructionActivity.id == cursor,
                    ConstructionActivity.organization_id == org,
                    ConstructionActivity.project_id == project_id,
                )
            )
            if parent is None:
                raise UnprocessableError("Parent activity must belong to the same project.")
            cursor = parent.parent_id

    async def list_activities(
        self,
        org: uuid.UUID,
        scope: SiteScope,
        *,
        project_id: uuid.UUID | None = None,
        activity_status: str | None = "active",
    ) -> list[SiteActivityRead]:
        filters: list[Any] = [ConstructionActivity.organization_id == org]
        if project_id is not None:
            filters.append(ConstructionActivity.project_id == project_id)
        if activity_status is not None:
            filters.append(ConstructionActivity.status == activity_status)
        rows = (
            await self.session.scalars(
                select(ConstructionActivity).where(*filters).order_by(ConstructionActivity.code)
            )
        ).all()
        return [
            SiteActivityRead.model_validate(row) for row in rows if scope.allows(row.project_id)
        ]

    async def create_activity(
        self,
        org: uuid.UUID,
        data: SiteActivityCreate,
        scope: SiteScope,
        audit: Audit,
    ) -> SiteActivityRead:
        project = await self.session.scalar(
            select(Project).where(Project.id == data.project_id, Project.organization_id == org)
        )
        if project is None:
            raise NotFoundError("Project not found.")
        scope.require(project.id)
        await self._validate_activity_parent(org, project.id, data.parent_id)

        row = ConstructionActivity(
            organization_id=org,
            project_id=project.id,
            code=data.code,
            name=data.name,
            wbs_ref=data.wbs_ref,
            uom=data.uom,
            parent_id=data.parent_id,
            status="active",
        )
        self.session.add(row)
        try:
            await self.session.flush()
            await audit(
                "Construction activity created",
                f"{row.code} · {row.name}",
                row.id,
                "construction_activity",
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(
                "An activity with this code already exists for this project."
            ) from exc
        return SiteActivityRead.model_validate(row)

    async def update_activity(
        self,
        org: uuid.UUID,
        activity_id: uuid.UUID,
        data: SiteActivityUpdate,
        scope: SiteScope,
        audit: Audit,
    ) -> SiteActivityRead:
        row = await self.session.scalar(
            select(ConstructionActivity).where(
                ConstructionActivity.id == activity_id,
                ConstructionActivity.organization_id == org,
            )
        )
        if row is None:
            raise NotFoundError("Construction activity not found.")
        scope.require(row.project_id)

        updates = data.model_dump(exclude_unset=True)
        if "parent_id" in updates:
            await self._validate_activity_parent(
                org, row.project_id, updates["parent_id"], self_id=row.id
            )
        for field, value in updates.items():
            setattr(row, field, value)
        await audit(
            "Construction activity updated",
            f"{row.code} · {row.name}",
            row.id,
            "construction_activity",
        )
        await self.session.commit()
        return SiteActivityRead.model_validate(row)
