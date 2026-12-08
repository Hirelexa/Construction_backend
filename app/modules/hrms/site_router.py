"""Site Manager and Supervisor portal endpoints."""

from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Response, status
from pydantic import BaseModel
from sqlalchemy import and_, func, select

from app.api.deps import SessionDep
from app.core.errors import AppError, ErrorResponse, ForbiddenError, NotFoundError
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import CurrentAuth, require_module_permission
from app.modules.hrms.attendance import today
from app.modules.hrms.labour_safety_models import SiteAssignment, WorkerAttendance
from app.modules.hrms.models import WorkSite
from app.modules.hrms.site_schemas import (
    SiteAttendanceBulkCreate,
    SiteAttendanceBulkRead,
    SiteAttendanceBulkResult,
    SiteAttendanceCreate,
    SiteAttendanceRead,
)
from app.modules.hrms.site_service import SiteService
from app.modules.projects.models import Project

site_router = APIRouter(responses={401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}})

SiteRole = require_module_permission("hrms", "hrms:attendance_record")
BulkAttendanceRole = require_module_permission("hrms", "hrms:attendance_bulk")
AttendanceReadAccess = require_module_permission("hrms", "hrms:attendance_record")


def _attendance_read(row: WorkerAttendance, auth: CurrentAuth) -> SiteAttendanceRead:
    data = SiteAttendanceRead.model_validate(row)
    if "hrms:wage_rate_view" not in auth.permissions:
        return data.model_copy(
            update={"daily_rate": None, "overtime_rate": None, "total_wage": None}
        )
    return data


class SiteScopeAssignment(BaseModel):
    project_id: UUID
    project_code: str
    project_name: str
    site_id: UUID | None
    site_name: str | None
    role: str
    valid_from: date
    valid_to: date | None


class SiteScopeRead(BaseModel):
    as_of: date
    assignments: list[SiteScopeAssignment]


@site_router.get(
    "/site/me/scope",
    response_model=SiteScopeRead,
    dependencies=[SiteRole],
)
async def my_site_scope(session: SessionDep, auth: CurrentAuth) -> SiteScopeRead:
    if auth.account is None:
        raise ForbiddenError("A linked account is required for site access.")

    as_of = today()
    rows = await session.execute(
        select(SiteAssignment, Project, WorkSite)
        .join(
            Project,
            and_(
                Project.id == SiteAssignment.project_id,
                Project.organization_id == SiteAssignment.organization_id,
            ),
        )
        .outerjoin(
            WorkSite,
            and_(
                WorkSite.id == SiteAssignment.work_site_id,
                WorkSite.project_id == SiteAssignment.project_id,
                WorkSite.organization_id == SiteAssignment.organization_id,
            ),
        )
        .where(
            SiteAssignment.organization_id == auth.organization.id,
            SiteAssignment.account_id == auth.account.id,
            SiteAssignment.status == "active",
            SiteAssignment.valid_from <= as_of,
            (SiteAssignment.valid_to.is_(None)) | (SiteAssignment.valid_to >= as_of),
        )
        .order_by(Project.code, WorkSite.name, SiteAssignment.role)
    )

    assignments = [
        SiteScopeAssignment(
            project_id=assignment.project_id,
            project_code=project.code,
            project_name=project.name,
            site_id=assignment.work_site_id,
            site_name=site.name if site is not None else None,
            role=assignment.role,
            valid_from=assignment.valid_from,
            valid_to=assignment.valid_to,
        )
        for assignment, project, site in rows
    ]
    return SiteScopeRead(as_of=as_of, assignments=assignments)


@site_router.post(
    "/site-attendance",
    response_model=SiteAttendanceRead,
    response_model_exclude_none=True,
    status_code=status.HTTP_201_CREATED,
    dependencies=[SiteRole],
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
async def record_site_attendance(
    data: SiteAttendanceCreate,
    session: SessionDep,
    auth: CurrentAuth,
    response: Response,
) -> SiteAttendanceRead:
    row, created = await SiteService(session).record_attendance(auth, data)
    if not created:
        response.status_code = status.HTTP_200_OK
    return _attendance_read(row, auth)


@site_router.post(
    "/site-attendance/bulk",
    response_model=SiteAttendanceBulkRead,
    status_code=status.HTTP_207_MULTI_STATUS,
    dependencies=[BulkAttendanceRole],
)
async def record_site_attendance_bulk(
    data: SiteAttendanceBulkCreate, session: SessionDep, auth: CurrentAuth
) -> SiteAttendanceBulkRead:
    service = SiteService(session)
    results: list[SiteAttendanceBulkResult] = []
    for index, record in enumerate(data.records):
        try:
            row, created = await service.record_attendance(auth, record)
            results.append(
                SiteAttendanceBulkResult(
                    index=index,
                    client_ref=record.client_ref,
                    result="created" if created else "duplicate",
                    attendance_code=row.attendance_code,
                )
            )
        except AppError as exc:
            results.append(
                SiteAttendanceBulkResult(
                    index=index,
                    client_ref=record.client_ref,
                    result="rejected",
                    message=exc.message,
                )
            )
    return SiteAttendanceBulkRead(results=results)


@site_router.get(
    "/site-attendance",
    response_model=Page[SiteAttendanceRead],
    response_model_exclude_none=True,
    dependencies=[AttendanceReadAccess],
)
async def list_site_attendance(
    page: PageQuery,
    session: SessionDep,
    auth: CurrentAuth,
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
    project_id: UUID | None = None,
    work_site_id: UUID | None = None,
    contractor_id: UUID | None = None,
) -> Page[SiteAttendanceRead]:
    service = SiteService(session)
    visible = await service.visible_attendance_filter(auth)
    filters = [
        WorkerAttendance.organization_id == auth.organization.id,
        visible,
    ]
    if start is not None:
        filters.append(WorkerAttendance.work_date >= start)
    if end is not None:
        filters.append(WorkerAttendance.work_date <= end)
    if project_id is not None:
        filters.append(WorkerAttendance.project_id == project_id)
    if work_site_id is not None:
        filters.append(WorkerAttendance.work_site_id == work_site_id)
    if contractor_id is not None:
        filters.append(WorkerAttendance.contractor_id == contractor_id)
    total = await session.scalar(select(func.count()).select_from(WorkerAttendance).where(*filters))
    rows = await session.scalars(
        select(WorkerAttendance)
        .where(*filters)
        .order_by(WorkerAttendance.work_date.desc(), WorkerAttendance.attendance_code)
        .limit(page.limit)
        .offset(page.offset)
    )
    return Page(
        items=[_attendance_read(row, auth) for row in rows],
        total=total or 0,
        limit=page.limit,
        offset=page.offset,
    )


@site_router.get(
    "/site-attendance/{attendance_id}",
    response_model=SiteAttendanceRead,
    response_model_exclude_none=True,
    dependencies=[AttendanceReadAccess],
    responses={404: {"model": ErrorResponse}},
)
async def get_site_attendance(
    attendance_id: UUID, session: SessionDep, auth: CurrentAuth
) -> SiteAttendanceRead:
    visible = await SiteService(session).visible_attendance_filter(auth)
    row = await session.scalar(
        select(WorkerAttendance).where(
            WorkerAttendance.id == attendance_id,
            WorkerAttendance.organization_id == auth.organization.id,
            visible,
        )
    )
    if row is None:
        raise NotFoundError("Attendance record not found.")
    return _attendance_read(row, auth)
