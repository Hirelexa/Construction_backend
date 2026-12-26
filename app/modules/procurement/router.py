# ruff: noqa: E501 - long prose lines and fixed SQL fragments
# mypy: disable-error-code="no-any-return"
# (payables and insight are isolated behind an untyped stub until those domains land)
"""HTTP only: the 118 RC5 operations, generated offline from ``Bonsai_RC5_OpenAPI.json``.

Each route checks its grant (``gate``), then hands the call to the owning domain service; no
business logic lives here. Keyed writes are replayed byte for byte by ``respond``. Static paths
are declared before the ``{id}`` paths they could be mistaken for. Do not edit by hand.
"""

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, File, Form, Header, Query, UploadFile
from fastapi.responses import JSONResponse, Response

from app.modules.planhub.interface import respond
from app.modules.procurement.common.caller import Rc5Caller, gate
from app.modules.procurement.common.facade import Svc
from app.modules.procurement.contract import (
    Rc5AdjustmentAction,
    Rc5AdjustmentCheck,
    Rc5AdjustmentCreate,
    Rc5AdjustmentEdit,
    Rc5AdjustmentRecord,
    Rc5AdvanceAction,
    Rc5AdvanceCheck,
    Rc5AdvanceCreate,
    Rc5AdvanceEdit,
    Rc5AdvanceRecord,
    Rc5ApprovalPage,
    Rc5AuditPage,
    Rc5AwardAction,
    Rc5AwardCheck,
    Rc5AwardCreate,
    Rc5AwardEdit,
    Rc5AwardRecord,
    Rc5BalancePage,
    Rc5Beneficiary,
    Rc5BeneficiaryAction,
    Rc5BeneficiaryInput,
    Rc5ComparisonPage,
    Rc5Context,
    Rc5Dashboard,
    Rc5Error,
    Rc5Evidence,
    Rc5Fix,
    Rc5Hold,
    Rc5InspectionAction,
    Rc5InspectionCheck,
    Rc5InspectionCreate,
    Rc5InspectionEdit,
    Rc5InspectionRecord,
    Rc5InvoiceAction,
    Rc5InvoiceCheck,
    Rc5InvoiceCreate,
    Rc5InvoiceEdit,
    Rc5InvoiceRecord,
    Rc5Issue,
    Rc5IssuePage,
    Rc5ItemAction,
    Rc5ItemCheck,
    Rc5ItemCreate,
    Rc5ItemEdit,
    Rc5ItemRecord,
    Rc5Match,
    Rc5MetricPage,
    Rc5MovementPage,
    Rc5OpenItemPage,
    Rc5OptionPage,
    Rc5OrderAction,
    Rc5OrderCheck,
    Rc5OrderCreate,
    Rc5OrderEdit,
    Rc5OrderRecord,
    Rc5PaymentAction,
    Rc5PaymentCheck,
    Rc5PaymentCreate,
    Rc5PaymentEdit,
    Rc5PaymentRecord,
    Rc5PolicyAction,
    Rc5PolicyCheck,
    Rc5PolicyCreate,
    Rc5PolicyEdit,
    Rc5PolicyRecord,
    Rc5Preview,
    Rc5QuoteAction,
    Rc5QuoteCheck,
    Rc5QuoteCreate,
    Rc5QuoteEdit,
    Rc5QuoteRecord,
    Rc5ReceiptAction,
    Rc5ReceiptCheck,
    Rc5ReceiptCreate,
    Rc5ReceiptEdit,
    Rc5ReceiptRecord,
    Rc5Register,
    Rc5RegisterRow,
    Rc5RegisterRowPage,
    Rc5RegisterUpdate,
    Rc5Report,
    Rc5RequisitionAction,
    Rc5RequisitionCheck,
    Rc5RequisitionCreate,
    Rc5RequisitionEdit,
    Rc5RequisitionRecord,
    Rc5ReturnAction,
    Rc5ReturnCheck,
    Rc5ReturnCreate,
    Rc5ReturnEdit,
    Rc5ReturnRecord,
    Rc5RfqAction,
    Rc5RfqCheck,
    Rc5RfqCreate,
    Rc5RfqEdit,
    Rc5RfqRecord,
    Rc5SettlementAction,
    Rc5SettlementCheck,
    Rc5SettlementCreate,
    Rc5SettlementEdit,
    Rc5SettlementRecord,
    Rc5Statement,
    Rc5StockAction,
    Rc5StockCheck,
    Rc5StockCreate,
    Rc5StockEdit,
    Rc5StockRecord,
    Rc5StoreAction,
    Rc5StoreCheck,
    Rc5StoreCreate,
    Rc5StoreEdit,
    Rc5StoreRecord,
    Rc5SummaryPage,
    Rc5Task,
    Rc5TracePage,
    Rc5VendorAction,
    Rc5VendorCheck,
    Rc5VendorCreate,
    Rc5VendorEdit,
    Rc5VendorRecord,
)

router = APIRouter(prefix="/projects/{project_id}/procurement", tags=["procurement_rc5"])
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=100)]
ERRORS: dict[int | str, dict[str, object]] = {
    c: {"model": Rc5Error, "description": t}
    for c, t in (
        (400, "Malformed"),
        (401, "Unauthenticated"),
        (403, "Forbidden"),
        (404, "Missing or outside scope"),
        (409, "Stale version, closed period or key conflict"),
        (422, "Validation failed"),
        (429, "Rate limited"),
        (503, "Dependency unavailable"),
    )
}


