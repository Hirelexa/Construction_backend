"""HTTP only: collections (RC2): payment rules, billing batches, payment evidence, a buyer's
position, ageing, follow-ups, loans and refunds. The rules are in the ``rcv_*`` services."""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from app.api.deps import SessionDep
from app.core import planning_contract as c
from app.core.storage import document_storage
from app.modules.auth.dependencies import ModuleCaller, SettingsDep, require_module_caller
from app.modules.finance.rcv_billing import BillingService, PlanRulesService
from app.modules.finance.rcv_credit import LoanService, RefundService
from app.modules.finance.rcv_evidence import EvidenceService
from app.modules.finance.rcv_position import PositionService
from app.modules.finance.rcv_release import (
    Rc432ReleaseConditionInput,
    Rc432ReleaseRule,
    Rc432ReleaseRulePage,
    list_release_rules,
    set_release_condition,
)
from app.modules.planhub.interface import STANDARD_ERRORS, Cursor, IdemKey, Limit, respond

router = APIRouter(prefix="/projects/{project_id}", tags=["collections"], responses=STANDARD_ERRORS)


FinanceView = require_module_caller("crm", "finance:view")
Invoicer = require_module_caller("crm", "finance:invoice")
RulesView = require_module_caller("crm", "billing_rules:view")
RulesCreate = require_module_caller("crm", "billing_rules:create")
RulesEdit = require_module_caller("crm", "billing_rules:edit")
BillingAct = require_module_caller("crm", "billing:action")
EvidenceView = require_module_caller("crm", "payment_evidence:view")
EvidenceCreate = require_module_caller("crm", "payment_evidence:create")
EvidenceAct = require_module_caller("crm", "payment_evidence:action")
CollectionsView = require_module_caller("crm", "collections:view")
CollectionsCreate = require_module_caller("crm", "collections:create")
CollectionsAct = require_module_caller("crm", "collections:action")
LoansView = require_module_caller("crm", "loans:view")
LoansCreate = require_module_caller("crm", "loans:create")
LoansAct = require_module_caller("crm", "loans:action")
LoansRequest = require_module_caller("crm", "loans:request")
RefundsView = require_module_caller("crm", "refunds:view")
RefundsCreate = require_module_caller("crm", "refunds:create")
RefundsAct = require_module_caller("crm", "refunds:action")


def _rules(session: SessionDep) -> PlanRulesService:
    return PlanRulesService(session)


def _billing(session: SessionDep) -> BillingService:
    return BillingService(session)


def _evidence(session: SessionDep, settings: SettingsDep) -> EvidenceService:
    return EvidenceService(session, settings)


def _position(session: SessionDep, settings: SettingsDep) -> PositionService:
    return PositionService(session, document_storage(settings))


def _loans(session: SessionDep) -> LoanService:
    return LoanService(session)


def _refunds(session: SessionDep) -> RefundService:
    return RefundService(session)


Rules = Annotated[PlanRulesService, Depends(_rules)]
Billing = Annotated[BillingService, Depends(_billing)]
Evidence = Annotated[EvidenceService, Depends(_evidence)]
Position = Annotated[PositionService, Depends(_position)]
Loans = Annotated[LoanService, Depends(_loans)]
Refunds = Annotated[RefundService, Depends(_refunds)]
Caller = ModuleCaller


# --- payment plan version and rules ---------------------------------------------------------------


@router.get(
    "/payment-plans/{plan_id}/version",
    response_model=c.PaymentPlanVersion,
    operation_id="getPaymentPlanVersion",
)
async def payment_plan_version(
    project_id: uuid.UUID,
    plan_id: uuid.UUID,
    service: Rules,
    caller: Annotated[Caller, FinanceView],
) -> c.PaymentPlanVersion:
    return await service.version(caller, project_id, plan_id)


@router.get(
    "/payment-milestone-mappings",
    response_model=c.MappingPage,
    operation_id="listPaymentRules",
    openapi_extra={"x-permission": "billing_rules:view"},
)
async def list_payment_rules(
    project_id: uuid.UUID,
    service: Rules,
    caller: Annotated[Caller, RulesView],
    cursor: Cursor = None,
    limit: Limit = 50,
    payment_plan_id: uuid.UUID | None = None,
) -> c.MappingPage:
    return await service.list_rules(
        caller, project_id, cursor=cursor, limit=limit, payment_plan_id=payment_plan_id
    )


