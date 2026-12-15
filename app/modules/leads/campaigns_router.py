"""HTTP only for campaigns, under ``/api/v1/projects/{project_id}``.

Seeing campaigns needs ``marketing:view``; planning and changing them needs ``marketing:campaign``.
The names offered when a lead is added (``/lead-campaigns/options``) need only ``sales:view``.
A campaign's people are read through the leads list (``GET /leads?campaign_id=``), so the leads
permissions and visibility rules apply to them unchanged. Nothing here sends a message.
"""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.pagination import Page, PageParams
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    require_any_permission,
    require_module_permission,
)
from app.modules.leads.campaigns import CampaignService
from app.modules.leads.schemas import (
    Audience,
    AudiencePreview,
    CampaignAction,
    CampaignChoice,
    CampaignCreate,
    CampaignDetail,
    CampaignKind,
    CampaignOut,
    CampaignStatus,
    CampaignUpdate,
    TrackingPreview,
    TrackingQuery,
)

ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}

Viewer = require_module_permission("crm", "marketing:view")
Manager = require_module_permission("crm", "marketing:campaign")
# The people who add leads (Pre-Sales, Sales) usually cannot open Marketing.
Chooser = require_any_permission("sales:view", "marketing:view")


def get_service(session: SessionDep) -> CampaignService:
    return CampaignService(session)


ServiceDep = Annotated[CampaignService, Depends(get_service)]


def _page(
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PageParams:
    return PageParams(limit=limit, offset=offset)


PageDep = Annotated[PageParams, Depends(_page)]

router = APIRouter(prefix="/projects/{project_id}", tags=["campaigns"], responses=ERRORS)


@router.get("/lead-campaigns", response_model=Page[CampaignOut], dependencies=[Viewer])
async def list_campaigns(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    page: PageDep,
    q: Annotated[str | None, Query(max_length=120)] = None,
    status_: Annotated[list[CampaignStatus] | None, Query(alias="status")] = None,
    kind: CampaignKind | None = None,
) -> Page[CampaignOut]:
    """Newest first. ``audience_size`` is the fixed member count once a campaign has started."""
    return await service.campaigns(
        auth,
        project_id,
        q=(q or "").strip() or None,
        statuses=list(status_ or []),
        kind=kind,
        page=page,
    )


@router.get("/lead-campaigns/options", response_model=list[CampaignChoice], dependencies=[Chooser])
async def campaign_options(
    project_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> list[CampaignChoice]:
    """The campaigns a new lead can come from, newest first: names and channels only."""
    return await service.choices(auth, project_id)


@router.post(
    "/lead-campaigns/audience-preview", response_model=AudiencePreview, dependencies=[Viewer]
)
async def preview_audience(
    project_id: uuid.UUID, data: Audience, service: ServiceDep, auth: CurrentAuth
) -> AudiencePreview:
    """Who this audience reaches right now, each person once. Nothing is saved."""
    return await service.preview(auth, project_id, data)


@router.post(
    "/lead-campaigns/tracking-preview", response_model=TrackingPreview, dependencies=[Viewer]
)
async def preview_tracking(
    project_id: uuid.UUID, data: TrackingQuery, service: ServiceDep, auth: CurrentAuth
) -> TrackingPreview:
    """Leads and Marketing spend that already carry this campaign name."""
    return await service.tracking_preview(auth, project_id, data.tracking_name)


@router.post(
    "/lead-campaigns",
    response_model=CampaignDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def create_campaign(
    project_id: uuid.UUID,
    data: CampaignCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> CampaignDetail:
    return await service.create(auth, client, project_id, data)


@router.get("/lead-campaigns/{campaign_id}", response_model=CampaignDetail, dependencies=[Viewer])
async def get_campaign(
    project_id: uuid.UUID, campaign_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> CampaignDetail:
    """The campaign with its results now and its audience's lists and segments by name."""
    return await service.get(auth, project_id, campaign_id)


@router.patch(
    "/lead-campaigns/{campaign_id}",
    response_model=CampaignDetail,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def update_campaign(
    project_id: uuid.UUID,
    campaign_id: uuid.UUID,
    data: CampaignUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> CampaignDetail:
    """Needs the ``version`` it was based on. Which fields can change depends on the status."""
    return await service.update(auth, client, project_id, campaign_id, data)


@router.delete(
    "/lead-campaigns/{campaign_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def delete_campaign(
    project_id: uuid.UUID,
    campaign_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    """Only a draft or cancelled campaign."""
    await service.delete(auth, client, project_id, campaign_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/lead-campaigns/{campaign_id}/actions",
    response_model=CampaignDetail,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def campaign_action(
    project_id: uuid.UUID,
    campaign_id: uuid.UUID,
    data: CampaignAction,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> CampaignDetail:
    """Schedule, start (fixes an engagement campaign's audience), complete or cancel."""
    return await service.act(auth, client, project_id, campaign_id, data)
