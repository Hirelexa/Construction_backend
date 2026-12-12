"""HTTP only for outreach.

Under ``/api/v1/projects/{project_id}``:
- consents: ``GET`` needs ``sales:view`` and a lead the caller may open; ``PUT`` needs
  ``sales:edit`` (and the same lead visibility).
- templates: seeing and previewing need ``marketing:view``; changing needs ``marketing:campaign``.
- a campaign's send needs ``marketing:campaign``; its messages need ``marketing:view`` (lead names
  follow the leads visibility rules).

``/api/v1/unsubscribe/{token}`` is public (the link in every campaign email): no sign-in, rate
limited, and it answers with the project's name only. ``/api/v1/links/{token}`` is public too: the
tracked link to a content item in a message (it records the first open and serves the file or
redirects to the page).
"""

import re
import uuid
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Path, Query, UploadFile, status
from fastapi.responses import RedirectResponse, StreamingResponse

from app.api.deps import EmailSenderDep, SessionDep
from app.core.errors import ErrorResponse, NotFoundError
from app.core.file_links import FileLinkOut
from app.core.pagination import Page, PageParams, PageQuery
from app.core.storage import document_storage
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    SettingsDep,
    require_module_caller,
    require_module_permission,
)
from app.modules.outreach.assets import AssetService, LinkService
from app.modules.outreach.commhub import (
    CallLogCreate,
    CallLogOut,
    CommHubHistoryItem,
    CommHubSendOut,
    CommHubSendRequest,
    CommHubService,
    TriggerCatalogOut,
)
from app.modules.outreach.consents import BulkConsentService, ConsentService, UnsubscribeService
from app.modules.outreach.rendering import LINK_PATTERN
from app.modules.outreach.scheduling import ScheduleService
from app.modules.outreach.schemas import (
    ApprovalIn,
    AssetKind,
    AssetLinkCreate,
    AssetOut,
    AssetUpdate,
    BulkConsent,
    BulkConsentOut,
    Channel,
    ConsentsOut,
    ConsentUpdate,
    LeadMessagesOut,
    MessagesPage,
    MessageStatus,
    PreviewOut,
    PreviewRequest,
    ReachPreview,
    ScheduledSendIn,
    ScheduledSendsOut,
    SendRequest,
    SendResult,
    SettingsIn,
    SettingsOut,
    TemplateChannel,
    TemplateCreate,
    TemplateOut,
    TemplateUpdate,
    UnsubscribeOut,
)
from app.modules.outreach.sending import SendService
from app.modules.outreach.templates import SettingsService, TemplateService

ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}

SalesViewer = require_module_permission("crm", "sales:view")
SalesEditor = require_module_permission("crm", "sales:edit")
Viewer = require_module_permission("crm", "marketing:view")
Manager = require_module_permission("crm", "marketing:campaign")
HubViewer = require_module_caller("crm", "marketing:view", "sales:view", any_of=True)
HubActor = require_module_caller("crm", "marketing:campaign", "sales:edit", any_of=True)


def commhub_service(session: SessionDep) -> CommHubService:
    return CommHubService(session)


def consent_service(session: SessionDep) -> ConsentService:
    return ConsentService(session)


def template_service(session: SessionDep) -> TemplateService:
    return TemplateService(session)


def send_service(session: SessionDep, settings: SettingsDep, sender: EmailSenderDep) -> SendService:
    return SendService(session, settings, sender)


def schedule_service(session: SessionDep, settings: SettingsDep) -> ScheduleService:
    return ScheduleService(session, settings)


Consents = Annotated[ConsentService, Depends(consent_service)]
Schedules = Annotated[ScheduleService, Depends(schedule_service)]
Templates = Annotated[TemplateService, Depends(template_service)]
Sending = Annotated[SendService, Depends(send_service)]
CommHub = Annotated[CommHubService, Depends(commhub_service)]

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


@projects.get(
    "/leads/{lead_id}/messages", response_model=LeadMessagesOut, dependencies=[SalesViewer]
)
async def lead_messages(
    project_id: uuid.UUID, lead_id: uuid.UUID, service: Consents, auth: CurrentAuth
) -> LeadMessagesOut:
    """What campaigns and automations sent the lead, newest first (100): channel, status, skip
    reason, campaign or automation and template. Never the text or the address."""
    return await service.messages(auth, project_id, lead_id)