@router.get(
    "/payment-release-rules",
    response_model=Rc432ReleaseRulePage,
    operation_id="rc432ListReleaseRules",
    openapi_extra={"x-permission": "billing_rules:view"},
)
async def rc432_list_release_rules(
    project_id: uuid.UUID,
    session: SessionDep,
    caller: Annotated[Caller, RulesView],
    cursor: Cursor = None,
    limit: Limit = 50,
) -> Rc432ReleaseRulePage:
    return await list_release_rules(session, caller, project_id, cursor=cursor, limit=limit)


@router.put(
    "/payment-release-rules/{id}",
    response_model=Rc432ReleaseRule,
    operation_id="rc432SetReleaseCondition",
    openapi_extra={"x-permission": "billing_rules:edit"},
)
async def rc432_set_release_condition(
    project_id: uuid.UUID,
    id: uuid.UUID,
    body: Rc432ReleaseConditionInput,
    session: SessionDep,
    caller: Annotated[Caller, RulesEdit],
) -> Rc432ReleaseRule:
    return await set_release_condition(session, caller, project_id, id, body)


@router.post(
    "/payment-milestone-mappings",
    response_model=c.Mapping,
    status_code=201,
    operation_id="createPaymentRule",
    openapi_extra={"x-permission": "billing_rules:create"},
)
async def create_payment_rule(
    project_id: uuid.UUID,
    body: c.MappingDraft,
    service: Rules,
    caller: Annotated[Caller, RulesCreate],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.create(caller, project_id, body, idempotency_key))


@router.get(
    "/payment-milestone-mappings/{id}",
    response_model=c.Mapping,
    operation_id="getPaymentRule",
    openapi_extra={"x-permission": "billing_rules:view"},
)
async def get_payment_rule(
    project_id: uuid.UUID,
    id: uuid.UUID,
    service: Rules,
    caller: Annotated[Caller, RulesView],
) -> c.Mapping:
    return await service.get(caller, project_id, id)


@router.patch(
    "/payment-milestone-mappings/{id}",
    response_model=c.Mapping,
    operation_id="updatePaymentRule",
    openapi_extra={"x-permission": "billing_rules:edit"},
)
async def update_payment_rule(
    project_id: uuid.UUID,
    id: uuid.UUID,
    body: c.MappingUpdate,
    service: Rules,
    caller: Annotated[Caller, RulesEdit],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.update(caller, project_id, id, body, idempotency_key))


# --- billing batches ------------------------------------------------------------------------------


@router.post(
    "/billing-batches/preview", response_model=c.BillingPreview, operation_id="previewBilling"
)
async def preview_billing(
    project_id: uuid.UUID,
    body: c.BillingInput,
    service: Billing,
    caller: Annotated[Caller, Invoicer],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.preview(caller, project_id, body, idempotency_key))


@router.post(
    "/billing-batches",
    response_model=c.BillingBatch,
    status_code=201,
    operation_id="createBillingBatch",
)
async def create_billing_batch(
    project_id: uuid.UUID,
    body: c.BatchCreate,
    service: Billing,
    caller: Annotated[Caller, Invoicer],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.create(caller, project_id, body, idempotency_key))


@router.get(
    "/billing-batches", response_model=c.BillingBatchPage, operation_id="listBillingBatches"
)
async def list_billing_batches(
    project_id: uuid.UUID,
    service: Billing,
    caller: Annotated[Caller, FinanceView],
    cursor: Cursor = None,
    limit: Limit = 20,
    status: c.BillingBatchStatus | None = None,
) -> c.BillingBatchPage:
    return await service.list_batches(caller, project_id, cursor=cursor, limit=limit, status=status)


@router.get("/billing-batches/{id}", response_model=c.BillingBatch, operation_id="getBillingBatch")
async def get_billing_batch(
    project_id: uuid.UUID,
    id: uuid.UUID,
    service: Billing,
    caller: Annotated[Caller, FinanceView],
) -> c.BillingBatch:
    return await service.get(caller, project_id, id)


@router.post(
    "/billing-batches/{id}/actions", response_model=c.BillingBatch, operation_id="actBilling"
)
async def act_billing(
    project_id: uuid.UUID,
    id: uuid.UUID,
    body: c.BillingAction,
    service: Billing,
    caller: Annotated[Caller, BillingAct],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.act(caller, project_id, id, body, idempotency_key))


# --- payment evidence -----------------------------------------------------------------------------


