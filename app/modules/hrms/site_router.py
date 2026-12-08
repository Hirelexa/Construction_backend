"""HTTP endpoints for daily worker attendance and generated muster rolls."""

import uuid
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import ModuleCaller, require_module_caller
from app.modules.hrms.audit import Audit
from app.modules.hrms.labour_safety_models import MusterRoll
from app.modules.hrms.scope import site_scope
from app.modules.hrms.site_models import MusterRollLine
from app.modules.hrms.site_schemas import (
    AssignmentCreate,
    AssignmentOptions,
    AssignmentRead,
    AttendanceBulk,
    AttendanceBulkResult,
    AttendanceCreate,
    AttendanceRead,
    AttendanceState,
    AttendanceUpdate,
    MusterGenerate,
    MusterLineRead,
    MusterRead,
    MusterReturn,
    MusterStatus,
)
from app.modules.hrms.site_service import SiteService, mask_attendance

router = APIRouter(
    prefix="/hrms/site",
    tags=["hrms-site"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)

NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}

Recorder = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:attendance_record")]
BulkRecorder = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:attendance_bulk")]
AttendanceReader = Annotated[
    ModuleCaller,
    require_module_caller(
        "hrms",
        "hrms:attendance_record",
        "hrms:attendance_audit",
        "hrms:muster_view",
        any_of=True,
    ),
]
MusterReader = Annotated[
    ModuleCaller,
    require_module_caller(
        "hrms",
        "hrms:muster_view",
        "hrms:muster_generate",
        "hrms:muster_verify",
        "hrms:muster_lock",
        any_of=True,
    ),
]
AssignmentManager = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:manage")]
MusterGenerator = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:muster_generate")]
MusterVerifier = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:muster_verify")]
MusterLocker = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:muster_lock")]


def get_service(session: SessionDep) -> SiteService:
    return SiteService(session)


ServiceDep = Annotated[SiteService, Depends(get_service)]


def _show_rates(caller: ModuleCaller) -> bool:
    return caller.can("hrms:wage_rate_view")


def _show_amounts(caller: ModuleCaller) -> bool:
    return any(caller.can(k) for k in ("hrms:wage_view", "hrms:wage_rate_view", "hrms:wage_manage"))


def _muster(
    row: MusterRoll, caller: ModuleCaller, lines: list[MusterRollLine] | None = None
) -> MusterRead:
    read = MusterRead.model_validate(row)
    if not _show_amounts(caller):
        read = read.model_copy(
            update={"regular_wages": None, "overtime_wages": None, "total_wage": None}
        )
    if lines is not None:
        rates, amounts = _show_rates(caller), _show_amounts(caller)
        out: list[MusterLineRead] = []
        for line in lines:
            item = MusterLineRead.model_validate(line)
            update: dict[str, Any] = {}
            if not rates:
                update |= {"daily_rate": None, "overtime_rate": None}
            if not amounts:
                update |= {"regular_amount": None, "overtime_amount": None, "total_amount": None}
            out.append(item.model_copy(update=update) if update else item)
        read = read.model_copy(update={"lines": out})
    return read


# ---- attendance ---------------------------------------------------------------------------------


@router.post(
    "/attendance",
    response_model=AttendanceRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
)
async def record_attendance(
    caller: Recorder, session: SessionDep, service: ServiceDep, body: AttendanceCreate
) -> AttendanceRead:
    scope = await site_scope(session, caller)
    row = await service.record_attendance(caller.organization_id, caller.account_id, body, scope)
    return mask_attendance(AttendanceRead.model_validate(row), show_rates=_show_rates(caller))


@router.post("/attendance/bulk", response_model=AttendanceBulkResult)
async def record_bulk(
    caller: BulkRecorder, session: SessionDep, service: ServiceDep, body: AttendanceBulk
) -> AttendanceBulkResult:
    scope = await site_scope(session, caller)
    return await service.record_bulk(
        caller.organization_id,
        caller.account_id,
        body.items,
        scope,
        show_rates=_show_rates(caller),
    )


