"""Work sites and attendance: QR + GPS check-in, manual entries and corrections, the daily board.

A person scans the QR code printed at a site. The phone sends where it is, and the *server* decides:
the code must belong to an active site of the organization, the position must be accurate enough,
and it must lie inside the site's radius. The same scan checks a person in, and out again (one open
record at a time, enforced by the database). Nothing the phone says about distance is trusted.
"""

import math
import secrets
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.auth.interface import module_permissions
from app.modules.hrms.base import HrmsBase
from app.modules.hrms.models import AttendanceRecord, Employee, WorkSite
from app.modules.hrms.repository import Row
from app.modules.hrms.schemas import (
    AttendanceCorrection,
    AttendanceRecordOut,
    DailyAttendance,
    DailyRow,
    DailySummary,
    ManualAttendance,
    ManualAttendanceBulk,
    MyAttendance,
    Punch,
    PunchResult,
    WorkSiteCreate,
    WorkSiteOut,
    WorkSiteUpdate,
)
from app.modules.hrms.scope import SiteScope

# The day a record belongs to is the day on the clock where the work happens. One zone for now;
# a per-organization zone is a setting to add when a second country needs it.
WORK_TZ = ZoneInfo("Asia/Kolkata")
EARTH_RADIUS_M = 6_371_000
MAX_ACCURACY_M = 150  # a fix worse than this proves nothing about being on site
MIN_GAP_SECONDS = 60  # a double scan is not a check-in followed by a check-out
STALE_AFTER = timedelta(hours=20)  # an open record older than this was never checked out
FUTURE_SLACK = timedelta(minutes=5)

STALE_NOTE = "No check-out was recorded; closed when the next check-in came."


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Metres between two points on the earth (haversine)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def work_date_of(moment: datetime) -> date:
    return moment.astimezone(WORK_TZ).date()


def today() -> date:
    return work_date_of(datetime.now(UTC))


def summarise(rows: list[DailyRow]) -> DailySummary:
    working = sum(1 for r in rows if r.status == "working")
    present = sum(1 for r in rows if r.status == "present")
    return DailySummary(
        total=len(rows),
        working=working,
        present=present,
        absent=len(rows) - working - present,
        total_hours=sum((r.hours or Decimal(0) for r in rows), Decimal(0)),
    )


def daily_row(r: Row) -> DailyRow:
    status = "absent" if r["record_id"] is None else ("working" if r["is_open"] else "present")
    return DailyRow.model_validate({**dict(r), "status": status})