@router.get(
    "/payment-submissions", response_model=c.SubmissionPage, operation_id="listPaymentSubmissions"
)
async def list_payment_submissions(
    project_id: uuid.UUID,
    service: Evidence,
    caller: Annotated[Caller, EvidenceView],
    cursor: Cursor = None,
    limit: Limit = 50,
    booking_id: uuid.UUID | None = None,
    payment_id: uuid.UUID | None = None,
) -> c.SubmissionPage:
    return await service.list_submissions(
        caller, project_id, cursor=cursor, limit=limit, booking_id=booking_id, payment_id=payment_id
    )


@router.post(
    "/payment-submissions",
    response_model=c.Submission,
    status_code=201,
    operation_id="createPaymentSubmission",
)
async def create_payment_submission(
    project_id: uuid.UUID,
    body: c.SubmissionCreate,
    service: Evidence,
    caller: Annotated[Caller, EvidenceCreate],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.create(caller, project_id, body, idempotency_key))


@router.get(
    "/payment-submissions/{id}", response_model=c.Submission, operation_id="getPaymentSubmission"
)
async def get_payment_submission(
    project_id: uuid.UUID,
    id: uuid.UUID,
    service: Evidence,
    caller: Annotated[Caller, EvidenceView],
) -> c.Submission:
    return await service.get(caller, project_id, id)


@router.post(
    "/payment-submissions/{id}/actions",
    response_model=c.Submission,
    operation_id="actPaymentSubmission",
)
async def act_payment_submission(
    project_id: uuid.UUID,
    id: uuid.UUID,
    body: c.SubmissionAction,
    service: Evidence,
    caller: Annotated[Caller, EvidenceAct],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.act(caller, project_id, id, body, idempotency_key))


@router.get(
    "/payment-submissions/{id}/evidence", response_model=c.Document, operation_id="getEvidence"
)
async def payment_evidence(
    project_id: uuid.UUID,
    id: uuid.UUID,
    service: Evidence,
    caller: Annotated[Caller, EvidenceView],
) -> c.Document:
    return await service.evidence(caller, project_id, id)


# --- position, statement and ageing ---------------------------------------------------------------


@router.get(
    "/bookings/{booking_id}/financial-position",
    response_model=c.Position,
    operation_id="financialPosition",
)
async def financial_position(
    project_id: uuid.UUID,
    booking_id: uuid.UUID,
    service: Position,
    caller: Annotated[Caller, FinanceView],
    as_of: date,
) -> c.Position:
    return await service.position(caller, project_id, booking_id, as_of)


@router.get(
    "/bookings/{booking_id}/financial-statement",
    response_model=c.Document,
    operation_id="getStatement",
)
async def financial_statement(
    project_id: uuid.UUID,
    booking_id: uuid.UUID,
    service: Position,
    caller: Annotated[Caller, FinanceView],
    as_of: date,
) -> c.Document:
    return await service.statement(caller, project_id, booking_id, as_of)


@router.get("/receivables/ageing", response_model=c.ReceivablePage, operation_id="ageing")
async def receivables_ageing(
    project_id: uuid.UUID,
    service: Position,
    caller: Annotated[Caller, CollectionsView],
    as_of: date,
    cursor: Cursor = None,
    limit: Limit = 50,
    bucket: c.Bucket | None = None,
    tower_id: uuid.UUID | None = None,
    booking_id: uuid.UUID | None = None,
    collector_id: uuid.UUID | None = None,
    disputed: bool | None = None,
) -> c.ReceivablePage:
    return await service.ageing(
        caller,
        project_id,
        cursor=cursor,
        limit=limit,
        as_of=as_of,
        bucket=bucket,
        tower_id=tower_id,
        booking_id=booking_id,
        collector_id=collector_id,
        disputed=disputed,
    )


# --- follow-ups -----------------------------------------------------------------------------------


@router.get("/collection-followups", response_model=c.FollowupPage, operation_id="listFollowups")
async def list_followups(
    project_id: uuid.UUID,
    service: Position,
    caller: Annotated[Caller, CollectionsView],
    cursor: Cursor = None,
    limit: Limit = 50,
    invoice_id: uuid.UUID | None = None,
    owner_id: uuid.UUID | None = None,
) -> c.FollowupPage:
    return await service.list_followups(
        caller, project_id, cursor=cursor, limit=limit, invoice_id=invoice_id, owner_id=owner_id
    )


