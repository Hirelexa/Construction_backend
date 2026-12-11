"""Contractor-scoped HRMS portal endpoints."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.api.deps import SessionDep
from app.core.errors import ConflictError, ErrorResponse, ForbiddenError, NotFoundError
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import CurrentAuth, require_module_permission
from app.modules.hrms.alerts import event_key, tell_hr
from app.modules.hrms.attendance import today
from app.modules.hrms.labour_safety_models import LabourContractor
from app.modules.hrms.site_models import AttendanceCorrectionRequest, WorkerAttendance
from app.modules.hrms.workforce_models import (
    ContractorUser,
    ContractorWorker,
    Trade,
    WorkerAllocation,
)

contractor_router = APIRouter(
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    }
)

ContractorAccess = require_module_permission("hrms", "hrms:worker_submit")


class ContractorDashboardRead(BaseModel):
    workers: int
    active_workers: int
    deployed_workers: int
    projects: int
    submitted_attendance: int


class ContractorTradeRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    skill_category: str | None


class ContractorProfileRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    trade: str
    contact_person: str | None
    phone: str | None
    status: str


class ContractorProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contractor_id: uuid.UUID
    contact_person: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None
    ) = None
    phone: Annotated[str, StringConstraints(strip_whitespace=True, max_length=20)] | None = None

    @model_validator(mode="after")
    def _has_changes(self) -> "ContractorProfileUpdate":
        if not ({"contact_person", "phone"} & self.model_fields_set):
            raise ValueError("Provide contact_person or phone to update.")
        return self


class ContractorWorkerCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contractor_id: uuid.UUID
    full_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)
    ]
    trade_id: uuid.UUID | None = None
    custom_trade_name: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
        | None
    ) = None
    skill_level: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30)
    ]
    mobile: Annotated[str, StringConstraints(strip_whitespace=True, max_length=20)] | None = None
    date_of_birth: date | None = None
    gender: Annotated[str, StringConstraints(strip_whitespace=True, max_length=30)] | None = None
    language: Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)] | None = None
    experience_years: (
        Annotated[Decimal, Field(ge=0, le=80, max_digits=4, decimal_places=1)] | None
    ) = None

    @model_validator(mode="after")
    def _trade_selection(self) -> "ContractorWorkerCreate":
        if (self.trade_id is None) == (self.custom_trade_name is None):
            raise ValueError("Select an existing trade or provide a custom trade, not both.")
        return self


class ContractorWorkerUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    full_name: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
        | None
    ) = None
    trade_id: uuid.UUID | None = None
    custom_trade_name: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
        | None
    ) = None
    skill_level: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30)] | None
    ) = None
    mobile: Annotated[str, StringConstraints(strip_whitespace=True, max_length=20)] | None = None
    date_of_birth: date | None = None
    gender: Annotated[str, StringConstraints(strip_whitespace=True, max_length=30)] | None = None
    language: Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)] | None = None
    experience_years: (
        Annotated[Decimal, Field(ge=0, le=80, max_digits=4, decimal_places=1)] | None
    ) = None

    @model_validator(mode="after")
    def _has_changes(self) -> "ContractorWorkerUpdate":
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update.")
        if self.trade_id is not None and self.custom_trade_name is not None:
            raise ValueError("Choose an existing trade or a custom trade, not both.")
        if (
            "trade_id" in self.model_fields_set
            and self.trade_id is None
            and not self.custom_trade_name
        ):
            raise ValueError("Provide a custom trade name when no trade is selected.")
        if (
            "custom_trade_name" in self.model_fields_set
            and self.custom_trade_name is None
            and self.trade_id is None
        ):
            raise ValueError("A worker must have an existing or custom trade.")
        for field in ("full_name",):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null.")
        return self


class ContractorWorkerRead(BaseModel):
    id: uuid.UUID
    worker_code: str
    contractor_id: uuid.UUID
    full_name: str
    mobile: str | None
    trade_id: uuid.UUID | None
    trade_name: str
    skill_level: str | None
    experience_years: float | None
    status: str
    created_at: datetime


class ContractorAttendanceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    attendance_code: str
    work_date: date
    project_id: uuid.UUID
    work_site_id: uuid.UUID
    contractor_id: uuid.UUID
    worker_id: uuid.UUID
    status: str
    regular_hours: Decimal
    overtime_hours: Decimal
    source: str
    state: str


class ContractorDisputeCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_attendance_id: uuid.UUID
    proposed_changes: dict[str, datetime] = Field(min_length=1, max_length=2)
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    evidence_key: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None
    ) = None

    @model_validator(mode="after")
    def _changes_are_timezone_aware(self) -> "ContractorDisputeCreate":
        if any(
            key not in {"check_in_at", "check_out_at"}
            or value.tzinfo is None
            or value.utcoffset() is None
            for key, value in self.proposed_changes.items()
        ):
            raise ValueError("Provide timezone-aware check-in or check-out timestamps.")
        return self


class ContractorDisputeRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    target_attendance_id: uuid.UUID | None
    proposed_changes: dict[str, object]
    reason: str
    evidence_key: str | None
    status: str
    created_at: datetime


async def _linked_contractors(session: SessionDep, auth: CurrentAuth) -> list[uuid.UUID]:
    if auth.account is None:
        raise ForbiddenError("A linked contractor account is required.")
    rows = await session.scalars(
        select(ContractorUser.contractor_id).where(
            ContractorUser.organization_id == auth.organization.id,
            ContractorUser.account_id == auth.account.id,
            ContractorUser.status == "active",
        )
    )
    contractor_ids = list(rows)
    if not contractor_ids:
        raise ForbiddenError("This login is not linked to an active contractor.")
    return contractor_ids


@contractor_router.get(
    "/contractor/dashboard",
    response_model=ContractorDashboardRead,
    dependencies=[ContractorAccess],
)
async def contractor_dashboard(session: SessionDep, auth: CurrentAuth) -> ContractorDashboardRead:
    contractor_ids = await _linked_contractors(session, auth)
    worker_filter = (
        ContractorWorker.organization_id == auth.organization.id,
        ContractorWorker.contractor_id.in_(contractor_ids),
    )
    workers = await session.scalar(
        select(func.count()).select_from(ContractorWorker).where(*worker_filter)
    )
    active_workers = await session.scalar(
        select(func.count())
        .select_from(ContractorWorker)
        .where(*worker_filter, ContractorWorker.status == "active")
    )
    active_worker_ids = select(ContractorWorker.id).where(
        *worker_filter, ContractorWorker.status == "active"
    )
    on_date = today()
    allocations = select(WorkerAllocation).where(
        WorkerAllocation.organization_id == auth.organization.id,
        WorkerAllocation.worker_id.in_(active_worker_ids),
        WorkerAllocation.status == "active",
        WorkerAllocation.start_date <= on_date,
        (WorkerAllocation.end_date.is_(None)) | (WorkerAllocation.end_date >= on_date),
    )
    deployed_workers = await session.scalar(
        select(func.count(func.distinct(WorkerAllocation.worker_id))).where(
            WorkerAllocation.id.in_(select(allocations.subquery().c.id))
        )
    )
    project_count = await session.scalar(
        select(func.count(func.distinct(WorkerAllocation.project_id))).where(
            WorkerAllocation.id.in_(select(allocations.subquery().c.id))
        )
    )
    submitted_attendance = await session.scalar(
        select(func.count())
        .select_from(WorkerAttendance)
        .where(
            WorkerAttendance.organization_id == auth.organization.id,
            WorkerAttendance.contractor_id.in_(contractor_ids),
            WorkerAttendance.state == "submitted",
        )
    )
    return ContractorDashboardRead(
        workers=workers or 0,
        active_workers=active_workers or 0,
        deployed_workers=deployed_workers or 0,
        projects=project_count or 0,
        submitted_attendance=submitted_attendance or 0,
    )


@contractor_router.get(
    "/contractor/profile",
    response_model=list[ContractorProfileRead],
    dependencies=[ContractorAccess],
)
async def contractor_profiles(
    session: SessionDep, auth: CurrentAuth
) -> list[ContractorProfileRead]:
    contractor_ids = await _linked_contractors(session, auth)
    rows = await session.scalars(
        select(LabourContractor)
        .where(
            LabourContractor.organization_id == auth.organization.id,
            LabourContractor.id.in_(contractor_ids),
        )
        .order_by(LabourContractor.name)
    )
    return [ContractorProfileRead.model_validate(row) for row in rows]


@contractor_router.get(
    "/contractor/trades",
    response_model=list[ContractorTradeRead],
    dependencies=[ContractorAccess],
)
async def contractor_trades(session: SessionDep, auth: CurrentAuth) -> list[ContractorTradeRead]:
    await _linked_contractors(session, auth)
    rows = await session.scalars(
        select(Trade)
        .where(
            Trade.organization_id == auth.organization.id,
            Trade.status == "active",
        )
        .order_by(Trade.name, Trade.id)
    )
    return [ContractorTradeRead.model_validate(row) for row in rows]


@contractor_router.patch(
    "/contractor/profile",
    response_model=ContractorProfileRead,
    dependencies=[ContractorAccess],
)
async def update_contractor_profile(
    data: ContractorProfileUpdate, session: SessionDep, auth: CurrentAuth
) -> ContractorProfileRead:
    contractor_ids = await _linked_contractors(session, auth)
    row = await session.scalar(
        select(LabourContractor).where(
            LabourContractor.organization_id == auth.organization.id,
            LabourContractor.id == data.contractor_id,
            LabourContractor.id.in_(contractor_ids),
        )
    )
    if row is None:
        raise NotFoundError("Contractor profile not found.")
    for field, value in data.model_dump(exclude_unset=True, exclude={"contractor_id"}).items():
        setattr(row, field, value)
    await session.commit()
    await session.refresh(row)
    return ContractorProfileRead.model_validate(row)


@contractor_router.get(
    "/contractor/workers",
    response_model=Page[ContractorWorkerRead],
    dependencies=[ContractorAccess],
)
async def contractor_workers(
    page: PageQuery,
    session: SessionDep,
    auth: CurrentAuth,
    contractor_id: uuid.UUID | None = None,
) -> Page[ContractorWorkerRead]:
    contractor_ids = await _linked_contractors(session, auth)
    if contractor_id is not None and contractor_id not in contractor_ids:
        raise NotFoundError("Contractor not found.")
    filters = [
        ContractorWorker.organization_id == auth.organization.id,
        ContractorWorker.contractor_id.in_([contractor_id] if contractor_id else contractor_ids),
    ]
    total = await session.scalar(select(func.count()).select_from(ContractorWorker).where(*filters))
    rows = await session.execute(
        select(ContractorWorker, Trade.name)
        .outerjoin(
            Trade,
            (Trade.id == ContractorWorker.trade_id)
            & (Trade.organization_id == ContractorWorker.organization_id),
        )
        .where(*filters)
        .order_by(ContractorWorker.full_name, ContractorWorker.id)
        .limit(page.limit)
        .offset(page.offset)
    )
    items = [
        ContractorWorkerRead(
            id=worker.id,
            worker_code=worker.worker_code,
            contractor_id=worker.contractor_id,
            full_name=worker.full_name,
            mobile=worker.mobile,
            trade_id=worker.trade_id,
            trade_name=worker.custom_trade_name or trade_name or "—",
            skill_level=worker.skill_level,
            experience_years=worker.experience_years,
            status=worker.status,
            created_at=worker.created_at,
        )
        for worker, trade_name in rows
    ]
    return Page(items=items, total=total or 0, limit=page.limit, offset=page.offset)


@contractor_router.post(
    "/contractor/workers",
    response_model=ContractorWorkerRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[ContractorAccess],
    responses={409: {"model": ErrorResponse}},
)
async def register_contractor_worker(
    data: ContractorWorkerCreate, session: SessionDep, auth: CurrentAuth
) -> ContractorWorkerRead:
    contractor_ids = await _linked_contractors(session, auth)
    if data.contractor_id not in contractor_ids:
        raise NotFoundError("Contractor not found.")
    contractor = await session.scalar(
        select(LabourContractor).where(
            LabourContractor.id == data.contractor_id,
            LabourContractor.organization_id == auth.organization.id,
            LabourContractor.status == "active",
        )
    )
    if contractor is None:
        raise NotFoundError("Active contractor not found.")
    trade = None
    if data.trade_id is not None:
        trade = await session.scalar(
            select(Trade).where(
                Trade.id == data.trade_id,
                Trade.organization_id == auth.organization.id,
                Trade.status == "active",
            )
        )
        if trade is None:
            raise NotFoundError("Active trade not found.")
    row = ContractorWorker(
        organization_id=auth.organization.id,
        contractor_id=data.contractor_id,
        worker_code=f"CW-{uuid.uuid4().hex[:12].upper()}",
        full_name=data.full_name,
        trade_id=trade.id if trade is not None else None,
        custom_trade_name=data.custom_trade_name,
        skill_level=data.skill_level,
        mobile=data.mobile,
        date_of_birth=data.date_of_birth,
        gender=data.gender,
        language=data.language,
        experience_years=data.experience_years,
        status="pending_verification",
        submitted_by_account=auth.account.id if auth.account is not None else None,
    )
    session.add(row)
    trade_name = row.custom_trade_name or (trade.name if trade is not None else "Custom trade")
    await tell_hr(
        session,
        auth.organization.id,
        "hrms:worker_verify",
        kind="worker_submitted",
        title="Worker awaiting HR verification",
        body=f"{row.worker_code}: {row.full_name} ({trade_name})",
        link="/hrms/workforce",
        key=event_key("worker-submitted", row.id),
        actor=auth.user.id,
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("Worker registration conflicts with an existing worker.") from exc
    await session.refresh(row)
    return ContractorWorkerRead(
        id=row.id,
        worker_code=row.worker_code,
        contractor_id=row.contractor_id,
        full_name=row.full_name,
        mobile=row.mobile,
        trade_id=row.trade_id,
        trade_name=data.custom_trade_name or (trade.name if trade is not None else "—"),
        skill_level=row.skill_level,
        experience_years=row.experience_years,
        status=row.status,
        created_at=row.created_at,
    )


@contractor_router.patch(
    "/contractor/workers/{worker_id}",
    response_model=ContractorWorkerRead,
    dependencies=[ContractorAccess],
    responses={**{404: {"model": ErrorResponse}}, 409: {"model": ErrorResponse}},
)
async def update_contractor_worker(
    worker_id: uuid.UUID,
    data: ContractorWorkerUpdate,
    session: SessionDep,
    auth: CurrentAuth,
) -> ContractorWorkerRead:
    contractor_ids = await _linked_contractors(session, auth)
    row = await session.scalar(
        select(ContractorWorker).where(
            ContractorWorker.id == worker_id,
            ContractorWorker.organization_id == auth.organization.id,
            ContractorWorker.contractor_id.in_(contractor_ids),
        )
    )
    if row is None:
        raise NotFoundError("Worker not found.")
    if row.status != "pending_verification":
        raise ConflictError("Only workers pending verification can be edited.")
    changes = data.model_dump(exclude_unset=True)
    trade_name = None
    if changes.get("custom_trade_name") is not None:
        row.trade_id = None
        row.custom_trade_name = " ".join(changes["custom_trade_name"].split())
        changes.pop("trade_id", None)
        changes.pop("custom_trade_name")
    elif "trade_id" in changes:
        trade_id = changes.pop("trade_id")
        trade = await session.scalar(
            select(Trade).where(
                Trade.id == trade_id,
                Trade.organization_id == auth.organization.id,
                Trade.status == "active",
            )
        )
        if trade is None:
            raise NotFoundError("Active trade not found.")
        row.trade_id = trade.id
        row.custom_trade_name = None
        trade_name = trade.name
        changes.pop("custom_trade_name", None)
    for field, value in changes.items():
        setattr(row, field, value)
    await session.commit()
    await session.refresh(row)
    if trade_name is None and row.custom_trade_name is not None:
        trade_name = row.custom_trade_name
    if trade_name is None:
        trade_name = await session.scalar(
            select(Trade.name).where(
                Trade.id == row.trade_id,
                Trade.organization_id == auth.organization.id,
            )
        )
    if trade_name is None:
        raise NotFoundError("Worker trade not found.")
    return ContractorWorkerRead(
        id=row.id,
        worker_code=row.worker_code,
        contractor_id=row.contractor_id,
        full_name=row.full_name,
        mobile=row.mobile,
        trade_id=row.trade_id,
        trade_name=trade_name,
        skill_level=row.skill_level,
        experience_years=row.experience_years,
        status=row.status,
        created_at=row.created_at,
    )


@contractor_router.get(
    "/contractor/attendance",
    response_model=Page[ContractorAttendanceRead],
    dependencies=[ContractorAccess],
)
async def contractor_attendance(
    page: PageQuery, session: SessionDep, auth: CurrentAuth
) -> Page[ContractorAttendanceRead]:
    contractor_ids = await _linked_contractors(session, auth)
    filters = [
        WorkerAttendance.organization_id == auth.organization.id,
        WorkerAttendance.contractor_id.in_(contractor_ids),
        WorkerAttendance.state.in_(("submitted", "hr_verified", "locked")),
    ]
    total = await session.scalar(select(func.count()).select_from(WorkerAttendance).where(*filters))
    rows = await session.scalars(
        select(WorkerAttendance)
        .where(*filters)
        .order_by(WorkerAttendance.work_date.desc(), WorkerAttendance.id)
        .limit(page.limit)
        .offset(page.offset)
    )
    return Page(
        items=[ContractorAttendanceRead.model_validate(row) for row in rows],
        total=total or 0,
        limit=page.limit,
        offset=page.offset,
    )


@contractor_router.get(
    "/contractor/disputes",
    response_model=Page[ContractorDisputeRead],
    dependencies=[ContractorAccess],
)
async def contractor_disputes(
    page: PageQuery, session: SessionDep, auth: CurrentAuth
) -> Page[ContractorDisputeRead]:
    contractor_ids = await _linked_contractors(session, auth)
    filters = [
        AttendanceCorrectionRequest.organization_id == auth.organization.id,
        AttendanceCorrectionRequest.raised_by == auth.user.id,
        AttendanceCorrectionRequest.raised_as == "contractor_dispute",
    ]
    total = await session.scalar(
        select(func.count())
        .select_from(AttendanceCorrectionRequest)
        .join(
            WorkerAttendance,
            (WorkerAttendance.id == AttendanceCorrectionRequest.target_attendance_id)
            & (WorkerAttendance.organization_id == AttendanceCorrectionRequest.organization_id),
        )
        .where(
            *filters,
            WorkerAttendance.contractor_id.in_(contractor_ids),
        )
    )
    rows = await session.scalars(
        select(AttendanceCorrectionRequest)
        .join(
            WorkerAttendance,
            (WorkerAttendance.id == AttendanceCorrectionRequest.target_attendance_id)
            & (WorkerAttendance.organization_id == AttendanceCorrectionRequest.organization_id),
        )
        .where(
            *filters,
            WorkerAttendance.contractor_id.in_(contractor_ids),
        )
        .order_by(AttendanceCorrectionRequest.created_at.desc())
        .limit(page.limit)
        .offset(page.offset)
    )
    return Page(
        items=[ContractorDisputeRead.model_validate(row) for row in rows],
        total=total or 0,
        limit=page.limit,
        offset=page.offset,
    )


@contractor_router.post(
    "/contractor/disputes",
    response_model=ContractorDisputeRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[ContractorAccess],
)
async def raise_contractor_dispute(
    data: ContractorDisputeCreate, session: SessionDep, auth: CurrentAuth
) -> ContractorDisputeRead:
    contractor_ids = await _linked_contractors(session, auth)
    attendance = await session.scalar(
        select(WorkerAttendance).where(
            WorkerAttendance.id == data.target_attendance_id,
            WorkerAttendance.organization_id == auth.organization.id,
            WorkerAttendance.contractor_id.in_(contractor_ids),
            WorkerAttendance.state.in_(("submitted", "hr_verified", "locked")),
        )
    )
    if attendance is None:
        raise NotFoundError("Submitted attendance record not found.")
    pending = await session.scalar(
        select(AttendanceCorrectionRequest.id).where(
            AttendanceCorrectionRequest.organization_id == auth.organization.id,
            AttendanceCorrectionRequest.target_attendance_id == attendance.id,
            AttendanceCorrectionRequest.raised_as == "contractor_dispute",
            AttendanceCorrectionRequest.status == "pending",
        )
    )
    if pending is not None:
        raise ConflictError("A dispute is already pending for this attendance record.")
    row = AttendanceCorrectionRequest(
        organization_id=auth.organization.id,
        target_attendance_id=attendance.id,
        raised_by=auth.user.id,
        raised_as="contractor_dispute",
        proposed_changes={key: value.isoformat() for key, value in data.proposed_changes.items()},
        reason=data.reason,
        evidence_key=data.evidence_key,
    )
    session.add(row)
    await session.flush()
    await tell_hr(
        session,
        auth.organization.id,
        "hrms:muster_verify",
        kind="correction_requested",
        title="Contractor raised an attendance dispute",
        body=data.reason,
        link="/hrms/attendance",
        key=event_key("dispute", row.id),
        project_id=attendance.project_id,
        actor=auth.user.id,
    )
    await session.commit()
    await session.refresh(row)
    return ContractorDisputeRead.model_validate(row)
