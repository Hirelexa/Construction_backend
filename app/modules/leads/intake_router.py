"""The public intake endpoint. It is deliberately outside the signed-in API: the caller proves who
it is with an ``X-Intake-Key``, which is bound to one source in one project. Nothing else on the API
accepts an intake key, and the request cannot choose its project, source or organization.
"""

from typing import Annotated, Any

from fastapi import APIRouter, Header, Path, Request
from fastapi.responses import JSONResponse

from app.api.deps import SessionDep
from app.core.errors import AppError, ErrorResponse
from app.modules.auth.dependencies import SettingsDep
from app.modules.leads.intake import MAX_BODY_BYTES, IntakeService, PublicFormService
from app.modules.leads.schemas import IntakeResult, PublicFormOut, PublicFormSubmitResult

router = APIRouter(
    prefix="/intake",
    tags=["intake"],
    responses={
        401: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        413: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        429: {"model": ErrorResponse},
    },
)

FormToken = Annotated[str, Path(pattern=r"^frm_[A-Za-z0-9_-]{8,60}$")]


class IntakeTooLargeError(AppError):
    status_code = 413
    code = "payload_too_large"
    message = "The payload is larger than 32 KB."


@router.post(
    "/leads",
    response_model=IntakeResult,
    responses={200: {"model": IntakeResult}, 201: {"model": IntakeResult}},
)
async def intake_lead(
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    x_intake_key: Annotated[str | None, Header(max_length=200)] = None,
) -> Any:
    """201 created, 200 duplicate (or a retried ``external_id``). The body never carries the
    lead's name, phone or email, so a leaked key cannot be used to read people."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise IntakeTooLargeError
    body = bytearray()
    async for chunk in request.stream():  # stopped as soon as it is too big
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            raise IntakeTooLargeError
    service = IntakeService(
        session,
        default_region=settings.default_phone_region,
        rate_per_minute=settings.intake_rate_per_minute,
        settings=settings,
    )
    code, result = await service.receive(
        x_intake_key, bytes(body), request.client.host if request.client else None
    )
    return JSONResponse(status_code=code, content=result.model_dump(mode="json"))


@router.get("/forms/{token}", response_model=PublicFormOut)
async def get_public_form(
    token: FormToken,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
) -> PublicFormOut:
    """Public metadata for a QR/web lead capture form (no sign-in required)."""
    return await PublicFormService(session, settings).get_form(
        token, request.client.host if request.client else None
    )


@router.post(
    "/forms/{token}",
    response_model=PublicFormSubmitResult,
    responses={200: {"model": PublicFormSubmitResult}, 201: {"model": PublicFormSubmitResult}},
)
async def submit_public_form(
    token: FormToken,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
) -> Any:
    """Public submission of a QR/web lead capture form: saves lead and triggers automations."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise IntakeTooLargeError
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            raise IntakeTooLargeError
    code, result = await PublicFormService(session, settings).submit(
        token, bytes(body), request.client.host if request.client else None
    )
    return JSONResponse(status_code=code, content=result.model_dump(mode="json"))
