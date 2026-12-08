"""HTTP endpoints for wage registers, contractor invoices, payments and labour cost."""

import uuid
from datetime import date
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import ModuleCaller, require_module_caller
from app.modules.hrms.audit import Audit
from app.modules.hrms.billing_schemas import (
    InvoiceCreate,
    InvoiceDecision,
    InvoiceRead,
    InvoiceReject,
    InvoiceStatus,
    LabourCostPage,
    LabourCostRead,
    PaymentCreate,
    PaymentRead,
    Reconciliation,
    RegisterStatus,
    WageLineRead,
    WageLineUpdate,
    WageRegisterCreate,
    WageRegisterRead,
)
from app.modules.hrms.billing_service import BillingService
from app.modules.hrms.scope import SiteScope, contractor_scope, site_scope

router = APIRouter(
    prefix="/hrms",
    tags=["hrms-billing"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)

EMPTY_TOTALS = (0, Decimal(0), Decimal(0), Decimal(0), Decimal(0))
NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}

WageManager = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:wage_manage")]
InvoiceSubmitter = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:invoice_submit")]
InvoiceReader = Annotated[
    ModuleCaller,
    require_module_caller(
        "hrms",
        "hrms:invoice_submit",
        "hrms:invoice_verify_manpower",
        "hrms:invoice_verify_records",
        "hrms:payment_track",
        "hrms:payment_coordinate",
        "hrms:wage_manage",
        any_of=True,
    ),
]
ManpowerVerifier = Annotated[
    ModuleCaller, require_module_caller("hrms", "hrms:invoice_verify_manpower")
]
RecordsVerifier = Annotated[
    ModuleCaller, require_module_caller("hrms", "hrms:invoice_verify_records")
]
AnyVerifier = Annotated[
    ModuleCaller,
    require_module_caller(
        "hrms", "hrms:invoice_verify_manpower", "hrms:invoice_verify_records", any_of=True
    ),
]
PaymentWriter = Annotated[ModuleCaller, require_module_caller("hrms", "hrms:payment_coordinate")]
PaymentReader = Annotated[
    ModuleCaller,
    require_module_caller("hrms", "hrms:payment_track", "hrms:payment_coordinate", any_of=True),
]
CostReader = Annotated[
    ModuleCaller,
    require_module_caller(
        "hrms", "hrms:wage_view", "hrms:wage_rate_view", "hrms:wage_manage", any_of=True
    ),
]


async def _scopes(
    session: SessionDep, caller: ModuleCaller
) -> tuple[set[uuid.UUID] | None, SiteScope]:
    """A contractor user is limited to their contractors; anyone else by project assignment."""
    contractors = await contractor_scope(session, caller)
    if contractors is not None:
        return contractors, SiteScope(None)
    return None, await site_scope(session, caller)


def get_service(session: SessionDep) -> BillingService:
    return BillingService(session)


ServiceDep = Annotated[BillingService, Depends(get_service)]


# ---- wage registers -----------------------------------------------------------------------------


async def _register_read(
    service: BillingService, org: uuid.UUID, register: Any, *, with_lines: bool
) -> WageRegisterRead:
    totals = await service.repo.register_totals(org, [register.id])
    count, gross, overtime, deductions, net = totals.get(register.id, EMPTY_TOTALS)
    read = WageRegisterRead.model_validate(register).model_copy(
        update={
            "worker_count": count,
            "gross_wages": gross,
            "overtime_amount": overtime,
            "lawful_deductions": deductions,
            "net_wages": net,
        }
    )
    if with_lines:
        lines = [
            WageLineRead.model_validate(line).model_copy(
                update={"worker_code": worker.worker_code, "worker_name": worker.full_name}
            )
            for line, worker in await service.repo.register_lines(org, register.id)
        ]
        read = read.model_copy(update={"lines": lines})
    return read


@router.post(
    "/wage-registers",
    response_model=WageRegisterRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
)
async def create_wage_register(
    caller: WageManager, session: SessionDep, service: ServiceDep, body: WageRegisterCreate
) -> WageRegisterRead:
    row = await service.create_register(caller.organization_id, body, Audit(session, caller))
    return await _register_read(service, caller.organization_id, row, with_lines=True)


