"""HTTP only: RC3 additions to collections and refunds."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, UploadFile
from fastapi.responses import JSONResponse

from app.api.deps import SessionDep
from app.core.files import MAX_MULTIPART_BYTES
from app.core.storage import document_storage
from app.modules.auth.dependencies import ModuleCaller, SettingsDep, require_module_caller
from app.modules.finance.rc3 import DisputeDocumentPage, Rc3Finance, RefundLinkPage
from app.modules.planhub.interface import STANDARD_ERRORS, Cursor, IdemKey, Limit, respond

router = APIRouter(prefix="/projects/{project_id}", tags=["rc3"], responses=STANDARD_ERRORS)
RefundView = require_module_caller("crm", "refunds:view")
CollectView = require_module_caller("crm", "collections:view")
CollectAct = require_module_caller("crm", "collections:action")


def _service(session: SessionDep, settings: SettingsDep) -> Rc3Finance:
    return Rc3Finance(session, document_storage(settings))


Service = Annotated[Rc3Finance, Depends(_service)]


@router.get("/refund-links", response_model=RefundLinkPage, operation_id="listRefundLinks")
async def list_refund_links(
    project_id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, RefundView],
    cursor: Cursor = None,
    limit: Limit = 50,
    refund_id: uuid.UUID | None = None,
    booking_id: uuid.UUID | None = None,
    payment_id: uuid.UUID | None = None,
) -> RefundLinkPage:
    return await service.refund_links(
        caller,
        project_id,
        cursor=cursor,
        limit=limit,
        refund_id=refund_id,
        booking_id=booking_id,
        payment_id=payment_id,
    )


@router.get(
    "/collection-followups/{followup_id}/documents",
    response_model=DisputeDocumentPage,
    operation_id="listDisputeDocuments",
)
async def list_dispute_documents(
    project_id: uuid.UUID,
    followup_id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, CollectView],
) -> DisputeDocumentPage:
    return await service.dispute_documents(caller, project_id, followup_id)


@router.post(
    "/collection-followups/{followup_id}/documents",
    response_model=None,
    status_code=201,
    operation_id="uploadDisputeDocument",
    responses={413: {"description": "Too large"}, 415: {"description": "Unsupported type"}},
)
async def upload_dispute_document(
    project_id: uuid.UUID,
    followup_id: uuid.UUID,
    service: Service,
    caller: Annotated[ModuleCaller, CollectAct],
    file: Annotated[UploadFile, File()],
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    raw = await file.read(MAX_MULTIPART_BYTES + 1)
    return respond(
        await service.attach_dispute_document(
            caller, project_id, followup_id, raw, file.filename, idempotency_key
        )
    )