@projects.post(
    "/lead-consents/bulk",
    response_model=BulkConsentOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def bulk_consent(
    project_id: uuid.UUID,
    data: BulkConsent,
    session: SessionDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> BulkConsentOut:
    """One consent for many leads (lead_ids, up to 500) or every member of a list. An opt-out
    already recorded is kept unless replace_opt_outs."""
    return await BulkConsentService(session).record(auth, client, project_id, data)


# --- sending settings ----------------------------------------------------------------------------


@projects.get("/outreach-settings", response_model=SettingsOut, dependencies=[Viewer])
async def get_outreach_settings(
    project_id: uuid.UUID, session: SessionDep, auth: CurrentAuth
) -> SettingsOut:
    """Template approval and the cost of one message per channel (version 0: never saved)."""
    return await SettingsService(session).get(auth, project_id)


@projects.put(
    "/outreach-settings", response_model=SettingsOut, dependencies=[Manager], responses=CONFLICT
)
async def put_outreach_settings(
    project_id: uuid.UUID,
    data: SettingsIn,
    session: SessionDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> SettingsOut:
    return await SettingsService(session).put(auth, client, project_id, data)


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


@projects.post(
    "/message-templates/{template_id}/approval",
    response_model=TemplateOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def decide_template(
    project_id: uuid.UUID,
    template_id: uuid.UUID,
    data: ApprovalIn,
    service: Templates,
    auth: CurrentAuth,
    client: ClientDep,
) -> TemplateOut:
    """Approve or reject. The person who last wrote the template cannot approve it."""
    return await service.decide(auth, client, project_id, template_id, data)


# --- sending -------------------------------------------------------------------------------------


@projects.post(
    "/lead-campaigns/{campaign_id}/reach-preview",
    response_model=ReachPreview,
    dependencies=[Viewer],
    responses=CONFLICT,
)
async def reach_preview(
    project_id: uuid.UUID, campaign_id: uuid.UUID, service: Sending, auth: CurrentAuth
) -> ReachPreview:
    """Per sending channel: who a send would reach now, who would be skipped and why, and the
    estimated cost. Before the start it looks at the live audience. Writes nothing."""
    return await service.reach(auth, project_id, campaign_id)


@projects.get(
    "/lead-campaigns/{campaign_id}/sends", response_model=ScheduledSendsOut, dependencies=[Viewer]
)
async def planned_sends(
    project_id: uuid.UUID, campaign_id: uuid.UUID, service: Schedules, auth: CurrentAuth
) -> ScheduledSendsOut:
    return await service.list(auth, project_id, campaign_id)


@projects.post(
    "/lead-campaigns/{campaign_id}/sends",
    response_model=ScheduledSendsOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def plan_send(
    project_id: uuid.UUID,
    campaign_id: uuid.UUID,
    data: ScheduledSendIn,
    service: Schedules,
    auth: CurrentAuth,
    client: ClientDep,
) -> ScheduledSendsOut:
    """A send at a later moment. It waits for the campaign to start; run-campaigns queues it
    when it is due."""
    return await service.plan(auth, client, project_id, campaign_id, data)


@projects.delete(
    "/lead-campaigns/{campaign_id}/sends/{send_id}",
    response_model=ScheduledSendsOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def cancel_send(
    project_id: uuid.UUID,
    campaign_id: uuid.UUID,
    send_id: uuid.UUID,
    service: Schedules,
    auth: CurrentAuth,
    client: ClientDep,
) -> ScheduledSendsOut:
    return await service.cancel(auth, client, project_id, campaign_id, send_id)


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


# --- the content library -------------------------------------------------------------------------


def asset_service(session: SessionDep, settings: SettingsDep) -> AssetService:
    return AssetService(session, document_storage(settings))


Assets = Annotated[AssetService, Depends(asset_service)]
FILE_ERRORS: dict[int | str, dict[str, Any]] = {
    **CONFLICT,
    413: {"model": ErrorResponse},
    415: {"model": ErrorResponse},
}


def _attachment(name: str, media_type: str, size: int | None) -> dict[str, str]:
    safe = re.sub(r"[^A-Za-z0-9._ -]", "_", name) or "download"
    headers = {
        "Content-Disposition": f"attachment; filename=\"{safe}\"; filename*=UTF-8''{quote(name)}",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
        "Content-Type": media_type,
    }
    if size is not None:
        headers["Content-Length"] = str(size)
    return headers


@projects.get("/campaign-assets", response_model=Page[AssetOut], dependencies=[Viewer])
async def list_assets(
    project_id: uuid.UUID,
    service: Assets,
    auth: CurrentAuth,
    archived: bool | None = False,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[AssetOut]:
    """The project's content library (``archived``: false by default; leave it out for all)."""
    return await service.list(auth, project_id, archived, PageParams(limit=limit, offset=offset))


@projects.post(
    "/campaign-assets/links",
    response_model=AssetOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def add_asset_link(
    project_id: uuid.UUID,
    data: AssetLinkCreate,
    service: Assets,
    auth: CurrentAuth,
    client: ClientDep,
) -> AssetOut:
    """A video or page kept as a link (https)."""
    return await service.add_link(auth, client, project_id, data)


@projects.post(
    "/campaign-assets/files",
    response_model=AssetOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=FILE_ERRORS,
)
async def upload_asset(
    project_id: uuid.UUID,
    service: Assets,
    auth: CurrentAuth,
    client: ClientDep,
    file: Annotated[UploadFile, File()],
    name: Annotated[str, Form(min_length=1, max_length=120)],
    kind: Annotated[AssetKind, Form()],
) -> AssetOut:
    """A brochure, floor plan, image or price list: at most 10 MB, PDF, PNG or JPEG (checked
    from the first bytes). It can be sent once the virus scan marks it clean."""
    return await service.upload(auth, client, project_id, file, name=name.strip(), kind=kind)


@projects.patch(
    "/campaign-assets/{asset_id}",
    response_model=AssetOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def update_asset(
    project_id: uuid.UUID,
    asset_id: uuid.UUID,
    data: AssetUpdate,
    service: Assets,
    auth: CurrentAuth,
    client: ClientDep,
) -> AssetOut:
    """Rename, change the kind, archive or restore. Nothing is deleted."""
    return await service.update(auth, client, project_id, asset_id, data)


@projects.get("/campaign-assets/{asset_id}/file", dependencies=[Viewer], responses=CONFLICT)
async def download_asset(
    project_id: uuid.UUID, asset_id: uuid.UUID, service: Assets, auth: CurrentAuth
) -> StreamingResponse:
    row, stream = await service.download(auth, project_id, asset_id)
    return StreamingResponse(
        stream,
        headers=_attachment(row.file_name or row.name, row.content_type or "", row.size_bytes),
    )


@projects.get(
    "/campaign-assets/{asset_id}/link",
    response_model=FileLinkOut,
    dependencies=[Viewer],
    responses=CONFLICT,
)
async def link_asset(
    project_id: uuid.UUID,
    asset_id: uuid.UUID,
    service: Assets,
    auth: CurrentAuth,
    settings: SettingsDep,
) -> FileLinkOut:
    return await service.link(
        auth, project_id, asset_id, ttl_seconds=settings.file_link_ttl_seconds
    )


links = APIRouter(
    prefix="/links",
    tags=["content links"],
    responses={404: {"model": ErrorResponse}, 429: {"model": ErrorResponse}},
)


@links.get("/{token}", response_model=None)
async def open_link(
    token: Token, session: SessionDep, settings: SettingsDep, client: ClientDep
) -> RedirectResponse | StreamingResponse:
    """Public: the tracked link to a content item in a message. Records the first open, then
    redirects to the page or serves the file."""
    storage = document_storage(settings)
    opened = await LinkService(session, settings, storage).open(token, client.ip)
    if opened.url is not None:
        return RedirectResponse(opened.url, status_code=status.HTTP_302_FOUND)
    asset = opened.asset
    if opened.stream is None:
        raise NotFoundError("This link is not valid any more.")
    return StreamingResponse(
        opened.stream,
        headers=_attachment(
            asset.file_name or asset.name, asset.content_type or "", asset.size_bytes
        ),
    )


@projects.get("/commhub/calls", response_model=Page[CallLogOut], dependencies=[HubViewer])
async def list_commhub_calls(
    project_id: uuid.UUID,
    service: CommHub,
    auth: CurrentAuth,
    page: PageQuery,
    entity_type: Annotated[str | None, Query(max_length=20)] = None,
    entity_id: uuid.UUID | None = None,
    direction: Annotated[str | None, Query(max_length=12)] = None,
    status_: Annotated[str | None, Query(alias="status", max_length=20)] = None,
) -> Page[CallLogOut]:
    return await service.list_calls(
        auth,
        project_id,
        page,
        entity_type=entity_type,
        entity_id=entity_id,
        direction=direction,
        status=status_,
    )


@projects.post(
    "/commhub/calls",
    response_model=CallLogOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[HubActor],
)
async def create_commhub_call(
    project_id: uuid.UUID,
    data: CallLogCreate,
    service: CommHub,
    auth: CurrentAuth,
    client: ClientDep,
) -> CallLogOut:
    return await service.create_call(auth, client, project_id, data)


@projects.post(
    "/commhub/send",
    response_model=CommHubSendOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[HubActor],
    responses=CONFLICT,
)
async def send_commhub_message(
    project_id: uuid.UUID,
    data: CommHubSendRequest,
    service: CommHub,
    auth: CurrentAuth,
    client: ClientDep,
) -> CommHubSendOut:
    return await service.send(auth, client, project_id, data)


@projects.get("/commhub/history", response_model=Page[CommHubHistoryItem], dependencies=[HubViewer])
async def commhub_history(
    project_id: uuid.UUID,
    service: CommHub,
    auth: CurrentAuth,
    page: PageQuery,
    entity_type: Annotated[str | None, Query(max_length=20)] = None,
    entity_id: uuid.UUID | None = None,
    channel: Annotated[str | None, Query(max_length=20)] = None,
) -> Page[CommHubHistoryItem]:
    return await service.history(
        auth, project_id, page, entity_type=entity_type, entity_id=entity_id, channel=channel
    )


@projects.get("/commhub/triggers", response_model=list[TriggerCatalogOut], dependencies=[HubViewer])
async def commhub_triggers(
    project_id: uuid.UUID,
    service: CommHub,
    auth: CurrentAuth,
) -> list[TriggerCatalogOut]:
    return await service.triggers(auth, project_id)


router = APIRouter()
router.include_router(projects)
router.include_router(public)
router.include_router(links)