class AttendanceService(HrmsBase):
    # --- work sites ------------------------------------------------------------------------

    async def _manages_hrms(self, ctx: AuthContext) -> bool:
        """Whether the caller's HRMS role (not their organization role) lets them manage HRMS."""
        if ctx.account is None:
            return False
        held = await module_permissions(self.session, ctx.organization.id, ctx.account.id, "hrms")
        return "hrms:manage" in held

    @staticmethod
    def _site_out(row: Row, *, show_token: bool) -> WorkSiteOut:
        data = dict(row)
        if not show_token:
            data["qr_token"] = None
        return WorkSiteOut.model_validate(data)

    async def list_sites(
        self, ctx: AuthContext, *, project_id: uuid.UUID | None, scope: SiteScope | None = None
    ) -> list[WorkSiteOut]:
        rows = await self.repo.sites(ctx.organization.id, project_id=project_id)
        show = await self._manages_hrms(ctx)
        return [
            self._site_out(r, show_token=show)
            for r in rows
            if scope is None or scope.allows(r["project_id"], r["id"])
        ]

    async def _site_response(self, ctx: AuthContext, site_id: uuid.UUID) -> WorkSiteOut:
        row = await self.repo.site_row(ctx.organization.id, site_id)
        if row is None:
            raise NotFoundError("Site not found.")
        return self._site_out(row, show_token=await self._manages_hrms(ctx))

    async def create_site(
        self, ctx: AuthContext, client: ClientInfo, data: WorkSiteCreate
    ) -> WorkSiteOut:
        org = ctx.organization.id
        if not await self.repo.project_exists(org, data.project_id):
            raise UnprocessableError("The project does not exist.")
        if await self.repo.site_name_taken(org, data.project_id, data.name, None):
            raise ConflictError("This project already has a site with this name.")
        site = WorkSite(
            organization_id=org,
            project_id=data.project_id,
            name=data.name,
            latitude=data.latitude,
            longitude=data.longitude,
            radius_m=data.radius_m,
            qr_token=secrets.token_urlsafe(24),
        )
        self.session.add(site)
        await self._flush()
        await self._audit(ctx, client, "Work site added", data.name, site.id, "work_site")
        await self._commit()
        return await self._site_response(ctx, site.id)

    async def update_site(
        self, ctx: AuthContext, client: ClientInfo, site_id: uuid.UUID, data: WorkSiteUpdate
    ) -> WorkSiteOut:
        org = ctx.organization.id
        site = await self.repo.site(org, site_id)
        if site is None:
            raise NotFoundError("Site not found.")
        sent = data.model_fields_set
        for name in sent:
            if getattr(data, name) is None:
                raise UnprocessableError(f"{name.replace('_', ' ').capitalize()} cannot be empty.")
        if (
            "name" in sent
            and data.name is not None
            and await self.repo.site_name_taken(org, site.project_id, data.name, site.id)
        ):
            raise ConflictError("This project already has a site with this name.")
        for name in sent:
            setattr(site, name, getattr(data, name))
        await self._flush()
        await self._audit(ctx, client, "Work site changed", site.name, site.id, "work_site")
        await self._commit()
        return await self._site_response(ctx, site_id)

    async def rotate_qr(
        self, ctx: AuthContext, client: ClientInfo, site_id: uuid.UUID
    ) -> WorkSiteOut:
        """A new code; the printed one stops working at once."""
        site = await self.repo.site(ctx.organization.id, site_id)
        if site is None:
            raise NotFoundError("Site not found.")
        site.qr_token = secrets.token_urlsafe(24)
        await self._flush()
        await self._audit(ctx, client, "Site QR code replaced", site.name, site.id, "work_site")
        await self._commit()
        return await self._site_response(ctx, site_id)

    # --- checking in and out ---------------------------------------------------------------

    async def _record_out(self, org: uuid.UUID, record_id: uuid.UUID) -> AttendanceRecordOut:
        row = await self.repo.record_row(org, record_id)
        if row is None:
            raise NotFoundError("Attendance record not found.")
        return AttendanceRecordOut.model_validate(dict(row))

    async def close_stale(
        self, record: AttendanceRecord, moment: datetime
    ) -> AttendanceRecord | None:
        """An open record from long ago was never checked out. Close it with no hours, so a new
        check-in can open, and say so on the record for a supervisor to correct."""
        if moment - record.check_in_at <= STALE_AFTER:
            return record
        record.check_out_at = record.check_in_at
        record.note = (f"{record.note} " if record.note else "") + STALE_NOTE
        await self._flush()
        return None

    async def punch(self, ctx: AuthContext, data: Punch) -> PunchResult:
        """The same scan checks in, or out when the person is already in."""
        org = ctx.organization.id
        employee = await self.repo.employee_for_user(org, ctx.user.id)
        if employee is None or employee.status == "exited":
            raise UnprocessableError(
                "Your account is not linked to an active employee record. Ask HR to link it."
            )
        site = await self.repo.site_by_token(org, data.qr_token)
        if site is None or not site.is_active:
            raise NotFoundError("This QR code is not valid. Ask for the current one.")
        if data.accuracy_m is not None and data.accuracy_m > MAX_ACCURACY_M:
            raise UnprocessableError(
                f"Your location is only accurate to {int(data.accuracy_m)} m. "
                "Move to open sky and try again."
            )
        metres = round(
            distance_m(
                float(data.latitude),
                float(data.longitude),
                float(site.latitude),
                float(site.longitude),
            )
        )
        if metres > site.radius_m:
            raise UnprocessableError(
                f"You are {metres} m from {site.name}. "
                f"Check in within {site.radius_m} m of the site."
            )
        now = datetime.now(UTC)
        action: Literal["check_in", "check_out"]
        open_record = await self.repo.open_record(org, employee.id)
        if open_record is not None:
            open_record = await self.close_stale(open_record, now)
        if open_record is None:
            last = await self.repo.last_touch(org, employee.id)
            if last is not None and (now - last).total_seconds() < MIN_GAP_SECONDS:
                raise ConflictError("You just checked out. Wait a minute before checking in again.")
            record = AttendanceRecord(
                organization_id=org,
                employee_id=employee.id,
                work_site_id=site.id,
                work_date=work_date_of(now),
                check_in_at=now,
                source="qr_gps",
                in_latitude=data.latitude,
                in_longitude=data.longitude,
                in_distance_m=metres,
            )
            self.session.add(record)
            action = "check_in"
        else:
            if open_record.work_site_id not in (None, site.id):
                other = (
                    await self.repo.site(org, open_record.work_site_id)
                    if open_record.work_site_id
                    else None
                )
                where = other.name if other else "another site"
                raise UnprocessableError(
                    f"You checked in at {where}. Scan that site's code to check out."
                )
            if (now - open_record.check_in_at).total_seconds() < MIN_GAP_SECONDS:
                raise ConflictError("You just checked in. Wait a minute before checking out.")
            open_record.check_out_at = now
            open_record.out_latitude = data.latitude
            open_record.out_longitude = data.longitude
            open_record.out_distance_m = metres
            record = open_record
            action = "check_out"
        await self._flush()
        record_id = record.id
        await self._commit()
        return PunchResult(
            action=action,
            distance_m=metres,
            site_name=site.name,
            record=await self._record_out(org, record_id),
        )

    # --- supervisors -----------------------------------------------------------------------

    def _check_times(self, start: datetime, end: datetime | None) -> None:
        limit = datetime.now(UTC) + FUTURE_SLACK
        if start > limit or (end is not None and end > limit):
            raise UnprocessableError("A time cannot be in the future.")
        if end is not None and end < start:
            raise UnprocessableError("The check-out cannot be before the check-in.")
        if end is not None and end - start > timedelta(hours=24):
            raise UnprocessableError("A record cannot run longer than 24 hours.")

    async def _create_manual_record(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        employee: Employee,
        *,
        work_site_id: uuid.UUID | None,
        check_in_at: datetime,
        check_out_at: datetime | None,
        reason: str,
    ) -> AttendanceRecord:
        now = datetime.now(UTC)
        record = AttendanceRecord(
            organization_id=ctx.organization.id,
            employee_id=employee.id,
            work_site_id=work_site_id,
            work_date=work_date_of(check_in_at),
            check_in_at=check_in_at,
            check_out_at=check_out_at,
            source="manual",
            note=reason,
            corrected_by=ctx.user.id,
            corrected_at=now,
            corrected_reason=reason,
        )
        self.session.add(record)
        await self._flush()
        await self._audit(
            ctx,
            client,
            "Attendance entered by hand",
            f"{employee.employee_code}: {reason}",
            record.id,
            "attendance",
        )
        return record

    async def add_manual(
        self, ctx: AuthContext, client: ClientInfo, data: ManualAttendance
    ) -> AttendanceRecordOut:
        org = ctx.organization.id
        employee = await self.repo.employee(org, data.employee_id)
        if employee is None:
            raise UnprocessableError("The employee does not exist.")
        if data.work_site_id and await self.repo.site(org, data.work_site_id) is None:
            raise UnprocessableError("The site does not exist.")
        self._check_times(data.check_in_at, data.check_out_at)
        if await self.repo.overlaps(org, employee.id, data.check_in_at, data.check_out_at, None):
            raise ConflictError("This person already has attendance covering part of that time.")
        record = await self._create_manual_record(
            ctx,
            client,
            employee,
            work_site_id=data.work_site_id,
            check_in_at=data.check_in_at,
            check_out_at=data.check_out_at,
            reason=data.reason,
        )
        record_id = record.id
        await self._commit()
        return await self._record_out(org, record_id)

    async def add_manual_bulk(
        self, ctx: AuthContext, client: ClientInfo, data: ManualAttendanceBulk
    ) -> list[AttendanceRecordOut]:
        org = ctx.organization.id
        if len(set(data.employee_ids)) != len(data.employee_ids):
            raise UnprocessableError("Choose each employee only once.")
        if data.work_site_id and await self.repo.site(org, data.work_site_id) is None:
            raise UnprocessableError("The site does not exist.")
        self._check_times(data.check_in_at, data.check_out_at)

        employees: list[Employee] = []
        for employee_id in data.employee_ids:
            employee = await self.repo.employee(org, employee_id)
            if employee is None:
                raise UnprocessableError("The employee does not exist.")
            if await self.repo.overlaps(
                org, employee.id, data.check_in_at, data.check_out_at, None
            ):
                raise ConflictError(
                    f"{employee.employee_code} already has attendance covering part of that time."
                )
            employees.append(employee)

        records = [
            await self._create_manual_record(
                ctx,
                client,
                employee,
                work_site_id=data.work_site_id,
                check_in_at=data.check_in_at,
                check_out_at=data.check_out_at,
                reason=data.reason,
            )
            for employee in employees
        ]
        await self._commit()
        return [await self._record_out(org, record.id) for record in records]

    async def correct(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        record_id: uuid.UUID,
        data: AttendanceCorrection,
    ) -> AttendanceRecordOut:
        org = ctx.organization.id
        record = await self.repo.record(org, record_id)
        if record is None:
            raise NotFoundError("Attendance record not found.")
        start = data.check_in_at or record.check_in_at
        end = data.check_out_at or record.check_out_at
        self._check_times(start, end)
        if await self.repo.overlaps(org, record.employee_id, start, end, record.id):
            raise ConflictError("This person has other attendance covering part of that time.")
        record.check_in_at = start
        record.check_out_at = end
        record.work_date = work_date_of(start)
        record.corrected_by = ctx.user.id
        record.corrected_at = datetime.now(UTC)
        record.corrected_reason = data.reason
        await self._flush()
        await self._audit(ctx, client, "Attendance corrected", data.reason, record.id, "attendance")
        await self._commit()
        return await self._record_out(org, record_id)

    # --- reading ---------------------------------------------------------------------------

    async def daily(
        self,
        ctx: AuthContext,
        day: date | None,
        *,
        department_id: uuid.UUID | None,
        q: str | None,
        status: str | None,
    ) -> DailyAttendance:
        day = day or today()
        rows = [
            daily_row(r)
            for r in await self.repo.daily(
                ctx.organization.id, day, department_id=department_id, q=q
            )
        ]
        summary = summarise(rows)
        items = [r for r in rows if status is None or r.status == status]
        return DailyAttendance(date=day, summary=summary, items=items)

    async def records(
        self,
        ctx: AuthContext,
        start: date,
        end: date,
        *,
        employee_id: uuid.UUID | None,
        site_id: uuid.UUID | None,
        limit: int,
        offset: int,
    ) -> tuple[list[AttendanceRecordOut], int]:
        if end < start:
            raise UnprocessableError("The end date is before the start date.")
        if (end - start).days > 92:
            raise UnprocessableError("Ask for at most 93 days at a time.")
        rows, total = await self.repo.records_between(
            ctx.organization.id,
            start,
            end,
            employee_id=employee_id,
            site_id=site_id,
            limit=limit,
            offset=offset,
        )
        return [AttendanceRecordOut.model_validate(dict(r)) for r in rows], total

    async def mine(self, ctx: AuthContext, *, limit: int = 20, offset: int = 0) -> MyAttendance:
        org = ctx.organization.id
        employee = await self.repo.employee_for_user(org, ctx.user.id)
        if employee is None:
            return MyAttendance(
                employee_id=None,
                employee_name=None,
                open_record=None,
                recent=[],
                total=0,
                limit=limit,
                offset=offset,
            )
        open_record = await self.repo.open_record(org, employee.id)
        recent, total = await self.repo.records_for_employee(
            org, employee.id, limit=limit, offset=offset
        )
        opened: dict[str, Any] | None = None
        if open_record is not None:
            row = await self.repo.record_row(org, open_record.id)
            opened = dict(row) if row else None
        return MyAttendance(
            employee_id=employee.id,
            employee_name=employee.full_name,
            open_record=AttendanceRecordOut.model_validate(opened) if opened else None,
            recent=[AttendanceRecordOut.model_validate(dict(r)) for r in recent],
            total=total,
            limit=limit,
            offset=offset,
        )
