"""HTTP only: supplement 1 to the RC2 contract (additive; the RC2 file is unchanged).

Certificates (create, revise, revoke, impact), adjustment proposals and the cash reconciliation.
Every write takes an ``Idempotency-Key`` and the ``expected_version`` it was read at.
"""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from app.api.deps import SessionDep
from app.modules.auth.dependencies import ModuleCaller, require_module_caller
from app.modules.finance.rcv_cash import CashReconciliation, CashService
from app.modules.finance.rcv_certs import (
    Adjustment,
    AdjustmentAction,
    AdjustmentPage,
    Certificate,
    CertificateAction,
    CertificateDraft,
    CertificateImpact,
    CertificatePage,
    CertificateService,
)
from app.modules.planhub.interface import STANDARD_ERRORS, Cursor, IdemKey, Limit, respond

router = APIRouter(
    prefix="/projects/{project_id}", tags=["supplement_1"], responses=STANDARD_ERRORS
)
View = require_module_caller("crm", "certification:view")
Certify = require_module_caller("crm", "certification:certify")
Adjust = require_module_caller("crm", "certification:adjust")
FinanceView = require_module_caller("crm", "finance:view")


def _certs(session: SessionDep) -> CertificateService:
    return CertificateService(session)


def _cash(session: SessionDep) -> CashService:
    return CashService(session)


Certs = Annotated[CertificateService, Depends(_certs)]
Cash = Annotated[CashService, Depends(_cash)]


@router.get(
    "/billing-certificates", response_model=CertificatePage, operation_id="listCertificates"
)
async def list_certificates(
    project_id: uuid.UUID,
    service: Certs,
    caller: Annotated[ModuleCaller, View],
    cursor: Cursor = None,
    limit: Limit = 50,
) -> CertificatePage:
    return await service.list_certificates(caller, project_id, cursor=cursor, limit=limit)


@router.post(
    "/billing-certificates",
    response_model=Certificate,
    status_code=201,
    operation_id="createCertificate",
)
async def create_certificate(
    project_id: uuid.UUID,
    body: CertificateDraft,
    service: Certs,
    caller: Annotated[ModuleCaller, Certify],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.create(caller, project_id, body, idempotency_key))


@router.post(
    "/billing-certificates/preview",
    response_model=CertificateImpact,
    operation_id="previewCertificate",
)
async def preview_certificate(
    project_id: uuid.UUID,
    body: CertificateDraft,
    service: Certs,
    caller: Annotated[ModuleCaller, View],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.preview(caller, project_id, body, idempotency_key))


@router.get("/billing-certificates/{id}", response_model=Certificate, operation_id="getCertificate")
async def get_certificate(
    project_id: uuid.UUID,
    id: uuid.UUID,
    service: Certs,
    caller: Annotated[ModuleCaller, View],
) -> Certificate:
    return await service.get(caller, project_id, id)


@router.post(
    "/billing-certificates/{id}/actions",
    response_model=Certificate,
    operation_id="actCertificate",
)
async def act_certificate(
    project_id: uuid.UUID,
    id: uuid.UUID,
    body: CertificateAction,
    service: Certs,
    caller: Annotated[ModuleCaller, View],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.act(caller, project_id, id, body, idempotency_key))


@router.get(
    "/billing-certificates/{id}/impact",
    response_model=CertificateImpact,
    operation_id="certificateImpact",
)
async def certificate_impact(
    project_id: uuid.UUID,
    id: uuid.UUID,
    service: Certs,
    caller: Annotated[ModuleCaller, View],
) -> CertificateImpact:
    return await service.impact(caller, project_id, id)


@router.get("/billing-adjustments", response_model=AdjustmentPage, operation_id="listAdjustments")
async def list_adjustments(
    project_id: uuid.UUID,
    service: Certs,
    caller: Annotated[ModuleCaller, View],
    cursor: Cursor = None,
    limit: Limit = 50,
    status: str | None = None,
) -> AdjustmentPage:
    return await service.list_adjustments(
        caller, project_id, cursor=cursor, limit=limit, status=status
    )


@router.post(
    "/billing-adjustments/{id}/actions",
    response_model=Adjustment,
    operation_id="actAdjustment",
)
async def act_adjustment(
    project_id: uuid.UUID,
    id: uuid.UUID,
    body: AdjustmentAction,
    service: Certs,
    caller: Annotated[ModuleCaller, Adjust],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    return respond(await service.act_adjustment(caller, project_id, id, body, idempotency_key))


@router.get(
    "/cash-reconciliation",
    response_model=CashReconciliation,
    operation_id="cashReconciliation",
)
async def cash_reconciliation(
    project_id: uuid.UUID,
    date_from: date,
    date_to: date,
    service: Cash,
    caller: Annotated[ModuleCaller, FinanceView],
    opening_source_id: uuid.UUID | None = None,
) -> CashReconciliation:
    return await service.reconcile(caller, project_id, date_from, date_to, opening_source_id)
