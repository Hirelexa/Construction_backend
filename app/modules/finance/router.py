"""HTTP only: parameters in, schemas out. The rules live in the services.

Everything is under ``/api/v1/projects/{project_id}`` and scoped to the caller's organization;
another
organization's ids return 404. Each endpoint keeps its own schema, permission and limit. Lists use
keyset pagination with a limit of at most 100, and money is returned as strings.
"""

import hashlib
import uuid
from datetime import date
from typing import Annotated, Any, Literal
from urllib.parse import unquote

from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response, status
from pydantic import BaseModel

from app.api.deps import EmailSenderDep, SessionDep
from app.core.errors import ErrorResponse, UnprocessableError
from app.core.files import FileStorage
from app.core.storage import document_storage
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    SettingsDep,
    require_module_permission,
    require_permission,
)
from app.modules.auth.interface import SignatureOut
from app.modules.finance.automation_ops import router as automation_ops_router
from app.modules.finance.billing import BillingService
from app.modules.finance.ledger import LedgerService
from app.modules.finance.reconciliation import ReconciliationService
from app.modules.finance.reports import ReportService
from app.modules.finance.repository import ExpenseFilters, InvoiceFilters, PaymentFilters
from app.modules.finance.schemas import (
    ActionResult,
    ApplyPlan,
    BankAccountCreate,
    BankAccountOut,
    BookingFinance,
    BookingMilestoneOut,
    BookingPick,
    CashFlowOut,
    CompletionCreate,
    CompletionOut,
    ExpenseCreate,
    ExpensePage,
    ExpenseRow,
    Granularity,
    HeadCreate,
    HeadOut,
    InvestmentCreate,
    InvestmentPage,
    InvestmentRow,
    InvoiceAction,
    InvoiceCreate,
    InvoiceDetail,
    InvoicePage,
    InvoiceStats,
    InvoiceUpdate,
    MilestoneAction,
    PaymentAction,
    PaymentCreate,
    PaymentPage,
    PaymentRow,
    PeriodAction,
    PeriodOut,
    PlanCreate,
    PlanOut,
    PlanUpdate,
    ProfitLossOut,
    Reason,
    ReconAction,
    ReconciliationOut,
    ReconResult,
    SettlementCreate,
    SettlementOut,
    StageComplete,
    StatementReport,
    VoidAction,
)
from app.modules.finance.statements import MAX_BYTES

