"""HTTP endpoints for the contractor workspace and for the people who decide its requests.

Contractor logins see only the firms they are linked to (``contractor_scope``). Worker registration,
documents, invoices and payments already live in the workforce and billing routers; this adds the
rest of the contractor's day: work orders and deployments, safety talks, contacts, muster rolls,
wage registers, billable muster rolls and worker replacement requests.
"""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import ModuleCaller, require_module_caller
from app.modules.hrms.audit import Audit
from app.modules.hrms.contractor_workspace_schemas import (
    BillableMuster,
    ContactsRead,
    ContractorMuster,
    ContractorWageRegister,
    DeploymentView,
    ReplacementCreate,
    ReplacementDecision,
    ReplacementRead,
    ReplacementStatus,
    SafetyTalkView,
    WorkOrderView,
    WorkspaceSummary,
)
from app.modules.hrms.contractor_workspace_service import (
    ContractorWorkspaceService,
    require_contractors,
)
from app.modules.hrms.scope import contractor_scope, site_scope
from app.modules.hrms.site_schemas import MusterLineRead, MusterStatus

router = APIRouter(
    prefix="/hrms",
    tags=["hrms-contractor"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)

NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}

ContractorCaller = Annotated[
    ModuleCaller,
    require_module_caller("hrms", "hrms:worker_submit", "hrms:invoice_submit", any_of=True),
]
WorkerSubmitter = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:worker_submit")]
InvoiceSubmitter = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:invoice_submit")]
MusterViewer = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:muster_view")]
WageViewer = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:wage_view")]
# Who may see replacement requests: HR and the site managers on the project. HR decides.
ReplacementReader = Annotated[
    ModuleCaller,
    require_module_caller("hrms", "hrms:worker_verify", "hrms:allocation_manage", any_of=True),
]
ReplacementDecider = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:worker_verify")]


def get_service(session: SessionDep) -> ContractorWorkspaceService:
    return ContractorWorkspaceService(session)


ServiceDep = Annotated[ContractorWorkspaceService, Depends(get_service)]


async def _mine(session: SessionDep, caller: ModuleCaller) -> set[uuid.UUID]:
    return require_contractors(await contractor_scope(session, caller))


# ---- the contractor's own pages ------------------------------------------------------------------


@router.get("/contractor/summary", response_model=WorkspaceSummary)
async def summary(
    caller: ContractorCaller, session: SessionDep, service: ServiceDep
) -> WorkspaceSummary:
    return await service.summary(
        caller.organization_id, caller.account_id, await _mine(session, caller)
    )


@router.get("/contractor/work-orders", response_model=list[WorkOrderView])
async def work_orders(
    caller: ContractorCaller,
    session: SessionDep,
    service: ServiceDep,
    order_status: str | None = None,
) -> list[WorkOrderView]:
    return await service.work_orders(
        caller.organization_id, await _mine(session, caller), order_status
    )


@router.get("/contractor/deployments", response_model=list[DeploymentView])
async def deployments(
    caller: ContractorCaller,
    session: SessionDep,
    service: ServiceDep,
    current: bool = True,
) -> list[DeploymentView]:
    return await service.deployments(
        caller.organization_id, await _mine(session, caller), current_only=current
    )


@router.get("/contractor/safety-talks", response_model=Page[SafetyTalkView])
async def safety_talks(
    caller: ContractorCaller, session: SessionDep, service: ServiceDep, page: PageQuery
) -> Page[SafetyTalkView]:
    items, total = await service.safety_talks(
        caller.organization_id, await _mine(session, caller), page.limit, page.offset
    )
    return Page[SafetyTalkView](items=items, total=total, limit=page.limit, offset=page.offset)


@router.get("/contractor/contacts", response_model=ContactsRead)
async def contacts(
    caller: ContractorCaller, session: SessionDep, service: ServiceDep
) -> ContactsRead:
    return await service.contacts(caller.organization_id, await _mine(session, caller))


# ---- muster rolls -------------------------------------------------------------------------------


def _mask_muster(read: ContractorMuster, caller: ModuleCaller) -> ContractorMuster:
    if caller.can("hrms:wage_view"):
        return read
    return read.model_copy(
        update={"regular_wages": None, "overtime_wages": None, "total_wage": None}
    )