@router.post(
    "/collection-followups",
    response_model=c.Followup,
    status_code=201,
    operation_id="createFollowup",
)
async def create_followup(
    project_id: uuid.UUID,
    body: c.FollowupCreate,
    service: Position,
    caller: Annotated[Caller, CollectionsCreate],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.create(caller, project_id, body, idempotency_key))


@router.get("/collection-followups/{id}", response_model=c.Followup, operation_id="getFollowup")
async def get_followup(
    project_id: uuid.UUID,
    id: uuid.UUID,
    service: Position,
    caller: Annotated[Caller, CollectionsView],
) -> c.Followup:
    return await service.get(caller, project_id, id)


@router.post(
    "/collection-followups/{id}/actions", response_model=c.Followup, operation_id="actFollowup"
)
async def act_followup(
    project_id: uuid.UUID,
    id: uuid.UUID,
    body: c.FollowupAction,
    service: Position,
    caller: Annotated[Caller, CollectionsAct],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.act(caller, project_id, id, body, idempotency_key))


# --- loans ----------------------------------------------------------------------------------------


@router.get("/customer-loans", response_model=c.LoanPage, operation_id="listLoans")
async def list_loans(
    project_id: uuid.UUID,
    service: Loans,
    caller: Annotated[Caller, LoansView],
    cursor: Cursor = None,
    limit: Limit = 50,
    booking_id: uuid.UUID | None = None,
) -> c.LoanPage:
    return await service.list_loans(
        caller, project_id, cursor=cursor, limit=limit, booking_id=booking_id
    )


@router.post("/customer-loans", response_model=c.Loan, status_code=201, operation_id="createLoan")
async def create_loan(
    project_id: uuid.UUID,
    body: c.LoanCreate,
    service: Loans,
    caller: Annotated[Caller, LoansCreate],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.create(caller, project_id, body, idempotency_key))


@router.get("/customer-loans/{id}", response_model=c.Loan, operation_id="getLoan")
async def get_loan(
    project_id: uuid.UUID,
    id: uuid.UUID,
    service: Loans,
    caller: Annotated[Caller, LoansView],
) -> c.Loan:
    return await service.get(caller, project_id, id)


@router.post("/customer-loans/{id}/actions", response_model=c.Loan, operation_id="actLoan")
async def act_loan(
    project_id: uuid.UUID,
    id: uuid.UUID,
    body: c.LoanAction,
    service: Loans,
    caller: Annotated[Caller, LoansAct],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.act(caller, project_id, id, body, idempotency_key))


@router.post(
    "/customer-loans/{id}/disbursements",
    response_model=c.Disbursement,
    status_code=201,
    operation_id="createDisbursement",
)
async def create_disbursement(
    project_id: uuid.UUID,
    id: uuid.UUID,
    body: c.DisbursementCreate,
    service: Loans,
    caller: Annotated[Caller, LoansRequest],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.disburse(caller, project_id, id, body, idempotency_key))


# --- refunds --------------------------------------------------------------------------------------


@router.get("/refund-requests", response_model=c.RefundPage, operation_id="listRefunds")
async def list_refunds(
    project_id: uuid.UUID,
    service: Refunds,
    caller: Annotated[Caller, RefundsView],
    cursor: Cursor = None,
    limit: Limit = 50,
    payment_id: uuid.UUID | None = None,
) -> c.RefundPage:
    return await service.list_refunds(
        caller, project_id, cursor=cursor, limit=limit, payment_id=payment_id
    )


@router.post(
    "/refund-requests", response_model=c.Refund, status_code=201, operation_id="createRefund"
)
async def create_refund(
    project_id: uuid.UUID,
    body: c.RefundCreate,
    service: Refunds,
    caller: Annotated[Caller, RefundsCreate],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.create(caller, project_id, body, idempotency_key))


@router.get("/refund-requests/{id}", response_model=c.Refund, operation_id="getRefund")
async def get_refund(
    project_id: uuid.UUID,
    id: uuid.UUID,
    service: Refunds,
    caller: Annotated[Caller, RefundsView],
) -> c.Refund:
    return await service.get(caller, project_id, id)


@router.post("/refund-requests/{id}/actions", response_model=c.Refund, operation_id="actRefund")
async def act_refund(
    project_id: uuid.UUID,
    id: uuid.UUID,
    body: c.RefundAction,
    service: Refunds,
    caller: Annotated[Caller, RefundsAct],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.act(caller, project_id, id, body, idempotency_key))