LIMIT = 100
router = APIRouter(
    prefix="/projects/{project_id}",
    tags=["finance"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}
Viewer = require_module_permission("crm", "finance:view")
Invoicer = require_module_permission("crm", "finance:invoice")
Administrator = require_permission("roles:manage")  # the organization's, whatever their CRM role
Payer = require_module_permission("crm", "finance:payments")
Spender = require_module_permission("crm", "finance:expenses")
Manager = require_module_permission("crm", "finance:manage")
Reconciler = require_module_permission("crm", "finance:reconcile")
Closer = require_module_permission("crm", "finance:close_period")


def get_billing(session: SessionDep, settings: SettingsDep) -> BillingService:
    return BillingService(
        session,
        cash_limit=settings.finance_cash_receipt_limit,
        default_tax=settings.finance_default_tax_percent,
    )


def get_ledger(session: SessionDep) -> LedgerService:
    return LedgerService(session)


def get_reports(session: SessionDep) -> ReportService:
    return ReportService(session)


def get_recon(session: SessionDep, settings: SettingsDep) -> ReconciliationService:
    return ReconciliationService(
        session,
        BillingService(
            session,
            cash_limit=settings.finance_cash_receipt_limit,
            default_tax=settings.finance_default_tax_percent,
        ),
        close_two_person=settings.finance_close_two_person,
    )


def get_logo_storage(settings: SettingsDep) -> FileStorage:
    return document_storage(settings)


BillingDep = Annotated[BillingService, Depends(get_billing)]
LogoStorageDep = Annotated[FileStorage, Depends(get_logo_storage)]
LedgerDep = Annotated[LedgerService, Depends(get_ledger)]
ReportDep = Annotated[ReportService, Depends(get_reports)]
ReconDep = Annotated[ReconciliationService, Depends(get_recon)]
Cursor = Annotated[str | None, Query(max_length=200)]
Limit = Annotated[int, Query(ge=1, le=LIMIT)]
DateFrom = Annotated[date | None, Query(alias="from")]
DateTo = Annotated[date | None, Query(alias="to")]
KeyHeader = Annotated[str | None, Header()]


def _key(value: str | None) -> str:
    if value is None:
        raise UnprocessableError("Send an Idempotency-Key header.")
    return value


def _etag(request: Request, response: Response, items: list[Any]) -> Any:
    """A small list that changes rarely: an unchanged call is a cheap 304. The tag is computed from
    the data, so nothing is held in memory."""
    body = "[" + ",".join(i.model_dump_json() for i in items) + "]"
    tag = '"' + hashlib.sha256(body.encode()).hexdigest()[:32] + '"'
    headers = {"ETag": tag, "Cache-Control": "private, no-cache"}
    if tag in {t.strip() for t in (request.headers.get("if-none-match") or "").split(",")}:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    response.headers.update(headers)
    return items


# --- invoices -----------------------------------------------------------------------------------


def invoice_filters(
    status_: Annotated[
        Literal["all", "open", "overdue", "paid", "void"], Query(alias="status")
    ] = "all",
    booking_id: uuid.UUID | None = None,
    milestone_id: uuid.UUID | None = None,
    date_from: DateFrom = None,
    date_to: DateTo = None,
    q: Annotated[str | None, Query(max_length=60)] = None,
) -> InvoiceFilters:
    return InvoiceFilters(
        status=status_,
        booking_id=booking_id,
        milestone_id=milestone_id,
        date_from=date_from,
        date_to=date_to,
        q=(q or "").strip() or None,
    )


InvoiceFiltersDep = Annotated[InvoiceFilters, Depends(invoice_filters)]


@router.get("/invoices", response_model=InvoicePage, dependencies=[Viewer])
async def list_invoices(
    project_id: uuid.UUID,
    service: BillingDep,
    auth: CurrentAuth,
    filters: InvoiceFiltersDep,
    cursor: Cursor = None,
    limit: Limit = 20,
) -> InvoicePage:
    return await service.list_invoices(auth, project_id, filters, cursor=cursor, limit=limit)


@router.get("/invoices/stats", response_model=InvoiceStats, dependencies=[Viewer])
async def invoice_stats(
    project_id: uuid.UUID, service: BillingDep, auth: CurrentAuth, filters: InvoiceFiltersDep
) -> InvoiceStats:
    """Invoiced, received, pending and overdue: the same filters as the list."""
    return await service.invoice_stats(auth, project_id, filters)


@router.patch(
    "/invoices/{invoice_id}",
    response_model=InvoiceDetail,
    dependencies=[Viewer, Administrator],
    responses=CONFLICT,
)
async def edit_invoice(
    project_id: uuid.UUID,
    invoice_id: uuid.UUID,
    data: InvoiceUpdate,
    service: BillingDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> InvoiceDetail:
    """Correct an invoice's buyer details, amount, tax or due date. Administrators only."""
    return await service.edit_invoice(auth, project_id, invoice_id, data, client)


@router.delete(
    "/invoices/{invoice_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Viewer, Administrator],
    responses=CONFLICT,
)
async def delete_invoice(
    project_id: uuid.UUID,
    invoice_id: uuid.UUID,
    reason: Reason,
    service: BillingDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> None:
    """Delete an invoice that never had a payment. Administrators only."""
    await service.delete_invoice(auth, project_id, invoice_id, reason, client)


@router.get("/invoices/{invoice_id}", response_model=InvoiceDetail, dependencies=[Viewer])
async def get_invoice(
    project_id: uuid.UUID, invoice_id: uuid.UUID, service: BillingDep, auth: CurrentAuth
) -> InvoiceDetail:
    return await service.invoice_detail(auth, project_id, invoice_id)


@router.get(
    "/invoices/{invoice_id}/demand-letter",
    dependencies=[Viewer],
    responses={200: {"content": {"application/pdf": {}}}, **CONFLICT},
)
async def demand_letter(
    project_id: uuid.UUID, invoice_id: uuid.UUID, service: BillingDep, auth: CurrentAuth
) -> Response:
    """The demand letter for the invoice, in the company's format, as a PDF."""
    name, pdf = await service.demand_letter(auth, project_id, invoice_id)
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.get("/signature", response_model=SignatureOut | None, dependencies=[Viewer])
async def document_signature(
    project_id: uuid.UUID, service: BillingDep, auth: CurrentAuth, storage: LogoStorageDep
) -> SignatureOut | None:
    """The authorised signatory's signature for demand letters and invoices, or null."""
    return await service.document_signature(auth, project_id, storage)


@router.get("/invoices/{invoice_id}/demand-letter/html", dependencies=[Viewer])
async def demand_letter_html(
    project_id: uuid.UUID, invoice_id: uuid.UUID, service: BillingDep, auth: CurrentAuth
) -> dict[str, str | bool | None]:
    """Rendered HTML demand letter for preview and Word export. ``account_missing`` is true while
    the project's collection account is incomplete: the letter cannot be sent yet."""
    return await service.demand_letter_html(auth, project_id, invoice_id)


@router.post("/invoices/{invoice_id}/demand-letter/email", dependencies=[Invoicer])
async def send_demand_letter_email(
    project_id: uuid.UUID,
    invoice_id: uuid.UUID,
    service: BillingDep,
    auth: CurrentAuth,
    mailer: EmailSenderDep,
    to_email: str | None = None,
) -> dict[str, str]:
    """Send the rendered HTML demand letter to the buyer's email."""
    return await service.send_demand_letter_email(auth, project_id, invoice_id, mailer, to_email)


@router.post(
    "/invoices",
    response_model=InvoiceDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Invoicer],
    responses=CONFLICT,
)
async def create_invoice(
    project_id: uuid.UUID,
    data: InvoiceCreate,
    response: Response,
    service: BillingDep,
    auth: CurrentAuth,
    client: ClientDep,
    idempotency_key: KeyHeader = None,
) -> InvoiceDetail:
    """Raise an invoice from a milestone or an ad hoc amount. The server builds it from the booking
    and the database works out the totals. A repeated Idempotency-Key returns the first one
    (200)."""
    detail, created = await service.create_invoice(
        auth, project_id, data, _key(idempotency_key), client
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return detail


@router.post(
    "/invoices/actions", response_model=ActionResult, dependencies=[Invoicer], responses=CONFLICT
)
async def invoice_actions(
    project_id: uuid.UUID,
    data: InvoiceAction,
    service: BillingDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ActionResult:
    """Void (with a reason, only while nothing is received) or send a reminder, for one or many."""
    return await service.invoice_action(auth, project_id, data, client)


@router.post(
    "/invoices/{invoice_id}/apply-advance",
    response_model=InvoiceDetail,
    dependencies=[Payer],
    responses=CONFLICT,
)
async def apply_advance(
    project_id: uuid.UUID,
    invoice_id: uuid.UUID,
    service: BillingDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> InvoiceDetail:
    """Pay the invoice from the buyer's advance, oldest payment first, up to its balance. A repeat
    finds nothing left to apply (409)."""
    return await service.apply_advance(auth, project_id, invoice_id, client)


# --- payments -------------------------------------------------------------------------------------


def payment_filters(
    booking_id: uuid.UUID | None = None,
    mode: Literal["cash", "cheque", "bank_transfer", "upi", "card", "demand_draft", "home_loan"]
    | None = None,
    status_: Annotated[Literal["recorded", "bounced", "void"] | None, Query(alias="status")] = None,
    unallocated: bool | None = None,
    date_from: DateFrom = None,
    date_to: DateTo = None,
) -> PaymentFilters:
    return PaymentFilters(
        booking_id=booking_id,
        mode=mode,
        status=status_,
        unallocated=unallocated,
        date_from=date_from,
        date_to=date_to,
    )


PaymentFiltersDep = Annotated[PaymentFilters, Depends(payment_filters)]


class PaymentAccountIn(BaseModel):
    bank_account_id: uuid.UUID


@router.get("/payments", response_model=PaymentPage, dependencies=[Viewer])
async def list_payments(
    project_id: uuid.UUID,
    service: BillingDep,
    auth: CurrentAuth,
    filters: PaymentFiltersDep,
    cursor: Cursor = None,
    limit: Limit = 20,
) -> PaymentPage:
    return await service.list_payments(auth, project_id, filters, cursor=cursor, limit=limit)


@router.post(
    "/payments",
    response_model=PaymentRow,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Payer],
    responses=CONFLICT,
)
async def record_payment(
    project_id: uuid.UUID,
    data: PaymentCreate,
    response: Response,
    service: BillingDep,
    auth: CurrentAuth,
    client: ClientDep,
    idempotency_key: KeyHeader = None,
) -> PaymentRow:
    """Record money received, with optional allocations. Needs an Idempotency-Key. The same cheque
    or
    UTR cannot be recorded twice for a project. Anything but cash names the bank account it was paid
    into: without it the money cannot be reconciled."""
    # Checked here and not in the service: booking amounts and payment evidence have no account yet.
    if data.mode != "cash" and data.bank_account_id is None:
        raise UnprocessableError("Choose the bank account the money was paid into.")
    row, created = await service.record_payment(
        auth, project_id, data, _key(idempotency_key), client
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return row


@router.post(
    "/payments/actions", response_model=PaymentRow, dependencies=[Payer], responses=CONFLICT
)
async def payment_actions(
    project_id: uuid.UUID,
    data: PaymentAction,
    service: BillingDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> PaymentRow:
    """Allocate, deallocate, bounce or void. Bouncing or voiding first voids the allocations, so the
    invoices it paid reopen, in one transaction."""
    return await service.payment_action(auth, project_id, data, client)


@router.put(
    "/payments/{payment_id}/bank-account",
    response_model=PaymentRow,
    dependencies=[Payer],
    responses=CONFLICT,
)
async def set_payment_account(
    project_id: uuid.UUID,
    payment_id: uuid.UUID,
    data: PaymentAccountIn,
    service: BillingDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> PaymentRow:
    """Add the bank account to a receipt that was recorded without one."""
    return await service.set_payment_account(
        auth, project_id, payment_id, data.bank_account_id, client
    )


@router.get(
    "/payments/{payment_id}/receipt",
    dependencies=[Viewer],
    responses={200: {"content": {"application/pdf": {}}}, **CONFLICT},
)
async def payment_receipt(
    project_id: uuid.UUID,
    payment_id: uuid.UUID,
    service: BillingDep,
    auth: CurrentAuth,
    storage: LogoStorageDep,
) -> Response:
    """The receipt for the buyer, as a PDF. A bounced or void payment has none (409)."""
    name, pdf = await service.payment_receipt(auth, project_id, payment_id, storage)
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


# --- a booking's money ----------------------------------------------------------------------------


@router.get("/finance/bookings", response_model=list[BookingPick], dependencies=[Viewer])
async def find_bookings(
    project_id: uuid.UUID,
    service: BillingDep,
    auth: CurrentAuth,
    q: Annotated[str | None, Query(max_length=60)] = None,
    include_cancelled: bool = False,
    limit: Annotated[int, Query(ge=1, le=20)] = 10,
) -> list[BookingPick]:
    """Find a booking for the raise and record drawers, by the buyer's name, phone or email, the
    flat or the booking number. (Sales will have its own booking list; this is the small picker
    until then.)"""
    return await service.search_bookings(
        auth,
        project_id,
        q=(q or "").strip() or None,
        include_cancelled=include_cancelled,
        limit=limit,
    )


@router.get("/bookings/{booking_id}/finance", response_model=BookingFinance, dependencies=[Viewer])
async def booking_finance(
    project_id: uuid.UUID, booking_id: uuid.UUID, service: BillingDep, auth: CurrentAuth
) -> BookingFinance:
    return await service.booking_finance(auth, project_id, booking_id)


@router.post(
    "/bookings/{booking_id}/payment-plan",
    response_model=list[BookingMilestoneOut],
    dependencies=[Manager],
    responses=CONFLICT,
)
async def apply_payment_plan(
    project_id: uuid.UUID,
    booking_id: uuid.UUID,
    data: ApplyPlan,
    service: BillingDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> list[BookingMilestoneOut]:
    """Copy a plan onto a booking (or rewrite its schedule after a repricing)."""
    return await service.apply_plan(auth, project_id, booking_id, data, client)


@router.post(
    "/bookings/{booking_id}/settlement",
    response_model=SettlementOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def create_settlement(
    project_id: uuid.UUID,
    booking_id: uuid.UUID,
    data: SettlementCreate,
    service: BillingDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> SettlementOut:
    return await service.create_settlement(auth, project_id, booking_id, data, client)


@router.get(
    "/bookings/{booking_id}/settlement", response_model=SettlementOut, dependencies=[Viewer]
)
async def get_settlement(
    project_id: uuid.UUID, booking_id: uuid.UUID, service: BillingDep, auth: CurrentAuth
) -> SettlementOut:
    return await service.settlement_for(auth, project_id, booking_id)


@router.post(
    "/milestones/actions", response_model=ActionResult, dependencies=[Manager], responses=CONFLICT
)
async def milestone_actions(
    project_id: uuid.UUID,
    data: MilestoneAction,
    service: BillingDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ActionResult:
    """Complete the milestones that wait for a construction stage. Completing raises the invoice."""
    return await service.complete_milestones(auth, project_id, data, client)


# --- plans, heads, accounts, completion -----------------------------------------------------------


@router.get("/payment-plans", response_model=list[PlanOut], dependencies=[Viewer])
async def list_plans(
    project_id: uuid.UUID,
    request: Request,
    response: Response,
    service: BillingDep,
    auth: CurrentAuth,
) -> Any:
    return _etag(request, response, await service.list_plans(auth, project_id))


@router.post(
    "/payment-plans",
    response_model=PlanOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def create_plan(
    project_id: uuid.UUID,
    data: PlanCreate,
    service: BillingDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> PlanOut:
    return await service.create_plan(auth, project_id, data, client)


@router.patch(
    "/payment-plans/{plan_id}", response_model=PlanOut, dependencies=[Manager], responses=CONFLICT
)
async def update_plan(
    project_id: uuid.UUID,
    plan_id: uuid.UUID,
    data: PlanUpdate,
    service: BillingDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> PlanOut:
    return await service.update_plan(auth, project_id, plan_id, data, client)


@router.post(
    "/payment-plans/{plan_id}/stages/{seq}/complete",
    response_model=ActionResult,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def complete_stage(
    project_id: uuid.UUID,
    plan_id: uuid.UUID,
    seq: Annotated[int, Path(ge=1, le=30)],
    data: StageComplete,
    service: BillingDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ActionResult:
    """A construction stage of the plan is reached (for a tower's plan, the tower's stage): every
    live booking on the plan is billed for it, and bookings made later are billed at once."""
    return await service.complete_stage(auth, project_id, plan_id, seq, data, client)


@router.get("/expense-heads", response_model=list[HeadOut], dependencies=[Viewer])
async def list_heads(project_id: uuid.UUID, service: LedgerDep, auth: CurrentAuth) -> list[HeadOut]:
    return await service.list_heads(auth)


@router.post(
    "/expense-heads",
    response_model=HeadOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def create_head(
    project_id: uuid.UUID,
    data: HeadCreate,
    service: LedgerDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> HeadOut:
    return await service.create_head(auth, data, client)


@router.get("/bank-accounts", response_model=list[BankAccountOut], dependencies=[Viewer])
async def list_bank_accounts(
    project_id: uuid.UUID, service: LedgerDep, auth: CurrentAuth
) -> list[BankAccountOut]:
    return await service.list_bank_accounts(auth, project_id)


@router.post(
    "/bank-accounts",
    response_model=BankAccountOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def create_bank_account(
    project_id: uuid.UUID,
    data: BankAccountCreate,
    service: LedgerDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> BankAccountOut:
    return await service.create_bank_account(auth, project_id, data, client)


@router.get("/completion-snapshots", response_model=list[CompletionOut], dependencies=[Viewer])
async def list_completions(
    project_id: uuid.UUID, service: LedgerDep, auth: CurrentAuth
) -> list[CompletionOut]:
    return await service.list_completions(auth, project_id)


@router.post(
    "/completion-snapshots",
    response_model=CompletionOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def create_completion(
    project_id: uuid.UUID,
    data: CompletionCreate,
    service: LedgerDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> CompletionOut:
    """How far construction has got as of a date: the input revenue is worked out from."""
    return await service.create_completion(auth, project_id, data, client)


# --- expenses and investments ---------------------------------------------------------------------


def expense_filters(
    head_id: uuid.UUID | None = None,
    date_from: DateFrom = None,
    date_to: DateTo = None,
    voided: bool | None = None,
) -> ExpenseFilters:
    return ExpenseFilters(head_id=head_id, date_from=date_from, date_to=date_to, voided=voided)


@router.get("/expenses", response_model=ExpensePage, dependencies=[Viewer])
async def list_expenses(
    project_id: uuid.UUID,
    service: LedgerDep,
    auth: CurrentAuth,
    filters: Annotated[ExpenseFilters, Depends(expense_filters)],
    cursor: Cursor = None,
    limit: Limit = 20,
) -> ExpensePage:
    return await service.list_expenses(auth, project_id, filters, cursor=cursor, limit=limit)


@router.post(
    "/expenses",
    response_model=ExpenseRow,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Spender],
    responses=CONFLICT,
)
async def create_expense(
    project_id: uuid.UUID,
    data: ExpenseCreate,
    response: Response,
    service: LedgerDep,
    auth: CurrentAuth,
    client: ClientDep,
    idempotency_key: KeyHeader = None,
) -> ExpenseRow:
    row, created = await service.create_expense(
        auth, project_id, data, _key(idempotency_key), client
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return row


@router.post(
    "/expenses/actions", response_model=ActionResult, dependencies=[Spender], responses=CONFLICT
)
async def expense_actions(
    project_id: uuid.UUID,
    data: VoidAction,
    service: LedgerDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ActionResult:
    return await service.void_expenses(auth, project_id, data, client)


@router.get("/investments", response_model=InvestmentPage, dependencies=[Viewer])
async def list_investments(
    project_id: uuid.UUID,
    service: LedgerDep,
    auth: CurrentAuth,
    kind: Literal["equity", "loan"] | None = None,
    date_from: DateFrom = None,
    date_to: DateTo = None,
    voided: bool | None = None,
    cursor: Cursor = None,
    limit: Limit = 20,
) -> InvestmentPage:
    return await service.list_investments(
        auth,
        project_id,
        kind=kind,
        date_from=date_from,
        date_to=date_to,
        voided=voided,
        cursor=cursor,
        limit=limit,
    )


@router.post(
    "/investments",
    response_model=InvestmentRow,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Spender],
    responses=CONFLICT,
)
async def create_investment(
    project_id: uuid.UUID,
    data: InvestmentCreate,
    response: Response,
    service: LedgerDep,
    auth: CurrentAuth,
    client: ClientDep,
    idempotency_key: KeyHeader = None,
) -> InvestmentRow:
    row, created = await service.create_investment(
        auth, project_id, data, _key(idempotency_key), client
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return row


@router.post(
    "/investments/actions", response_model=ActionResult, dependencies=[Spender], responses=CONFLICT
)
async def investment_actions(
    project_id: uuid.UUID,
    data: VoidAction,
    service: LedgerDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ActionResult:
    return await service.void_investments(auth, project_id, data, client)


# --- cash flow and profit and loss ----------------------------------------------------------------


@router.get("/cash-flow", response_model=CashFlowOut, dependencies=[Viewer])
async def cash_flow(
    project_id: uuid.UUID,
    service: ReportDep,
    auth: CurrentAuth,
    date_from: DateFrom = None,
    date_to: DateTo = None,
    granularity: Granularity = "month",
) -> CashFlowOut:
    """Invested, inflow, outflow and cash in hand, the series, the outflow by head and the expected
    inflow: one response, worked out from the records."""
    return await service.cash_flow(
        auth, project_id, date_from=date_from, date_to=date_to, granularity=granularity
    )


@router.get("/profit-loss", response_model=ProfitLossOut, dependencies=[Viewer])
async def profit_loss(
    project_id: uuid.UUID,
    service: ReportDep,
    auth: CurrentAuth,
    date_from: DateFrom = None,
    date_to: DateTo = None,
) -> ProfitLossOut:
    return await service.profit_loss(auth, project_id, date_from=date_from, date_to=date_to)


# --- bank reconciliation --------------------------------------------------------------------------


@router.get(
    "/bank-accounts/{account_id}/reconciliation",
    response_model=ReconciliationOut,
    dependencies=[Viewer],
)
async def reconciliation(
    project_id: uuid.UUID,
    account_id: uuid.UUID,
    service: ReconDep,
    auth: CurrentAuth,
    month: date,
    tab: Literal["to_review", "matched", "all"] = "to_review",
) -> ReconciliationOut:
    return await service.reconciliation(auth, project_id, account_id, month, tab)


@router.post("/bank-statements", response_model=StatementReport, dependencies=[Reconciler])
async def upload_statement(
    project_id: uuid.UUID,
    request: Request,
    service: ReconDep,
    auth: CurrentAuth,
    client: ClientDep,
    bank_account_id: uuid.UUID,
    dry_run: bool = True,
    x_file_name: Annotated[str | None, Header()] = None,
) -> StatementReport:
    """Send the CSV as the request body (``Content-Type: text/csv``). ``dry_run=true`` (the default)
    checks every row and writes nothing; ``dry_run=false`` adds the new lines, all or nothing."""
    if (request.headers.get("content-type") or "").split(";")[0].strip().lower() not in {
        "text/csv",
        "application/csv",
    }:
        raise UnprocessableError("Send the statement as text/csv.")
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BYTES:
        raise UnprocessableError("The file is larger than 5 MB.")
    body = bytearray()
    async for chunk in request.stream():  # streamed, and stopped as soon as it is too big
        body.extend(chunk)
        if len(body) > MAX_BYTES:
            raise UnprocessableError("The file is larger than 5 MB.")
    return await service.upload_statement(
        auth,
        project_id,
        bank_account_id,
        file_name=unquote(x_file_name or "statement.csv"),
        raw=bytes(body),
        dry_run=dry_run,
        client=client,
    )


@router.post(
    "/reconciliation/actions",
    response_model=ReconResult,
    dependencies=[Reconciler],
    responses=CONFLICT,
)
async def reconciliation_actions(
    project_id: uuid.UUID,
    data: ReconAction,
    service: ReconDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ReconResult:
    return await service.action(auth, project_id, data, client)


@router.post(
    "/reconciliation/periods/actions",
    response_model=PeriodOut,
    dependencies=[Closer],
    responses=CONFLICT,
)
async def period_actions(
    project_id: uuid.UUID,
    data: PeriodAction,
    service: ReconDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> PeriodOut:
    """Close a month (every line matched and the difference explained) or reopen it with a
    reason."""
    return await service.period_action(auth, project_id, data, client)


router.include_router(automation_ops_router)
