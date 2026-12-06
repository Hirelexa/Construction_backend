"""HTTP routes for outbound AI calls and Sarvam result webhooks."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Response, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    SettingsDep,
    require_module_permission,
)
from app.modules.voice.schemas import (
    SarvamWebhook,
    StartAiCall,
    VoiceCallDetail,
    VoiceCallOut,
    VoiceCallPage,
)
from app.modules.voice.service import VoiceCallService

router = APIRouter(tags=["voice"])

Viewer = require_module_permission("crm", "sales:view")
Editor = require_module_permission("crm", "sales:edit")
ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}


def get_service(session: SessionDep, settings: SettingsDep) -> VoiceCallService:
    return VoiceCallService(session, settings)


ServiceDep = Annotated[VoiceCallService, Depends(get_service)]


@router.post(
    "/projects/{project_id}/leads/{lead_id}/ai-calls",
    response_model=VoiceCallOut,
    responses=ERRORS,
    dependencies=[Editor],
)
async def start_ai_call(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    data: StartAiCall,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
    response: Response,
    idempotency_key: Annotated[
        str,
        Header(
            alias="Idempotency-Key",
            min_length=16,
            max_length=100,
            pattern=r"^[A-Za-z0-9._:-]+$",
        ),
    ],
) -> VoiceCallOut:
    call, replayed = await service.start(auth, client, project_id, lead_id, data, idempotency_key)
    response.status_code = status.HTTP_200_OK if replayed else status.HTTP_201_CREATED
    return VoiceCallOut.model_validate(call)


@router.get(
    "/projects/{project_id}/leads/{lead_id}/ai-calls",
    response_model=VoiceCallPage,
    responses=ERRORS,
    dependencies=[Viewer],
)
async def list_ai_calls(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> VoiceCallPage:
    return VoiceCallPage(
        items=[
            VoiceCallOut.model_validate(call)
            for call in await service.list_calls(auth, project_id, lead_id)
        ]
    )


@router.get(
    "/projects/{project_id}/leads/{lead_id}/ai-calls/{call_id}",
    response_model=VoiceCallDetail,
    responses=ERRORS,
    dependencies=[Viewer],
)
async def get_ai_call(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    call_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> VoiceCallDetail:
    call = await service.get_call(auth, project_id, lead_id, call_id)
    return VoiceCallDetail.model_validate(call)


@router.post("/webhooks/sarvam", include_in_schema=False)
async def sarvam_webhook(
    session: SessionDep,
    settings: SettingsDep,
    payload: SarvamWebhook,
    organization_id: Annotated[uuid.UUID, Query()],
    project_id: Annotated[uuid.UUID, Query()],
    call_id: Annotated[uuid.UUID, Query()],
    signature: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")],
) -> dict[str, bool | str]:
    result = await VoiceCallService(session, settings).process_webhook(
        organization_id=organization_id,
        project_id=project_id,
        call_id=call_id,
        signature=signature,
        payload=payload,
    )
    return result
