"""HTTP only for outreach.

Under ``/api/v1/projects/{project_id}``:
- consents: ``GET`` needs ``sales:view`` and a lead the caller may open; ``PUT`` needs
  ``sales:edit`` (and the same lead visibility).
- templates: seeing and previewing need ``marketing:view``; changing needs ``marketing:campaign``.
- a campaign's send needs ``marketing:campaign``; its messages need ``marketing:view`` (lead names
  follow the leads visibility rules).

``/api/v1/unsubscribe/{token}`` is public (the link in every campaign email): no sign-in, rate
limited, and it answers with the project's name only.
"""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, status

from app.api.deps import EmailSenderDep, SessionDep
from app.core.errors import ErrorResponse
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import ClientDep, CurrentAuth, SettingsDep, require_permission
from app.modules.outreach.consents import ConsentService, UnsubscribeService
from app.modules.outreach.rendering import LINK_PATTERN
from app.modules.outreach.schemas import (
    Channel,
    ConsentsOut,
    ConsentUpdate,
    MessagesPage,
    MessageStatus,
    PreviewOut,
    PreviewRequest,
    SendRequest,
    SendResult,
    TemplateChannel,
    TemplateCreate,
    TemplateOut,
    TemplateUpdate,
    UnsubscribeOut,
)
from app.modules.outreach.sending import SendService
from app.modules.outreach.templates import TemplateService

ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}

SalesViewer = require_permission("sales:view")
SalesEditor = require_permission("sales:edit")
Viewer = require_permission("marketing:view")
Manager = require_permission("marketing:campaign")


def consent_service(session: SessionDep) -> ConsentService:
    return ConsentService(session)


def template_service(session: SessionDep) -> TemplateService:
    return TemplateService(session)


def send_service(session: SessionDep, settings: SettingsDep, sender: EmailSenderDep) -> SendService:
    return SendService(session, settings, sender)


Consents = Annotated[ConsentService, Depends(consent_service)]
Templates = Annotated[TemplateService, Depends(template_service)]
Sending = Annotated[SendService, Depends(send_service)]

projects = APIRouter(prefix="/projects/{project_id}", tags=["outreach"], responses=ERRORS)


# --- consents ------------------------------------------------------------------------------------


@projects.get("/leads/{lead_id}/consents", response_model=ConsentsOut, dependencies=[SalesViewer])
async def get_consents(
    project_id: uuid.UUID, lead_id: uuid.UUID, service: Consents, auth: CurrentAuth
) -> ConsentsOut:
    """Every channel, in the same order: a null status means nobody asked yet."""
    return await service.get(auth, project_id, lead_id)


@projects.put(
    "/leads/{lead_id}/consents",
    response_model=ConsentsOut,
    dependencies=[SalesEditor],
    responses=CONFLICT,
)
async def put_consent(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    data: ConsentUpdate,
    service: Consents,
    auth: CurrentAuth,
    client: ClientDep,
) -> ConsentsOut:
    """One channel at a time; ``status`` null clears it. Written to the lead's activity log."""
    return await service.put(auth, client, project_id, lead_id, data)


# --- templates -----------------------------------------------------------------------------------


@projects.get("/message-templates", response_model=Page[TemplateOut], dependencies=[Viewer])
async def list_templates(
    project_id: uuid.UUID,
    service: Templates,
    auth: CurrentAuth,
    page: PageQuery,
    channel: TemplateChannel | None = None,
    archived: bool = False,
    q: Annotated[str | None, Query(max_length=80)] = None,
) -> Page[TemplateOut]:
    """By name. Archived templates only with ``archived=true``."""
    return await service.find(
        auth,
        project_id,
        channel=channel,
        archived=archived,
        q=(q or "").strip() or None,
        page=page,
    )


@projects.post(
    "/message-templates",
    response_model=TemplateOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def create_template(
    project_id: uuid.UUID,
    data: TemplateCreate,
    service: Templates,
    auth: CurrentAuth,
    client: ClientDep,
) -> TemplateOut:
    """Placeholders: {first_name}, {last_name}, {project_name}, {owner_name}; others are refused."""
    return await service.create(auth, client, project_id, data)


@projects.post("/message-templates/preview", response_model=PreviewOut, dependencies=[Viewer])
async def preview_template(
    project_id: uuid.UUID, data: PreviewRequest, service: Templates, auth: CurrentAuth
) -> PreviewOut:
    """The text as a lead would get it: with ``lead_id``, that lead's values (if the caller may
    open the lead); otherwise sample ones. Saves nothing."""
    return await service.preview(auth, project_id, data)


@projects.get("/message-templates/{template_id}", response_model=TemplateOut, dependencies=[Viewer])
async def get_template(
    project_id: uuid.UUID, template_id: uuid.UUID, service: Templates, auth: CurrentAuth
) -> TemplateOut:
    return await service.get(auth, project_id, template_id)


@projects.patch(
    "/message-templates/{template_id}",
    response_model=TemplateOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def update_template(
    project_id: uuid.UUID,
    template_id: uuid.UUID,
    data: TemplateUpdate,
    service: Templates,
    auth: CurrentAuth,
    client: ClientDep,
) -> TemplateOut:
    """Needs the ``version`` it was based on. ``archived`` archives or restores it."""
    return await service.update(auth, client, project_id, template_id, data)


# --- sending -------------------------------------------------------------------------------------


@projects.post(
    "/lead-campaigns/{campaign_id}/send",
    response_model=SendResult,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def send_campaign(
    project_id: uuid.UUID,
    campaign_id: uuid.UUID,
    data: SendRequest,
    service: Sending,
    auth: CurrentAuth,
    client: ClientDep,
) -> SendResult:
    """Running engagement campaigns only, to their fixed members. ``dry_run`` writes nothing."""
    return await service.send(auth, client, project_id, campaign_id, data)


@projects.get(
    "/lead-campaigns/{campaign_id}/messages", response_model=MessagesPage, dependencies=[Viewer]
)
async def campaign_messages(
    project_id: uuid.UUID,
    campaign_id: uuid.UUID,
    service: Sending,
    auth: CurrentAuth,
    status_: Annotated[MessageStatus | None, Query(alias="status")] = None,
    channel: Channel | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> MessagesPage:
    """Counts by channel and status, and the messages newest first (``next_cursor`` pages on)."""
    return await service.messages(
        auth, project_id, campaign_id, status=status_, channel=channel, limit=limit, cursor=cursor
    )


# --- unsubscribe (public) ------------------------------------------------------------------------

public = APIRouter(
    prefix="/unsubscribe",
    tags=["unsubscribe"],
    responses={404: {"model": ErrorResponse}, 429: {"model": ErrorResponse}},
)
Token = Annotated[str, Path(pattern=LINK_PATTERN)]


@public.get("/{token}", response_model=UnsubscribeOut)
async def check_unsubscribe(
    token: Token, session: SessionDep, settings: SettingsDep, client: ClientDep
) -> UnsubscribeOut:
    """What the link does: whose emails stop, and whether they already have."""
    return await UnsubscribeService(session, settings).check(token, client.ip)


@public.post("/{token}", response_model=UnsubscribeOut)
async def unsubscribe(
    token: Token, session: SessionDep, settings: SettingsDep, client: ClientDep
) -> UnsubscribeOut:
    """Records the email opt-out. Safe to repeat."""
    return await UnsubscribeService(session, settings).unsubscribe(token, client.ip)


router = APIRouter()
router.include_router(projects)
router.include_router(public)