@router.get("/wage-registers", response_model=Page[WageRegisterRead])
async def list_wage_registers(
    caller: WageManager,
    service: ServiceDep,
    page: PageQuery,
    contractor_id: uuid.UUID | None = None,
    register_status: RegisterStatus | None = None,
) -> Page[WageRegisterRead]:
    rows, total = await service.list_registers(
        caller.organization_id,
        contractor_id=contractor_id,
        status=register_status,
        limit=page.limit,
        offset=page.offset,
    )
    totals = await service.repo.register_totals(caller.organization_id, [r.id for r in rows])
    items = []
    for row in rows:
        count, gross, overtime, deductions, net = totals.get(row.id, EMPTY_TOTALS)
        items.append(
            WageRegisterRead.model_validate(row).model_copy(
                update={
                    "worker_count": count,
                    "gross_wages": gross,
                    "overtime_amount": overtime,
                    "lawful_deductions": deductions,
                    "net_wages": net,
                }
            )
        )
    return Page[WageRegisterRead](items=items, total=total, limit=page.limit, offset=page.offset)


@router.get("/wage-registers/{register_id}", response_model=WageRegisterRead, responses=NOT_FOUND)
async def get_wage_register(
    register_id: uuid.UUID, caller: WageManager, service: ServiceDep
) -> WageRegisterRead:
    row = await service.get_register(caller.organization_id, register_id)
    return await _register_read(service, caller.organization_id, row, with_lines=True)