@router.get("/attendance", response_model=Page[AttendanceRead])
async def list_attendance(
    caller: AttendanceReader,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    work_date: date | None = None,
    work_order_id: uuid.UUID | None = None,
    worker_id: uuid.UUID | None = None,
    state: AttendanceState | None = None,
) -> Page[AttendanceRead]:
    scope = await site_scope(session, caller)
    rows, total = await service.list_attendance(
        caller.organization_id,
        scope,
        work_date=work_date,
        work_order_id=work_order_id,
        worker_id=worker_id,
        state=state,
        limit=page.limit,
        offset=page.offset,
    )
    rates = _show_rates(caller)
    return Page[AttendanceRead](
        items=[mask_attendance(AttendanceRead.model_validate(r), show_rates=rates) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.patch(
    "/attendance/{attendance_id}",
    response_model=AttendanceRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def update_attendance(
    attendance_id: uuid.UUID,
    caller: Recorder,
    session: SessionDep,
    service: ServiceDep,
    body: AttendanceUpdate,
) -> AttendanceRead:
    scope = await site_scope(session, caller)
    row = await service.update_attendance(
        caller.organization_id,
        caller.account_id,
        attendance_id,
        body,
        scope,
        Audit(session, caller),
    )
    return mask_attendance(AttendanceRead.model_validate(row), show_rates=_show_rates(caller))


# ---- muster rolls -------------------------------------------------------------------------------


@router.post(
    "/muster-rolls/generate",
    response_model=MusterRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
)
async def generate_muster(
    caller: MusterGenerator, session: SessionDep, service: ServiceDep, body: MusterGenerate
) -> MusterRead:
    scope = await site_scope(session, caller)
    row = await service.generate_muster(
        caller.organization_id, caller.account_id, body, scope, Audit(session, caller)
    )
    lines = list(await service.muster_lines(caller.organization_id, row.id))
    return _muster(row, caller, lines)


@router.get("/muster-rolls", response_model=Page[MusterRead])
async def list_musters(
    caller: MusterReader,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    muster_status: MusterStatus | None = None,
    work_order_id: uuid.UUID | None = None,
    work_date: date | None = None,
) -> Page[MusterRead]:
    scope = await site_scope(session, caller)
    rows, total = await service.list_musters(
        caller.organization_id,
        scope,
        status=muster_status,
        work_order_id=work_order_id,
        work_date=work_date,
        limit=page.limit,
        offset=page.offset,
    )
    return Page[MusterRead](
        items=[_muster(r, caller) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/muster-rolls/{muster_id}", response_model=MusterRead, responses=NOT_FOUND)
async def get_muster(
    muster_id: uuid.UUID, caller: MusterReader, session: SessionDep, service: ServiceDep
) -> MusterRead:
    scope = await site_scope(session, caller)
    row = await service.get_muster(caller.organization_id, muster_id, scope)
    lines = list(await service.muster_lines(caller.organization_id, row.id))
    return _muster(row, caller, lines)


@router.post(
    "/muster-rolls/{muster_id}/submit",
    response_model=MusterRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def submit_muster(
    muster_id: uuid.UUID, caller: MusterGenerator, session: SessionDep, service: ServiceDep
) -> MusterRead:
    scope = await site_scope(session, caller)
    row = await service.submit_muster(
        caller.organization_id, caller.account_id, muster_id, scope, Audit(session, caller)
    )
    return _muster(row, caller)


@router.post(
    "/muster-rolls/{muster_id}/verify",
    response_model=MusterRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def verify_muster(
    muster_id: uuid.UUID, caller: MusterVerifier, session: SessionDep, service: ServiceDep
) -> MusterRead:
    scope = await site_scope(session, caller)
    row = await service.verify_muster(
        caller.organization_id, caller.account_id, muster_id, scope, Audit(session, caller)
    )
    return _muster(row, caller)


@router.post(
    "/muster-rolls/{muster_id}/return",
    response_model=MusterRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def return_muster(
    muster_id: uuid.UUID,
    caller: MusterVerifier,
    session: SessionDep,
    service: ServiceDep,
    body: MusterReturn,
) -> MusterRead:
    scope = await site_scope(session, caller)
    row = await service.return_muster(
        caller.organization_id, muster_id, body.reason, scope, Audit(session, caller)
    )
    return _muster(row, caller)


@router.post(
    "/muster-rolls/{muster_id}/lock",
    response_model=MusterRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def lock_muster(
    muster_id: uuid.UUID, caller: MusterLocker, session: SessionDep, service: ServiceDep
) -> MusterRead:
    scope = await site_scope(session, caller)
    row = await service.lock_muster(
        caller.organization_id, caller.account_id, muster_id, scope, Audit(session, caller)
    )
    return _muster(row, caller)


# ---- who works where ----------------------------------------------------------------------------
# HR assigns Site Managers to projects (and, optionally, one site); without an assignment they
# see and record nothing, because every site screen is scoped to it.


@router.get("/assignments", response_model=list[AssignmentRead])
async def list_assignments(caller: AssignmentManager, service: ServiceDep) -> list[AssignmentRead]:
    return await service.assignments(caller.organization_id)


@router.get("/assignment-options", response_model=AssignmentOptions)
async def assignment_options(caller: AssignmentManager, service: ServiceDep) -> AssignmentOptions:
    return await service.assignment_options(caller.organization_id)


@router.post(
    "/assignments",
    response_model=AssignmentRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
)
async def create_assignment(
    caller: AssignmentManager, session: SessionDep, service: ServiceDep, body: AssignmentCreate
) -> AssignmentRead:
    return await service.create_assignment(caller.organization_id, body, Audit(session, caller))


@router.post(
    "/assignments/{assignment_id}/revoke",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=NOT_FOUND,
)
async def revoke_assignment(
    assignment_id: uuid.UUID, caller: AssignmentManager, session: SessionDep, service: ServiceDep
) -> None:
    await service.revoke_assignment(caller.organization_id, assignment_id, Audit(session, caller))
