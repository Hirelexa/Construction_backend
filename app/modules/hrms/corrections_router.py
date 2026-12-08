"""HTTP endpoints for HR's attendance-corrections queue."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import ModuleCaller, require_module_caller
from app.modules.hrms.audit import Audit
from app.modules.hrms.corrections_schemas import (
    CorrectionDecision,
    CorrectionRead,
    CorrectionStatus,
)
from app.modules.hrms.corrections_service import CorrectionService

router = APIRouter(
    prefix="/hrms/corrections",
    tags=["hrms-corrections"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)

NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}

# HR decides: the same people who verify muster rolls and manage the module.
Decider = Annotated[
    ModuleCaller,
    require_module_caller("hrms", "hrms:manage", "hrms:muster_verify", any_of=True),
]


def get_service(session: SessionDep) -> CorrectionService:
    return CorrectionService(session)


ServiceDep = Annotated[CorrectionService, Depends(get_service)]


@router.get("", response_model=Page[CorrectionRead])
async def list_corrections(
    caller: Decider,
    service: ServiceDep,
    page: PageQuery,
    correction_status: CorrectionStatus | None = None,
) -> Page[CorrectionRead]:
    items, total = await service.list(
        caller.organization_id, correction_status, page.limit, page.offset
    )
    return Page[CorrectionRead](items=items, total=total, limit=page.limit, offset=page.offset)


@router.post(
    "/{correction_id}/decision", response_model=CorrectionRead, responses={**NOT_FOUND, **CONFLICT}
)
async def decide_correction(
    correction_id: uuid.UUID,
    caller: Decider,
    session: SessionDep,
    service: ServiceDep,
    body: CorrectionDecision,
) -> CorrectionRead:
    return await service.decide(
        caller.organization_id,
        caller.account_id,
        caller.context.user.id,
        correction_id,
        body,
        Audit(session, caller),
    )