@router.patch(
    "/wage-registers/{register_id}/lines/{line_id}",
    response_model=WageRegisterRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def update_wage_line(
    register_id: uuid.UUID,
    line_id: uuid.UUID,
    caller: WageManager,
    session: SessionDep,
    service: ServiceDep,
    body: WageLineUpdate,
) -> WageRegisterRead:
    await service.update_line(
        caller.organization_id,
        register_id,
        line_id,
        body.lawful_deductions,
        body.reason,
        Audit(session, caller),
    )
    row = await service.get_register(caller.organization_id, register_id)
    return await _register_read(service, caller.organization_id, row, with_lines=True)


@router.post(
    "/wage-registers/{register_id}/approve",
    response_model=WageRegisterRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def approve_wage_register(
    register_id: uuid.UUID, caller: WageManager, session: SessionDep, service: ServiceDep
) -> WageRegisterRead:
    row = await service.approve_register(
        caller.organization_id, register_id, caller.account_id, Audit(session, caller)
    )
    return await _register_read(service, caller.organization_id, row, with_lines=True)


# ---- invoices -----------------------------------------------------------------------------------


async def _invoice_reads(service: BillingService, org: uuid.UUID, rows: Any) -> list[InvoiceRead]:
    rolls, paid = await service.invoice_extras(org, rows)
    out = []
    for row in rows:
        read = InvoiceRead.model_validate(row)
        done = paid.get(row.id, Decimal(0))
        out.append(
            read.model_copy(
                update={
                    "muster_roll_ids": rolls.get(row.id, []),
                    "paid_amount": done,
                    "balance": row.net_amount - done,
                }
            )
        )
    return out


@router.post(
    "/invoices",
    response_model=InvoiceRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
)
async def submit_invoice(
    caller: InvoiceSubmitter, session: SessionDep, service: ServiceDep, body: InvoiceCreate
) -> InvoiceRead:
    contractors = await contractor_scope(session, caller)
    row = await service.create_invoice(
        caller.organization_id, caller.account_id, body, contractors, Audit(session, caller)
    )
    return (await _invoice_reads(service, caller.organization_id, [row]))[0]


@router.get("/invoices", response_model=Page[InvoiceRead])
async def list_invoices(
    caller: InvoiceReader,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    invoice_status: InvoiceStatus | None = None,
) -> Page[InvoiceRead]:
    contractors, site = await _scopes(session, caller)
    rows, total = await service.list_invoices(
        caller.organization_id,
        contractors=contractors,
        site=site,
        status=invoice_status,
        limit=page.limit,
        offset=page.offset,
    )
    items = await _invoice_reads(service, caller.organization_id, rows)
    return Page[InvoiceRead](items=items, total=total, limit=page.limit, offset=page.offset)


@router.get("/invoices/{invoice_id}", response_model=InvoiceRead, responses=NOT_FOUND)
async def get_invoice(
    invoice_id: uuid.UUID, caller: InvoiceReader, session: SessionDep, service: ServiceDep
) -> InvoiceRead:
    contractors, site = await _scopes(session, caller)
    row = await service.get_invoice(caller.organization_id, invoice_id, contractors, site)
    return (await _invoice_reads(service, caller.organization_id, [row]))[0]


@router.post(
    "/invoices/{invoice_id}/verify-manpower",
    response_model=InvoiceRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def verify_manpower(
    invoice_id: uuid.UUID,
    caller: ManpowerVerifier,
    session: SessionDep,
    service: ServiceDep,
    body: InvoiceDecision | None = None,
) -> InvoiceRead:
    row = await service.verify_manpower(
        caller.organization_id,
        invoice_id,
        caller.account_id,
        await site_scope(session, caller),
        Audit(session, caller),
    )
    return (await _invoice_reads(service, caller.organization_id, [row]))[0]


@router.post(
    "/invoices/{invoice_id}/verify-records",
    response_model=InvoiceRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def verify_records(
    invoice_id: uuid.UUID,
    caller: RecordsVerifier,
    session: SessionDep,
    service: ServiceDep,
    body: InvoiceDecision | None = None,
) -> InvoiceRead:
    row = await service.verify_records(
        caller.organization_id, invoice_id, caller.account_id, Audit(session, caller)
    )
    return (await _invoice_reads(service, caller.organization_id, [row]))[0]


@router.post(
    "/invoices/{invoice_id}/approve",
    response_model=InvoiceRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def approve_invoice(
    invoice_id: uuid.UUID, caller: RecordsVerifier, session: SessionDep, service: ServiceDep
) -> InvoiceRead:
    row = await service.approve_invoice(caller.organization_id, invoice_id, Audit(session, caller))
    return (await _invoice_reads(service, caller.organization_id, [row]))[0]


@router.post(
    "/invoices/{invoice_id}/reject",
    response_model=InvoiceRead,
    responses={**NOT_FOUND, **CONFLICT},
)
async def reject_invoice(
    invoice_id: uuid.UUID,
    caller: AnyVerifier,
    session: SessionDep,
    service: ServiceDep,
    body: InvoiceReject,
) -> InvoiceRead:
    row = await service.reject_invoice(
        caller.organization_id,
        invoice_id,
        body.reason,
        await site_scope(session, caller),
        Audit(session, caller),
    )
    return (await _invoice_reads(service, caller.organization_id, [row]))[0]


# ---- payments -----------------------------------------------------------------------------------


@router.post(
    "/invoices/{invoice_id}/payments",
    response_model=PaymentRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
)
async def add_payment(
    invoice_id: uuid.UUID,
    caller: PaymentWriter,
    session: SessionDep,
    service: ServiceDep,
    body: PaymentCreate,
) -> PaymentRead:
    payment, _ = await service.add_payment(
        caller.organization_id, invoice_id, caller.account_id, body, Audit(session, caller)
    )
    return PaymentRead.model_validate(payment)


@router.get("/payments", response_model=Page[PaymentRead])
async def list_payments(
    caller: PaymentReader,
    session: SessionDep,
    service: ServiceDep,
    page: PageQuery,
    invoice_id: uuid.UUID | None = None,
) -> Page[PaymentRead]:
    rows, total = await service.list_payments(
        caller.organization_id,
        invoice_id=invoice_id,
        contractors=await contractor_scope(session, caller),
        limit=page.limit,
        offset=page.offset,
    )
    return Page[PaymentRead](
        items=[PaymentRead.model_validate(r) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


# ---- reconciliation and labour cost -------------------------------------------------------------


@router.get("/billing/reconciliation", response_model=Reconciliation)
async def reconciliation(caller: WageManager, service: ServiceDep) -> Reconciliation:
    return await service.reconciliation(caller.organization_id)


@router.get("/labour-cost", response_model=LabourCostPage)
async def labour_cost(
    caller: CostReader,
    service: ServiceDep,
    page: PageQuery,
    project_id: uuid.UUID | None = None,
    start: date | None = None,
    end: date | None = None,
) -> LabourCostPage:
    rows, total, (regular, overtime, grand) = await service.labour_cost(
        caller.organization_id,
        project_id=project_id,
        start=start,
        end=end,
        limit=page.limit,
        offset=page.offset,
    )
    return LabourCostPage(
        items=[LabourCostRead.model_validate(r) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
        sum_regular=regular,
        sum_overtime=overtime,
        sum_total=grand,
    )