@router.get("/contractor/musters", response_model=Page[ContractorMuster])
async def list_musters(
    caller: MusterViewer,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    muster_status: MusterStatus | None = None,
    work_order_id: uuid.UUID | None = None,
) -> Page[ContractorMuster]:
    items, total = await service.list_musters(
        caller.organization_id,
        await _mine(session, caller),
        status=muster_status,
        work_order_id=work_order_id,
        limit=page.limit,
        offset=page.offset,
    )
    return Page[ContractorMuster](
        items=[_mask_muster(i, caller) for i in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/contractor/musters/{muster_id}", response_model=ContractorMuster, responses=NOT_FOUND)
async def get_muster(
    muster_id: uuid.UUID, caller: MusterViewer, session: SessionDep, service: ServiceDep
) -> ContractorMuster:
    read, lines = await service.get_muster(
        caller.organization_id, await _mine(session, caller), muster_id
    )
    amounts, rates = caller.can("hrms:wage_view"), caller.can("hrms:wage_rate_view")
    out: list[MusterLineRead] = []
    for line in lines:
        item = MusterLineRead.model_validate(line)
        update: dict[str, Any] = {}
        if not rates:
            update |= {"daily_rate": None, "overtime_rate": None}
        if not amounts:
            update |= {"regular_amount": None, "overtime_amount": None, "total_amount": None}
        out.append(item.model_copy(update=update) if update else item)
    return _mask_muster(read.model_copy(update={"lines": out}), caller)


@router.get("/contractor/billable-musters", response_model=list[BillableMuster])
async def billable_musters(
    caller: InvoiceSubmitter, session: SessionDep, service: ServiceDep
) -> list[BillableMuster]:
    return await service.billable_musters(caller.organization_id, await _mine(session, caller))


# ---- wage registers -----------------------------------------------------------------------------


@router.get("/contractor/wage-registers", response_model=Page[ContractorWageRegister])
async def wage_registers(
    caller: WageViewer, session: SessionDep, service: ServiceDep, page: PageQuery
) -> Page[ContractorWageRegister]:
    items, total = await service.wage_registers(
        caller.organization_id, await _mine(session, caller), page.limit, page.offset
    )
    return Page[ContractorWageRegister](
        items=items, total=total, limit=page.limit, offset=page.offset
    )


@router.get(
    "/contractor/wage-registers/{register_id}",
    response_model=ContractorWageRegister,
    responses=NOT_FOUND,
)
async def wage_register(
    register_id: uuid.UUID, caller: WageViewer, session: SessionDep, service: ServiceDep
) -> ContractorWageRegister:
    return await service.wage_register(
        caller.organization_id,
        await _mine(session, caller),
        register_id,
        show_rates=caller.can("hrms:wage_rate_view"),
    )


# ---- worker replacements: the contractor's side -------------------------------------------------


@router.post(
    "/contractor/replacements",
    response_model=ReplacementRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
)
async def request_replacement(
    caller: WorkerSubmitter, session: SessionDep, service: ServiceDep, body: ReplacementCreate
) -> ReplacementRead:
    return await service.request_replacement(
        caller.organization_id,
        caller.account_id,
        await _mine(session, caller),
        body,
        Audit(session, caller),
    )


@router.get("/contractor/replacements", response_model=Page[ReplacementRead])
async def my_replacements(
    caller: WorkerSubmitter,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    replacement_status: ReplacementStatus | None = None,
) -> Page[ReplacementRead]:
    items, total = await service.list_replacements(
        caller.organization_id,
        contractors=await _mine(session, caller),
        projects=None,
        status=replacement_status,
        limit=page.limit,
        offset=page.offset,
    )
    return Page[ReplacementRead](items=items, total=total, limit=page.limit, offset=page.offset)


@router.post(
    "/contractor/replacements/{replacement_id}/cancel",
    response_model=ReplacementRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def cancel_replacement(
    replacement_id: uuid.UUID, caller: WorkerSubmitter, session: SessionDep, service: ServiceDep
) -> ReplacementRead:
    return await service.cancel_replacement(
        caller.organization_id, await _mine(session, caller), replacement_id, Audit(session, caller)
    )


# ---- worker replacements: HR decides, site managers can see -------------------------------------


@router.get("/workforce/replacements", response_model=Page[ReplacementRead])
async def list_replacements(
    caller: ReplacementReader,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    replacement_status: ReplacementStatus | None = None,
) -> Page[ReplacementRead]:
    # HR sees every request; a site manager only those on their projects.
    projects = (
        None
        if caller.can("hrms:worker_verify")
        else (await site_scope(session, caller)).project_ids()
    )
    items, total = await service.list_replacements(
        caller.organization_id,
        contractors=None,
        projects=projects,
        status=replacement_status,
        limit=page.limit,
        offset=page.offset,
    )
    return Page[ReplacementRead](items=items, total=total, limit=page.limit, offset=page.offset)


@router.post(
    "/workforce/replacements/{replacement_id}/decision",
    response_model=ReplacementRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def decide_replacement(
    replacement_id: uuid.UUID,
    caller: ReplacementDecider,
    session: SessionDep,
    service: ServiceDep,
    body: ReplacementDecision,
) -> ReplacementRead:
    return await service.decide_replacement(
        caller.organization_id, caller.account_id, replacement_id, body, Audit(session, caller)
    )