@router.post(
    "/adjustments",
    operation_id="rc5CreateAdjustment",
    summary="Create Adjustment",
    status_code=201,
    response_model=Rc5AdjustmentRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_adjust:edit"},
)
async def create_adjustment(
    project_id: UUID,
    body: Rc5AdjustmentCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreateAdjustment")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.create_adjustment(rc, body, idempotency_key))


@router.post(
    "/adjustments/preview",
    operation_id="rc5PreviewAdjustment",
    summary="Preview Adjustment",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_adjust:edit"},
)
async def preview_adjustment(
    project_id: UUID,
    body: Rc5AdjustmentCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewAdjustment")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.preview_adjustment(rc, body, idempotency_key))


@router.post(
    "/advances",
    operation_id="rc5CreateAdvance",
    summary="Create Advance",
    status_code=201,
    response_model=Rc5AdvanceRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_payment:edit"},
)
async def create_advance(
    project_id: UUID,
    body: Rc5AdvanceCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreateAdvance")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.create_advance(rc, body, idempotency_key))


@router.post(
    "/advances/preview",
    operation_id="rc5PreviewAdvance",
    summary="Preview Advance",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_payment:edit"},
)
async def preview_advance(
    project_id: UUID,
    body: Rc5AdvanceCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewAdvance")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.preview_advance(rc, body, idempotency_key))


@router.get(
    "/approvals",
    operation_id="rc5ListApprovals",
    summary="List Approvals",
    response_model=Rc5ApprovalPage,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_approval:view"},
)
async def list_approvals(
    project_id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5ListApprovals")],
    svc: Svc,
    mine: Annotated[bool | None, Query()] = None,
    kind: Annotated[
        Literal[
            "policy",
            "vendor",
            "item",
            "store",
            "requisition",
            "rfq",
            "quote",
            "award",
            "order",
            "receipt",
            "inspection",
            "return",
            "stock",
            "invoice",
            "adjustment",
            "advance",
            "payment",
            "settlement",
            "beneficiary",
        ]
        | None,
        Query(),
    ] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=500)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Rc5ApprovalPage:
    return await svc.insight.list_approvals(rc, mine=mine, kind=kind, cursor=cursor, limit=limit)


@router.get(
    "/audit",
    operation_id="rc5ListAudit",
    summary="List Audit",
    response_model=Rc5AuditPage,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_audit:view"},
)
async def list_audit(
    project_id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5ListAudit")],
    svc: Svc,
    start: Annotated[date, Query()],
    end: Annotated[date, Query()],
    subject_id: Annotated[UUID | None, Query()] = None,
    actor_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=500)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Rc5AuditPage:
    return await svc.insight.list_audit(
        rc,
        start=start,
        end=end,
        subject_id=subject_id,
        actor_id=actor_id,
        cursor=cursor,
        limit=limit,
    )


@router.post(
    "/awards",
    operation_id="rc5CreateAward",
    summary="Create Award",
    status_code=201,
    response_model=Rc5AwardRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_sourcing:edit"},
)
async def create_award(
    project_id: UUID,
    body: Rc5AwardCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreateAward")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.create_award(rc, body, idempotency_key))


@router.post(
    "/awards/preview",
    operation_id="rc5PreviewAward",
    summary="Preview Award",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_sourcing:edit"},
)
async def preview_award(
    project_id: UUID,
    body: Rc5AwardCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewAward")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.preview_award(rc, body, idempotency_key))


@router.post(
    "/beneficiaries",
    operation_id="rc5ProposeBeneficiary",
    summary="Propose Beneficiary",
    status_code=201,
    response_model=Rc5Beneficiary,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_beneficiary:create"},
)
async def propose_beneficiary(
    project_id: UUID,
    body: Rc5BeneficiaryInput,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ProposeBeneficiary")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.propose_beneficiary(rc, body, idempotency_key))


@router.get(
    "/context",
    operation_id="rc5GetContext",
    summary="Get Context",
    response_model=Rc5Context,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_access:view"},
)
async def get_context(
    project_id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetContext")],
    svc: Svc,
) -> Rc5Context:
    return await svc.common.get_context(rc)


@router.get(
    "/dashboard",
    operation_id="rc5GetDashboard",
    summary="Get Dashboard",
    response_model=Rc5Dashboard,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_dashboard:view"},
)
async def get_dashboard(
    project_id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetDashboard")],
    svc: Svc,
    as_of: Annotated[date, Query()],
    vendor_id: Annotated[UUID | None, Query()] = None,
) -> Rc5Dashboard:
    return await svc.common.get_dashboard(rc, as_of=as_of, vendor_id=vendor_id)


@router.get(
    "/documents",
    operation_id="rc5ListDocuments",
    summary="List Documents",
    response_model=Rc5SummaryPage,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_access:view"},
)
async def list_documents(
    project_id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5ListDocuments")],
    svc: Svc,
    kind: Annotated[
        Literal[
            "policy",
            "vendor",
            "item",
            "store",
            "requisition",
            "rfq",
            "quote",
            "award",
            "order",
            "receipt",
            "inspection",
            "return",
            "stock",
            "invoice",
            "adjustment",
            "advance",
            "payment",
            "settlement",
            "beneficiary",
        ],
        Query(),
    ],
    status: Annotated[
        Literal[
            "draft",
            "submitted",
            "returned",
            "rejected",
            "approved",
            "active",
            "suspended",
            "issued",
            "partial",
            "fulfilled",
            "expired",
            "closed",
            "held",
            "posted",
            "disputed",
            "scheduled",
            "recorded",
            "cleared",
            "cancelled",
            "reversed",
            "superseded",
        ]
        | None,
        Query(),
    ] = None,
    search: Annotated[str | None, Query(min_length=1, max_length=500)] = None,
    start: Annotated[date | None, Query()] = None,
    end: Annotated[date | None, Query()] = None,
    vendor_id: Annotated[UUID | None, Query()] = None,
    source_id: Annotated[UUID | None, Query()] = None,
    item_id: Annotated[UUID | None, Query()] = None,
    store_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=500)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Rc5SummaryPage:
    return await svc.common.list_documents(
        rc,
        kind=kind,
        status=status,
        search=search,
        start=start,
        end=end,
        vendor_id=vendor_id,
        source_id=source_id,
        item_id=item_id,
        store_id=store_id,
        cursor=cursor,
        limit=limit,
    )


@router.get(
    "/exceptions",
    operation_id="rc5ListExceptions",
    summary="List Exceptions",
    response_model=Rc5IssuePage,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_exception:view"},
)
async def list_exceptions(
    project_id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5ListExceptions")],
    svc: Svc,
    status: Annotated[str | None, Query(min_length=1, max_length=500)] = None,
    source_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=500)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Rc5IssuePage:
    return await svc.insight.list_exceptions(
        rc, status=status, source_id=source_id, cursor=cursor, limit=limit
    )


@router.post(
    "/exports",
    operation_id="rc5RequestExport",
    summary="Request Export",
    status_code=202,
    response_model=Rc5Task,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_report:export"},
)
async def request_export(
    project_id: UUID,
    body: Rc5Report,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5RequestExport")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.insight.request_export(rc, body, idempotency_key))


@router.post(
    "/files",
    operation_id="rc5UploadFile",
    summary="Upload File",
    status_code=201,
    response_model=Rc5Evidence,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_file:upload"},
)
async def upload_file(
    project_id: UUID,
    purpose: Annotated[
        Literal["vendor", "quote", "order", "receipt", "inspection", "invoice", "payment", "other"],
        Form(),
    ],
    file: Annotated[UploadFile, File()],
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5UploadFile")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.common.upload_file(rc, purpose, file, idempotency_key))


@router.post(
    "/inspections",
    operation_id="rc5CreateInspection",
    summary="Create Inspection",
    status_code=201,
    response_model=Rc5InspectionRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_quality:edit"},
)
async def create_inspection(
    project_id: UUID,
    body: Rc5InspectionCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreateInspection")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.create_inspection(rc, body, idempotency_key))


@router.post(
    "/inspections/preview",
    operation_id="rc5PreviewInspection",
    summary="Preview Inspection",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_quality:edit"},
)
async def preview_inspection(
    project_id: UUID,
    body: Rc5InspectionCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewInspection")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.preview_inspection(rc, body, idempotency_key))


@router.post(
    "/invoices",
    operation_id="rc5CreateInvoice",
    summary="Create Invoice",
    status_code=201,
    response_model=Rc5InvoiceRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_invoice:edit"},
)
async def create_invoice(
    project_id: UUID,
    body: Rc5InvoiceCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreateInvoice")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.create_invoice(rc, body, idempotency_key))


@router.post(
    "/invoices/preview",
    operation_id="rc5PreviewInvoice",
    summary="Preview Invoice",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_invoice:edit"},
)
async def preview_invoice(
    project_id: UUID,
    body: Rc5InvoiceCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewInvoice")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.preview_invoice(rc, body, idempotency_key))


@router.post(
    "/items",
    operation_id="rc5CreateItem",
    summary="Create Item",
    status_code=201,
    response_model=Rc5ItemRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_catalogue:edit"},
)
async def create_item(
    project_id: UUID,
    body: Rc5ItemCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreateItem")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.create_item(rc, body, idempotency_key))


@router.post(
    "/items/preview",
    operation_id="rc5PreviewItem",
    summary="Preview Item",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_catalogue:edit"},
)
async def preview_item(
    project_id: UUID,
    body: Rc5ItemCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewItem")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.preview_item(rc, body, idempotency_key))


@router.get(
    "/lookups",
    operation_id="rc5ListOptions",
    summary="List Options",
    response_model=Rc5OptionPage,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_access:view"},
)
async def list_options(
    project_id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5ListOptions")],
    svc: Svc,
    kind: Annotated[
        Literal[
            "vendor",
            "beneficiary",
            "item",
            "category",
            "store",
            "uom",
            "user",
            "workflow",
            "department",
            "cost_code",
            "cost_center",
            "budget_plan",
            "budget_line",
            "wbs",
            "boq_line",
            "bank_account",
            "tax_code",
        ],
        Query(),
    ],
    search: Annotated[str | None, Query(min_length=1, max_length=500)] = None,
    parent_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=500)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Rc5OptionPage:
    return await svc.common.list_options(
        rc, kind=kind, search=search, parent_id=parent_id, cursor=cursor, limit=limit
    )


@router.get(
    "/obligations",
    operation_id="rc5ListObligations",
    summary="List Obligations",
    response_model=Rc5TracePage,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_ap:view"},
)
async def list_obligations(
    project_id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5ListObligations")],
    svc: Svc,
    as_of: Annotated[date, Query()],
    vendor_id: Annotated[UUID | None, Query()] = None,
    source_id: Annotated[UUID | None, Query()] = None,
    budget_line_key: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=500)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Rc5TracePage:
    return await svc.insight.list_obligations(
        rc,
        as_of=as_of,
        vendor_id=vendor_id,
        source_id=source_id,
        budget_line_key=budget_line_key,
        cursor=cursor,
        limit=limit,
    )


@router.post(
    "/orders",
    operation_id="rc5CreateOrder",
    summary="Create Order",
    status_code=201,
    response_model=Rc5OrderRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_order:edit"},
)
async def create_order(
    project_id: UUID,
    body: Rc5OrderCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreateOrder")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.create_order(rc, body, idempotency_key))


@router.post(
    "/orders/preview",
    operation_id="rc5PreviewOrder",
    summary="Preview Order",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_order:edit"},
)
async def preview_order(
    project_id: UUID,
    body: Rc5OrderCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewOrder")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.preview_order(rc, body, idempotency_key))


@router.get(
    "/payables",
    operation_id="rc5ListPayables",
    summary="List Payables",
    response_model=Rc5OpenItemPage,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_ap:view"},
)
async def list_payables(
    project_id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5ListPayables")],
    svc: Svc,
    as_of: Annotated[date, Query()],
    vendor_id: Annotated[UUID | None, Query()] = None,
    overdue_only: Annotated[bool | None, Query()] = None,
    disputed: Annotated[bool | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=500)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Rc5OpenItemPage:
    return await svc.payables.list_payables(
        rc,
        as_of=as_of,
        vendor_id=vendor_id,
        overdue_only=overdue_only,
        disputed=disputed,
        cursor=cursor,
        limit=limit,
    )


@router.post(
    "/payment-proposals",
    operation_id="rc5CreatePayment",
    summary="Create Payment",
    status_code=201,
    response_model=Rc5PaymentRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_payment:edit"},
)
async def create_payment(
    project_id: UUID,
    body: Rc5PaymentCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreatePayment")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.create_payment(rc, body, idempotency_key))


@router.post(
    "/payment-proposals/preview",
    operation_id="rc5PreviewPayment",
    summary="Preview Payment",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_payment:edit"},
)
async def preview_payment(
    project_id: UUID,
    body: Rc5PaymentCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewPayment")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.preview_payment(rc, body, idempotency_key))


@router.post(
    "/policies",
    operation_id="rc5CreatePolicy",
    summary="Create Policy",
    status_code=201,
    response_model=Rc5PolicyRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_setup:edit"},
)
async def create_policy(
    project_id: UUID,
    body: Rc5PolicyCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreatePolicy")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.create_policy(rc, body, idempotency_key))


@router.post(
    "/policies/preview",
    operation_id="rc5PreviewPolicy",
    summary="Preview Policy",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_setup:edit"},
)
async def preview_policy(
    project_id: UUID,
    body: Rc5PolicyCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewPolicy")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.preview_policy(rc, body, idempotency_key))


@router.post(
    "/quotes",
    operation_id="rc5CreateQuote",
    summary="Create Quote",
    status_code=201,
    response_model=Rc5QuoteRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_quote:edit"},
)
async def create_quote(
    project_id: UUID,
    body: Rc5QuoteCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreateQuote")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.create_quote(rc, body, idempotency_key))


@router.post(
    "/quotes/preview",
    operation_id="rc5PreviewQuote",
    summary="Preview Quote",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_quote:edit"},
)
async def preview_quote(
    project_id: UUID,
    body: Rc5QuoteCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewQuote")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.preview_quote(rc, body, idempotency_key))


@router.post(
    "/receipts",
    operation_id="rc5CreateReceipt",
    summary="Create Receipt",
    status_code=201,
    response_model=Rc5ReceiptRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_receive:edit"},
)
async def create_receipt(
    project_id: UUID,
    body: Rc5ReceiptCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreateReceipt")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.create_receipt(rc, body, idempotency_key))


@router.post(
    "/receipts/preview",
    operation_id="rc5PreviewReceipt",
    summary="Preview Receipt",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_receive:edit"},
)
async def preview_receipt(
    project_id: UUID,
    body: Rc5ReceiptCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewReceipt")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.preview_receipt(rc, body, idempotency_key))


@router.get(
    "/reference-data",
    operation_id="rc5ListReferences",
    summary="List References",
    response_model=Rc5RegisterRowPage,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_setup:view"},
)
async def list_references(
    project_id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5ListReferences")],
    svc: Svc,
    kind: Annotated[Literal["category", "unit", "tax_code"] | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=500)] = None,
    limit: Annotated[int | None, Query(ge=1)] = None,
) -> Rc5RegisterRowPage:
    return await svc.sourcing.list_references(rc, kind=kind, cursor=cursor, limit=limit)


@router.post(
    "/reference-data",
    operation_id="rc5CreateReference",
    summary="Create Reference",
    status_code=201,
    response_model=Rc5RegisterRow,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_setup:manage"},
)
async def create_reference(
    project_id: UUID,
    body: Rc5Register,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreateReference")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.create_reference(rc, body, idempotency_key))


@router.post(
    "/requisitions",
    operation_id="rc5CreateRequisition",
    summary="Create Requisition",
    status_code=201,
    response_model=Rc5RequisitionRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_request:edit"},
)
async def create_requisition(
    project_id: UUID,
    body: Rc5RequisitionCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreateRequisition")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.create_requisition(rc, body, idempotency_key))


@router.post(
    "/requisitions/preview",
    operation_id="rc5PreviewRequisition",
    summary="Preview Requisition",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_request:edit"},
)
async def preview_requisition(
    project_id: UUID,
    body: Rc5RequisitionCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewRequisition")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.preview_requisition(rc, body, idempotency_key))


@router.post(
    "/returns",
    operation_id="rc5CreateReturn",
    summary="Create Return",
    status_code=201,
    response_model=Rc5ReturnRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_receive:edit"},
)
async def create_return(
    project_id: UUID,
    body: Rc5ReturnCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreateReturn")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.create_return(rc, body, idempotency_key))


@router.post(
    "/returns/preview",
    operation_id="rc5PreviewReturn",
    summary="Preview Return",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_receive:edit"},
)
async def preview_return(
    project_id: UUID,
    body: Rc5ReturnCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewReturn")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.preview_return(rc, body, idempotency_key))


@router.post(
    "/rfqs",
    operation_id="rc5CreateRfq",
    summary="Create Rfq",
    status_code=201,
    response_model=Rc5RfqRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_sourcing:edit"},
)
async def create_rfq(
    project_id: UUID,
    body: Rc5RfqCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreateRfq")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.create_rfq(rc, body, idempotency_key))


@router.post(
    "/rfqs/preview",
    operation_id="rc5PreviewRfq",
    summary="Preview Rfq",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_sourcing:edit"},
)
async def preview_rfq(
    project_id: UUID,
    body: Rc5RfqCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewRfq")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.preview_rfq(rc, body, idempotency_key))


@router.post(
    "/settlements",
    operation_id="rc5CreateSettlement",
    summary="Create Settlement",
    status_code=201,
    response_model=Rc5SettlementRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_settle:edit"},
)
async def create_settlement(
    project_id: UUID,
    body: Rc5SettlementCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreateSettlement")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.create_settlement(rc, body, idempotency_key))


@router.post(
    "/settlements/preview",
    operation_id="rc5PreviewSettlement",
    summary="Preview Settlement",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_settle:edit"},
)
async def preview_settlement(
    project_id: UUID,
    body: Rc5SettlementCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewSettlement")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.preview_settlement(rc, body, idempotency_key))


@router.post(
    "/stock-documents",
    operation_id="rc5CreateStock",
    summary="Create Stock",
    status_code=201,
    response_model=Rc5StockRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_stock:edit"},
)
async def create_stock(
    project_id: UUID,
    body: Rc5StockCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreateStock")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.create_stock(rc, body, idempotency_key))


@router.post(
    "/stock-documents/preview",
    operation_id="rc5PreviewStock",
    summary="Preview Stock",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_stock:edit"},
)
async def preview_stock(
    project_id: UUID,
    body: Rc5StockCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewStock")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.preview_stock(rc, body, idempotency_key))


@router.get(
    "/stock/balances",
    operation_id="rc5ListStockBalances",
    summary="List Stock Balances",
    response_model=Rc5BalancePage,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_stock:view"},
)
async def list_stock_balances(
    project_id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5ListStockBalances")],
    svc: Svc,
    as_of: Annotated[date, Query()],
    store_id: Annotated[UUID | None, Query()] = None,
    item_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=500)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Rc5BalancePage:
    return await svc.orders.list_stock_balances(
        rc, as_of=as_of, store_id=store_id, item_id=item_id, cursor=cursor, limit=limit
    )


@router.get(
    "/stock/movements",
    operation_id="rc5ListStockMovements",
    summary="List Stock Movements",
    response_model=Rc5MovementPage,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_stock:view"},
)
async def list_stock_movements(
    project_id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5ListStockMovements")],
    svc: Svc,
    start: Annotated[date, Query()],
    end: Annotated[date, Query()],
    store_id: Annotated[UUID | None, Query()] = None,
    item_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=500)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Rc5MovementPage:
    return await svc.orders.list_stock_movements(
        rc, start=start, end=end, store_id=store_id, item_id=item_id, cursor=cursor, limit=limit
    )


@router.post(
    "/stores",
    operation_id="rc5CreateStore",
    summary="Create Store",
    status_code=201,
    response_model=Rc5StoreRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_catalogue:edit"},
)
async def create_store(
    project_id: UUID,
    body: Rc5StoreCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreateStore")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.create_store(rc, body, idempotency_key))


@router.post(
    "/stores/preview",
    operation_id="rc5PreviewStore",
    summary="Preview Store",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_catalogue:edit"},
)
async def preview_store(
    project_id: UUID,
    body: Rc5StoreCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewStore")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.preview_store(rc, body, idempotency_key))


@router.get(
    "/supplier-performance",
    operation_id="rc5ListPerformance",
    summary="List Performance",
    response_model=Rc5MetricPage,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_sourcing:view"},
)
async def list_performance(
    project_id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5ListPerformance")],
    svc: Svc,
    start: Annotated[date, Query()],
    end: Annotated[date, Query()],
    vendor_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=500)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Rc5MetricPage:
    return await svc.insight.list_performance(
        rc, start=start, end=end, vendor_id=vendor_id, cursor=cursor, limit=limit
    )


@router.post(
    "/vendors",
    operation_id="rc5CreateVendor",
    summary="Create Vendor",
    status_code=201,
    response_model=Rc5VendorRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_vendor:edit"},
)
async def create_vendor(
    project_id: UUID,
    body: Rc5VendorCreate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5CreateVendor")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.create_vendor(rc, body, idempotency_key))


@router.post(
    "/vendors/preview",
    operation_id="rc5PreviewVendor",
    summary="Preview Vendor",
    response_model=Rc5Preview,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_vendor:edit"},
)
async def preview_vendor(
    project_id: UUID,
    body: Rc5VendorCheck,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5PreviewVendor")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.preview_vendor(rc, body, idempotency_key))


@router.get(
    "/adjustments/{id}",
    operation_id="rc5GetAdjustment",
    summary="Get Adjustment",
    response_model=Rc5AdjustmentRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_adjust:view"},
)
async def get_adjustment(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetAdjustment")],
    svc: Svc,
) -> Rc5AdjustmentRecord:
    return await svc.payables.get_adjustment(rc, id)


@router.post(
    "/adjustments/{id}/actions",
    operation_id="rc5ActAdjustment",
    summary="Act Adjustment",
    response_model=Rc5AdjustmentRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_adjust:act | procurement_adjust:post | procurement_adjust:submit",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": [
            "procurement_adjust:act",
            "procurement_adjust:post",
            "procurement_adjust:submit",
        ],
        "x-action-permissions": {
            "submit": "procurement_adjust:submit",
            "return": "procurement_adjust:act",
            "reject": "procurement_adjust:act",
            "approve": "procurement_adjust:act",
            "cancel": "procurement_adjust:act",
            "post": "procurement_adjust:post",
            "reverse": "procurement_adjust:act",
            "request_reversal": "procurement_adjust:submit",
        },
    },
)
async def act_adjustment(
    project_id: UUID,
    id: UUID,
    body: Rc5AdjustmentAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActAdjustment")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.act_adjustment(rc, id, body, idempotency_key))


@router.post(
    "/adjustments/{id}/revisions",
    operation_id="rc5ReviseAdjustment",
    summary="Revise Adjustment",
    response_model=Rc5AdjustmentRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_adjust:edit"},
)
async def revise_adjustment(
    project_id: UUID,
    id: UUID,
    body: Rc5AdjustmentEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ReviseAdjustment")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.revise_adjustment(rc, id, body, idempotency_key))


@router.get(
    "/advances/{id}",
    operation_id="rc5GetAdvance",
    summary="Get Advance",
    response_model=Rc5AdvanceRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_payment:view"},
)
async def get_advance(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetAdvance")],
    svc: Svc,
) -> Rc5AdvanceRecord:
    return await svc.payables.get_advance(rc, id)


@router.post(
    "/advances/{id}/actions",
    operation_id="rc5ActAdvance",
    summary="Act Advance",
    response_model=Rc5AdvanceRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_payment:act | procurement_payment:submit",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": ["procurement_payment:act", "procurement_payment:submit"],
        "x-action-permissions": {
            "submit": "procurement_payment:submit",
            "return": "procurement_payment:act",
            "reject": "procurement_payment:act",
            "approve": "procurement_payment:act",
            "cancel": "procurement_payment:act",
            "request_cancel": "procurement_payment:submit",
        },
    },
)
async def act_advance(
    project_id: UUID,
    id: UUID,
    body: Rc5AdvanceAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActAdvance")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.act_advance(rc, id, body, idempotency_key))


@router.post(
    "/advances/{id}/revisions",
    operation_id="rc5ReviseAdvance",
    summary="Revise Advance",
    response_model=Rc5AdvanceRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_payment:edit"},
)
async def revise_advance(
    project_id: UUID,
    id: UUID,
    body: Rc5AdvanceEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ReviseAdvance")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.revise_advance(rc, id, body, idempotency_key))


@router.get(
    "/awards/{id}",
    operation_id="rc5GetAward",
    summary="Get Award",
    response_model=Rc5AwardRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_sourcing:view"},
)
async def get_award(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetAward")],
    svc: Svc,
) -> Rc5AwardRecord:
    return await svc.sourcing.get_award(rc, id)


@router.post(
    "/awards/{id}/actions",
    operation_id="rc5ActAward",
    summary="Act Award",
    response_model=Rc5AwardRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_sourcing:act | procurement_sourcing:submit",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": ["procurement_sourcing:act", "procurement_sourcing:submit"],
        "x-action-permissions": {
            "submit": "procurement_sourcing:submit",
            "return": "procurement_sourcing:act",
            "reject": "procurement_sourcing:act",
            "approve": "procurement_sourcing:act",
            "cancel": "procurement_sourcing:act",
        },
    },
)
async def act_award(
    project_id: UUID,
    id: UUID,
    body: Rc5AwardAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActAward")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.act_award(rc, id, body, idempotency_key))


@router.post(
    "/awards/{id}/revisions",
    operation_id="rc5ReviseAward",
    summary="Revise Award",
    response_model=Rc5AwardRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_sourcing:edit"},
)
async def revise_award(
    project_id: UUID,
    id: UUID,
    body: Rc5AwardEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ReviseAward")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.revise_award(rc, id, body, idempotency_key))


@router.get(
    "/beneficiaries/{id}",
    operation_id="rc5GetBeneficiary",
    summary="Get Beneficiary",
    response_model=Rc5Beneficiary,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_beneficiary:view"},
)
async def get_beneficiary(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetBeneficiary")],
    svc: Svc,
) -> Rc5Beneficiary:
    return await svc.sourcing.get_beneficiary(rc, id)


@router.post(
    "/beneficiaries/{id}/actions",
    operation_id="rc5ActBeneficiary",
    summary="Act Beneficiary",
    response_model=Rc5Beneficiary,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_beneficiary:act | procurement_beneficiary:submit | procurement_beneficiary:suspend | procurement_beneficiary:verify",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": [
            "procurement_beneficiary:act",
            "procurement_beneficiary:submit",
            "procurement_beneficiary:suspend",
            "procurement_beneficiary:verify",
        ],
        "x-action-permissions": {
            "submit": "procurement_beneficiary:submit",
            "verify": "procurement_beneficiary:verify",
            "approve": "procurement_beneficiary:act",
            "reject": "procurement_beneficiary:act",
            "suspend": "procurement_beneficiary:suspend",
        },
    },
)
async def act_beneficiary(
    project_id: UUID,
    id: UUID,
    body: Rc5BeneficiaryAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActBeneficiary")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.act_beneficiary(rc, id, body, idempotency_key))


@router.post(
    "/exceptions/{id}/actions",
    operation_id="rc5ActException",
    summary="Act Exception",
    response_model=Rc5Issue,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_exception:act"},
)
async def act_exception(
    project_id: UUID,
    id: UUID,
    body: Rc5Fix,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActException")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.insight.act_exception(rc, id, body, idempotency_key))


@router.get(
    "/exports/{id}",
    operation_id="rc5GetExport",
    summary="Get Export",
    response_model=Rc5Task,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_report:export"},
)
async def get_export(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetExport")],
    svc: Svc,
) -> Rc5Task:
    return await svc.insight.get_export(rc, id)


@router.get(
    "/files/{id}",
    operation_id="rc5GetFile",
    summary="Get File",
    response_model=Rc5Evidence,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_file:view"},
)
async def get_file(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetFile")],
    svc: Svc,
) -> Rc5Evidence:
    return await svc.common.get_file(rc, id)


@router.get(
    "/files/{id}/content",
    operation_id="rc5DownloadFile",
    summary="Download File",
    response_class=Response,
    responses={
        **ERRORS,
        200: {
            "content": {
                "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
            }
        },
    },
    openapi_extra={"x-permission": "procurement_file:view"},
)
async def download_file(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5DownloadFile")],
    svc: Svc,
) -> Response:
    return await svc.common.download_file(rc, id)


@router.get(
    "/inspections/{id}",
    operation_id="rc5GetInspection",
    summary="Get Inspection",
    response_model=Rc5InspectionRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_quality:view"},
)
async def get_inspection(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetInspection")],
    svc: Svc,
) -> Rc5InspectionRecord:
    return await svc.orders.get_inspection(rc, id)


@router.post(
    "/inspections/{id}/actions",
    operation_id="rc5ActInspection",
    summary="Act Inspection",
    response_model=Rc5InspectionRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_quality:act | procurement_quality:post | procurement_quality:submit",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": [
            "procurement_quality:act",
            "procurement_quality:post",
            "procurement_quality:submit",
        ],
        "x-action-permissions": {
            "submit": "procurement_quality:submit",
            "return": "procurement_quality:act",
            "reject": "procurement_quality:act",
            "approve": "procurement_quality:act",
            "cancel": "procurement_quality:act",
            "post": "procurement_quality:post",
            "reverse": "procurement_quality:act",
            "request_reversal": "procurement_quality:submit",
        },
    },
)
async def act_inspection(
    project_id: UUID,
    id: UUID,
    body: Rc5InspectionAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActInspection")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.act_inspection(rc, id, body, idempotency_key))


@router.post(
    "/inspections/{id}/revisions",
    operation_id="rc5ReviseInspection",
    summary="Revise Inspection",
    response_model=Rc5InspectionRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_quality:edit"},
)
async def revise_inspection(
    project_id: UUID,
    id: UUID,
    body: Rc5InspectionEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ReviseInspection")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.revise_inspection(rc, id, body, idempotency_key))


@router.get(
    "/invoices/{id}",
    operation_id="rc5GetInvoice",
    summary="Get Invoice",
    response_model=Rc5InvoiceRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_invoice:view"},
)
async def get_invoice(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetInvoice")],
    svc: Svc,
) -> Rc5InvoiceRecord:
    return await svc.payables.get_invoice(rc, id)


@router.post(
    "/invoices/{id}/actions",
    operation_id="rc5ActInvoice",
    summary="Act Invoice",
    response_model=Rc5InvoiceRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_invoice:act | procurement_invoice:dispute | procurement_invoice:post | procurement_invoice:resolve | procurement_invoice:submit",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": [
            "procurement_invoice:act",
            "procurement_invoice:dispute",
            "procurement_invoice:post",
            "procurement_invoice:resolve",
            "procurement_invoice:submit",
        ],
        "x-action-permissions": {
            "submit": "procurement_invoice:submit",
            "return": "procurement_invoice:act",
            "reject": "procurement_invoice:act",
            "approve": "procurement_invoice:act",
            "cancel": "procurement_invoice:act",
            "post": "procurement_invoice:post",
            "reverse": "procurement_invoice:act",
            "dispute": "procurement_invoice:dispute",
            "resolve": "procurement_invoice:resolve",
            "request_reversal": "procurement_invoice:submit",
        },
    },
)
async def act_invoice(
    project_id: UUID,
    id: UUID,
    body: Rc5InvoiceAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActInvoice")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.act_invoice(rc, id, body, idempotency_key))


@router.get(
    "/invoices/{id}/match",
    operation_id="rc5GetInvoiceMatch",
    summary="Get Invoice Match",
    response_model=Rc5Match,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_invoice:view"},
)
async def get_invoice_match(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetInvoiceMatch")],
    svc: Svc,
) -> Rc5Match:
    return await svc.payables.get_invoice_match(rc, id)


@router.post(
    "/invoices/{id}/revisions",
    operation_id="rc5ReviseInvoice",
    summary="Revise Invoice",
    response_model=Rc5InvoiceRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_invoice:edit"},
)
async def revise_invoice(
    project_id: UUID,
    id: UUID,
    body: Rc5InvoiceEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ReviseInvoice")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.revise_invoice(rc, id, body, idempotency_key))


@router.get(
    "/items/{id}",
    operation_id="rc5GetItem",
    summary="Get Item",
    response_model=Rc5ItemRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_catalogue:view"},
)
async def get_item(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetItem")],
    svc: Svc,
) -> Rc5ItemRecord:
    return await svc.sourcing.get_item(rc, id)


@router.post(
    "/items/{id}/actions",
    operation_id="rc5ActItem",
    summary="Act Item",
    response_model=Rc5ItemRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_catalogue:act | procurement_catalogue:activate | procurement_catalogue:submit | procurement_catalogue:suspend",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": [
            "procurement_catalogue:act",
            "procurement_catalogue:activate",
            "procurement_catalogue:submit",
            "procurement_catalogue:suspend",
        ],
        "x-action-permissions": {
            "submit": "procurement_catalogue:submit",
            "return": "procurement_catalogue:act",
            "reject": "procurement_catalogue:act",
            "approve": "procurement_catalogue:act",
            "cancel": "procurement_catalogue:act",
            "activate": "procurement_catalogue:activate",
            "suspend": "procurement_catalogue:suspend",
        },
    },
)
async def act_item(
    project_id: UUID,
    id: UUID,
    body: Rc5ItemAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActItem")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.act_item(rc, id, body, idempotency_key))


@router.post(
    "/items/{id}/revisions",
    operation_id="rc5ReviseItem",
    summary="Revise Item",
    response_model=Rc5ItemRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_catalogue:edit"},
)
async def revise_item(
    project_id: UUID,
    id: UUID,
    body: Rc5ItemEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ReviseItem")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.revise_item(rc, id, body, idempotency_key))


@router.get(
    "/orders/{id}",
    operation_id="rc5GetOrder",
    summary="Get Order",
    response_model=Rc5OrderRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_order:view"},
)
async def get_order(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetOrder")],
    svc: Svc,
) -> Rc5OrderRecord:
    return await svc.orders.get_order(rc, id)


@router.post(
    "/orders/{id}/actions",
    operation_id="rc5ActOrder",
    summary="Act Order",
    response_model=Rc5OrderRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_order:act | procurement_order:close | procurement_order:issue | procurement_order:submit",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": [
            "procurement_order:act",
            "procurement_order:close",
            "procurement_order:issue",
            "procurement_order:submit",
        ],
        "x-action-permissions": {
            "submit": "procurement_order:submit",
            "return": "procurement_order:act",
            "reject": "procurement_order:act",
            "approve": "procurement_order:act",
            "cancel": "procurement_order:act",
            "issue": "procurement_order:issue",
            "close": "procurement_order:close",
            "request_cancel": "procurement_order:submit",
        },
    },
)
async def act_order(
    project_id: UUID,
    id: UUID,
    body: Rc5OrderAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActOrder")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.act_order(rc, id, body, idempotency_key))


@router.post(
    "/orders/{id}/revisions",
    operation_id="rc5ReviseOrder",
    summary="Revise Order",
    response_model=Rc5OrderRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_order:edit"},
)
async def revise_order(
    project_id: UUID,
    id: UUID,
    body: Rc5OrderEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ReviseOrder")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.revise_order(rc, id, body, idempotency_key))


@router.get(
    "/payment-proposals/{id}",
    operation_id="rc5GetPayment",
    summary="Get Payment",
    response_model=Rc5PaymentRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_payment:view"},
)
async def get_payment(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetPayment")],
    svc: Svc,
) -> Rc5PaymentRecord:
    return await svc.payables.get_payment(rc, id)


@router.post(
    "/payment-proposals/{id}/actions",
    operation_id="rc5ActPayment",
    summary="Act Payment",
    response_model=Rc5PaymentRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_payment:act | procurement_payment:schedule | procurement_payment:submit",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": [
            "procurement_payment:act",
            "procurement_payment:schedule",
            "procurement_payment:submit",
        ],
        "x-action-permissions": {
            "submit": "procurement_payment:submit",
            "return": "procurement_payment:act",
            "reject": "procurement_payment:act",
            "approve": "procurement_payment:act",
            "cancel": "procurement_payment:act",
            "schedule": "procurement_payment:schedule",
            "request_cancel": "procurement_payment:submit",
        },
    },
)
async def act_payment(
    project_id: UUID,
    id: UUID,
    body: Rc5PaymentAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActPayment")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.act_payment(rc, id, body, idempotency_key))


@router.post(
    "/payment-proposals/{id}/hold",
    operation_id="rc5HoldPayment",
    summary="Hold Payment",
    response_model=Rc5PaymentRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_payment:control"},
)
async def hold_payment(
    project_id: UUID,
    id: UUID,
    body: Rc5Hold,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5HoldPayment")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.hold_payment(rc, id, body, idempotency_key))


@router.post(
    "/payment-proposals/{id}/revisions",
    operation_id="rc5RevisePayment",
    summary="Revise Payment",
    response_model=Rc5PaymentRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_payment:edit"},
)
async def revise_payment(
    project_id: UUID,
    id: UUID,
    body: Rc5PaymentEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5RevisePayment")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.revise_payment(rc, id, body, idempotency_key))


@router.get(
    "/policies/{id}",
    operation_id="rc5GetPolicy",
    summary="Get Policy",
    response_model=Rc5PolicyRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_setup:view"},
)
async def get_policy(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetPolicy")],
    svc: Svc,
) -> Rc5PolicyRecord:
    return await svc.sourcing.get_policy(rc, id)


@router.post(
    "/policies/{id}/actions",
    operation_id="rc5ActPolicy",
    summary="Act Policy",
    response_model=Rc5PolicyRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_setup:act | procurement_setup:activate | procurement_setup:submit | procurement_setup:suspend",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": [
            "procurement_setup:act",
            "procurement_setup:activate",
            "procurement_setup:submit",
            "procurement_setup:suspend",
        ],
        "x-action-permissions": {
            "submit": "procurement_setup:submit",
            "return": "procurement_setup:act",
            "reject": "procurement_setup:act",
            "approve": "procurement_setup:act",
            "cancel": "procurement_setup:act",
            "activate": "procurement_setup:activate",
            "suspend": "procurement_setup:suspend",
        },
    },
)
async def act_policy(
    project_id: UUID,
    id: UUID,
    body: Rc5PolicyAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActPolicy")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.act_policy(rc, id, body, idempotency_key))


@router.post(
    "/policies/{id}/revisions",
    operation_id="rc5RevisePolicy",
    summary="Revise Policy",
    response_model=Rc5PolicyRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_setup:edit"},
)
async def revise_policy(
    project_id: UUID,
    id: UUID,
    body: Rc5PolicyEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5RevisePolicy")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.revise_policy(rc, id, body, idempotency_key))


@router.get(
    "/quotes/{id}",
    operation_id="rc5GetQuote",
    summary="Get Quote",
    response_model=Rc5QuoteRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_quote:view"},
)
async def get_quote(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetQuote")],
    svc: Svc,
) -> Rc5QuoteRecord:
    return await svc.sourcing.get_quote(rc, id)


@router.post(
    "/quotes/{id}/actions",
    operation_id="rc5ActQuote",
    summary="Act Quote",
    response_model=Rc5QuoteRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_quote:act | procurement_quote:submit",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": ["procurement_quote:act", "procurement_quote:submit"],
        "x-action-permissions": {
            "submit": "procurement_quote:submit",
            "return": "procurement_quote:act",
            "reject": "procurement_quote:act",
            "approve": "procurement_quote:act",
            "cancel": "procurement_quote:act",
            "withdraw": "procurement_quote:submit",
        },
    },
)
async def act_quote(
    project_id: UUID,
    id: UUID,
    body: Rc5QuoteAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActQuote")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.act_quote(rc, id, body, idempotency_key))


@router.post(
    "/quotes/{id}/revisions",
    operation_id="rc5ReviseQuote",
    summary="Revise Quote",
    response_model=Rc5QuoteRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_quote:edit"},
)
async def revise_quote(
    project_id: UUID,
    id: UUID,
    body: Rc5QuoteEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ReviseQuote")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.revise_quote(rc, id, body, idempotency_key))


@router.get(
    "/receipts/{id}",
    operation_id="rc5GetReceipt",
    summary="Get Receipt",
    response_model=Rc5ReceiptRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_receive:view"},
)
async def get_receipt(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetReceipt")],
    svc: Svc,
) -> Rc5ReceiptRecord:
    return await svc.orders.get_receipt(rc, id)


@router.post(
    "/receipts/{id}/actions",
    operation_id="rc5ActReceipt",
    summary="Act Receipt",
    response_model=Rc5ReceiptRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_receive:act | procurement_receive:post | procurement_receive:submit",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": [
            "procurement_receive:act",
            "procurement_receive:post",
            "procurement_receive:submit",
        ],
        "x-action-permissions": {
            "submit": "procurement_receive:submit",
            "return": "procurement_receive:act",
            "reject": "procurement_receive:act",
            "approve": "procurement_receive:act",
            "cancel": "procurement_receive:act",
            "post": "procurement_receive:post",
            "reverse": "procurement_receive:act",
            "request_reversal": "procurement_receive:submit",
        },
    },
)
async def act_receipt(
    project_id: UUID,
    id: UUID,
    body: Rc5ReceiptAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActReceipt")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.act_receipt(rc, id, body, idempotency_key))


@router.post(
    "/receipts/{id}/revisions",
    operation_id="rc5ReviseReceipt",
    summary="Revise Receipt",
    response_model=Rc5ReceiptRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_receive:edit"},
)
async def revise_receipt(
    project_id: UUID,
    id: UUID,
    body: Rc5ReceiptEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ReviseReceipt")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.revise_receipt(rc, id, body, idempotency_key))


@router.post(
    "/reference-data/{id}/versions",
    operation_id="rc5UpdateReference",
    summary="Update Reference",
    response_model=Rc5RegisterRow,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_setup:manage"},
)
async def update_reference(
    project_id: UUID,
    id: UUID,
    body: Rc5RegisterUpdate,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5UpdateReference")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.update_reference(rc, id, body, idempotency_key))


@router.get(
    "/requisitions/{id}",
    operation_id="rc5GetRequisition",
    summary="Get Requisition",
    response_model=Rc5RequisitionRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_request:view"},
)
async def get_requisition(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetRequisition")],
    svc: Svc,
) -> Rc5RequisitionRecord:
    return await svc.sourcing.get_requisition(rc, id)


@router.post(
    "/requisitions/{id}/actions",
    operation_id="rc5ActRequisition",
    summary="Act Requisition",
    response_model=Rc5RequisitionRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_request:act | procurement_request:close | procurement_request:submit",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": [
            "procurement_request:act",
            "procurement_request:close",
            "procurement_request:submit",
        ],
        "x-action-permissions": {
            "submit": "procurement_request:submit",
            "return": "procurement_request:act",
            "reject": "procurement_request:act",
            "approve": "procurement_request:act",
            "cancel": "procurement_request:act",
            "close": "procurement_request:close",
        },
    },
)
async def act_requisition(
    project_id: UUID,
    id: UUID,
    body: Rc5RequisitionAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActRequisition")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.act_requisition(rc, id, body, idempotency_key))


@router.post(
    "/requisitions/{id}/revisions",
    operation_id="rc5ReviseRequisition",
    summary="Revise Requisition",
    response_model=Rc5RequisitionRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_request:edit"},
)
async def revise_requisition(
    project_id: UUID,
    id: UUID,
    body: Rc5RequisitionEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ReviseRequisition")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.revise_requisition(rc, id, body, idempotency_key))


@router.get(
    "/returns/{id}",
    operation_id="rc5GetReturn",
    summary="Get Return",
    response_model=Rc5ReturnRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_receive:view"},
)
async def get_return(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetReturn")],
    svc: Svc,
) -> Rc5ReturnRecord:
    return await svc.orders.get_return(rc, id)


@router.post(
    "/returns/{id}/actions",
    operation_id="rc5ActReturn",
    summary="Act Return",
    response_model=Rc5ReturnRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_receive:act | procurement_receive:post | procurement_receive:submit",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": [
            "procurement_receive:act",
            "procurement_receive:post",
            "procurement_receive:submit",
        ],
        "x-action-permissions": {
            "submit": "procurement_receive:submit",
            "return": "procurement_receive:act",
            "reject": "procurement_receive:act",
            "approve": "procurement_receive:act",
            "cancel": "procurement_receive:act",
            "post": "procurement_receive:post",
            "reverse": "procurement_receive:act",
            "request_reversal": "procurement_receive:submit",
        },
    },
)
async def act_return(
    project_id: UUID,
    id: UUID,
    body: Rc5ReturnAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActReturn")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.act_return(rc, id, body, idempotency_key))


@router.post(
    "/returns/{id}/revisions",
    operation_id="rc5ReviseReturn",
    summary="Revise Return",
    response_model=Rc5ReturnRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_receive:edit"},
)
async def revise_return(
    project_id: UUID,
    id: UUID,
    body: Rc5ReturnEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ReviseReturn")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.revise_return(rc, id, body, idempotency_key))


@router.get(
    "/rfqs/{id}",
    operation_id="rc5GetRfq",
    summary="Get Rfq",
    response_model=Rc5RfqRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_sourcing:view"},
)
async def get_rfq(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetRfq")],
    svc: Svc,
) -> Rc5RfqRecord:
    return await svc.sourcing.get_rfq(rc, id)


@router.post(
    "/rfqs/{id}/actions",
    operation_id="rc5ActRfq",
    summary="Act Rfq",
    response_model=Rc5RfqRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_sourcing:act | procurement_sourcing:close | procurement_sourcing:issue | procurement_sourcing:submit",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": [
            "procurement_sourcing:act",
            "procurement_sourcing:close",
            "procurement_sourcing:issue",
            "procurement_sourcing:submit",
        ],
        "x-action-permissions": {
            "submit": "procurement_sourcing:submit",
            "return": "procurement_sourcing:act",
            "reject": "procurement_sourcing:act",
            "approve": "procurement_sourcing:act",
            "cancel": "procurement_sourcing:act",
            "issue": "procurement_sourcing:issue",
            "close": "procurement_sourcing:close",
        },
    },
)
async def act_rfq(
    project_id: UUID,
    id: UUID,
    body: Rc5RfqAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActRfq")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.act_rfq(rc, id, body, idempotency_key))


@router.get(
    "/rfqs/{id}/comparison",
    operation_id="rc5CompareQuotes",
    summary="Compare Quotes",
    response_model=Rc5ComparisonPage,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_sourcing:view"},
)
async def compare_quotes(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5CompareQuotes")],
    svc: Svc,
    cursor: Annotated[str | None, Query(min_length=1, max_length=500)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Rc5ComparisonPage:
    return await svc.sourcing.compare_quotes(rc, id, cursor=cursor, limit=limit)


@router.post(
    "/rfqs/{id}/revisions",
    operation_id="rc5ReviseRfq",
    summary="Revise Rfq",
    response_model=Rc5RfqRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_sourcing:edit"},
)
async def revise_rfq(
    project_id: UUID,
    id: UUID,
    body: Rc5RfqEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ReviseRfq")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.revise_rfq(rc, id, body, idempotency_key))


@router.get(
    "/settlements/{id}",
    operation_id="rc5GetSettlement",
    summary="Get Settlement",
    response_model=Rc5SettlementRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_settle:view"},
)
async def get_settlement(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetSettlement")],
    svc: Svc,
) -> Rc5SettlementRecord:
    return await svc.payables.get_settlement(rc, id)


@router.post(
    "/settlements/{id}/actions",
    operation_id="rc5ActSettlement",
    summary="Act Settlement",
    response_model=Rc5SettlementRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_settle:act | procurement_settle:post | procurement_settle:submit",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": [
            "procurement_settle:act",
            "procurement_settle:post",
            "procurement_settle:submit",
        ],
        "x-action-permissions": {
            "submit": "procurement_settle:submit",
            "return": "procurement_settle:act",
            "reject": "procurement_settle:act",
            "approve": "procurement_settle:act",
            "cancel": "procurement_settle:act",
            "post": "procurement_settle:post",
            "reverse": "procurement_settle:act",
            "request_reversal": "procurement_settle:submit",
        },
    },
)
async def act_settlement(
    project_id: UUID,
    id: UUID,
    body: Rc5SettlementAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActSettlement")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.act_settlement(rc, id, body, idempotency_key))


@router.post(
    "/settlements/{id}/revisions",
    operation_id="rc5ReviseSettlement",
    summary="Revise Settlement",
    response_model=Rc5SettlementRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_settle:edit"},
)
async def revise_settlement(
    project_id: UUID,
    id: UUID,
    body: Rc5SettlementEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ReviseSettlement")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.payables.revise_settlement(rc, id, body, idempotency_key))


@router.get(
    "/stock-documents/{id}",
    operation_id="rc5GetStock",
    summary="Get Stock",
    response_model=Rc5StockRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_stock:view"},
)
async def get_stock(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetStock")],
    svc: Svc,
) -> Rc5StockRecord:
    return await svc.orders.get_stock(rc, id)


@router.post(
    "/stock-documents/{id}/actions",
    operation_id="rc5ActStock",
    summary="Act Stock",
    response_model=Rc5StockRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_stock:act | procurement_stock:post | procurement_stock:submit",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": [
            "procurement_stock:act",
            "procurement_stock:post",
            "procurement_stock:submit",
        ],
        "x-action-permissions": {
            "submit": "procurement_stock:submit",
            "return": "procurement_stock:act",
            "reject": "procurement_stock:act",
            "approve": "procurement_stock:act",
            "cancel": "procurement_stock:act",
            "post": "procurement_stock:post",
            "reverse": "procurement_stock:act",
            "request_reversal": "procurement_stock:submit",
        },
    },
)
async def act_stock(
    project_id: UUID,
    id: UUID,
    body: Rc5StockAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActStock")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.act_stock(rc, id, body, idempotency_key))


@router.post(
    "/stock-documents/{id}/revisions",
    operation_id="rc5ReviseStock",
    summary="Revise Stock",
    response_model=Rc5StockRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_stock:edit"},
)
async def revise_stock(
    project_id: UUID,
    id: UUID,
    body: Rc5StockEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ReviseStock")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.orders.revise_stock(rc, id, body, idempotency_key))


@router.get(
    "/stores/{id}",
    operation_id="rc5GetStore",
    summary="Get Store",
    response_model=Rc5StoreRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_catalogue:view"},
)
async def get_store(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetStore")],
    svc: Svc,
) -> Rc5StoreRecord:
    return await svc.sourcing.get_store(rc, id)


@router.post(
    "/stores/{id}/actions",
    operation_id="rc5ActStore",
    summary="Act Store",
    response_model=Rc5StoreRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_catalogue:act | procurement_catalogue:activate | procurement_catalogue:submit | procurement_catalogue:suspend",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": [
            "procurement_catalogue:act",
            "procurement_catalogue:activate",
            "procurement_catalogue:submit",
            "procurement_catalogue:suspend",
        ],
        "x-action-permissions": {
            "submit": "procurement_catalogue:submit",
            "return": "procurement_catalogue:act",
            "reject": "procurement_catalogue:act",
            "approve": "procurement_catalogue:act",
            "cancel": "procurement_catalogue:act",
            "activate": "procurement_catalogue:activate",
            "suspend": "procurement_catalogue:suspend",
        },
    },
)
async def act_store(
    project_id: UUID,
    id: UUID,
    body: Rc5StoreAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActStore")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.act_store(rc, id, body, idempotency_key))


@router.post(
    "/stores/{id}/revisions",
    operation_id="rc5ReviseStore",
    summary="Revise Store",
    response_model=Rc5StoreRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_catalogue:edit"},
)
async def revise_store(
    project_id: UUID,
    id: UUID,
    body: Rc5StoreEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ReviseStore")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.revise_store(rc, id, body, idempotency_key))


@router.get(
    "/vendors/{id}",
    operation_id="rc5GetVendor",
    summary="Get Vendor",
    response_model=Rc5VendorRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_vendor:view"},
)
async def get_vendor(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetVendor")],
    svc: Svc,
) -> Rc5VendorRecord:
    return await svc.sourcing.get_vendor(rc, id)


@router.post(
    "/vendors/{id}/actions",
    operation_id="rc5ActVendor",
    summary="Act Vendor",
    response_model=Rc5VendorRecord,
    responses=ERRORS,
    openapi_extra={
        "x-permission": "procurement_vendor:act | procurement_vendor:activate | procurement_vendor:submit | procurement_vendor:suspend",
        "x-permission-mode": "dispatch_by_action",
        "x-permission-any": [
            "procurement_vendor:act",
            "procurement_vendor:activate",
            "procurement_vendor:submit",
            "procurement_vendor:suspend",
        ],
        "x-action-permissions": {
            "submit": "procurement_vendor:submit",
            "return": "procurement_vendor:act",
            "reject": "procurement_vendor:act",
            "approve": "procurement_vendor:act",
            "cancel": "procurement_vendor:act",
            "activate": "procurement_vendor:activate",
            "suspend": "procurement_vendor:suspend",
        },
    },
)
async def act_vendor(
    project_id: UUID,
    id: UUID,
    body: Rc5VendorAction,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ActVendor")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.act_vendor(rc, id, body, idempotency_key))


@router.post(
    "/vendors/{id}/revisions",
    operation_id="rc5ReviseVendor",
    summary="Revise Vendor",
    response_model=Rc5VendorRecord,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_vendor:edit"},
)
async def revise_vendor(
    project_id: UUID,
    id: UUID,
    body: Rc5VendorEdit,
    idempotency_key: Key,
    rc: Annotated[Rc5Caller, gate("rc5ReviseVendor")],
    svc: Svc,
) -> JSONResponse:
    return respond(await svc.sourcing.revise_vendor(rc, id, body, idempotency_key))


@router.get(
    "/vendors/{id}/statement",
    operation_id="rc5GetStatement",
    summary="Get Statement",
    response_model=Rc5Statement,
    responses=ERRORS,
    openapi_extra={"x-permission": "procurement_ap:view"},
)
async def get_statement(
    project_id: UUID,
    id: UUID,
    rc: Annotated[Rc5Caller, gate("rc5GetStatement")],
    svc: Svc,
    start: Annotated[date, Query()],
    end: Annotated[date, Query()],
) -> Rc5Statement:
    return await svc.payables.get_statement(rc, id, start=start, end=end)
