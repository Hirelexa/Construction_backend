"""HTTP only for analytics, under ``/api/v1/projects/{project_id}/analytics``. Read only.

Seeing analytics needs ``marketing:view``. The numbers are aggregates across every lead of the
project, whoever owns them, never lead rows. Another organization's project returns 404.
``from`` is included and ``to`` excluded (calendar days in the project's timezone), at most 366
days apart, the last 90 days by default. Definitions: docs/ANALYTICS.md.
"""

import uuid
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.pagination import Page, PageQuery
from app.modules.analytics.command_centre import CommandCentreOut, get_command_centre
from app.modules.analytics.schemas import (
    Attribution,
    CampaignRow,
    GroupBy,
    Interval,
    OverviewOut,
    SourcesOut,
    TrendOut,
)
from app.modules.analytics.service import AnalyticsService
from app.modules.auth.dependencies import CurrentAuth, require_module_permission

ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}
Viewer = require_module_permission("crm", "marketing:view")

router = APIRouter(
    prefix="/projects/{project_id}/analytics",
    tags=["analytics"],
    responses=ERRORS,
    dependencies=[Viewer],
)


def get_service(session: SessionDep) -> AnalyticsService:
    return AnalyticsService(session)


ServiceDep = Annotated[AnalyticsService, Depends(get_service)]
From = Annotated[date | None, Query(alias="from")]
To = Annotated[date | None, Query(alias="to")]


@router.get("/overview", response_model=OverviewOut)
async def overview(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    date_from: From = None,
    date_to: To = None,
) -> OverviewOut:
    """The funnel, spend, costs and first response time of the leads created in the period, and
    the same totals for the period of equal length just before it."""
    return await service.overview(auth, project_id, date_from=date_from, date_to=date_to)


@router.get("/sources", response_model=SourcesOut)
async def sources(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    date_from: From = None,
    date_to: To = None,
    attribution: Attribution = "first",
    group_by: GroupBy = "source",
) -> SourcesOut:
    """One row per source (or campaign name). Each lead is credited to one row, by its first
    touch (its own source) or its last touch (its latest repeat arrival), so the rows add up to
    the overview's totals."""
    return await service.sources(
        auth,
        project_id,
        date_from=date_from,
        date_to=date_to,
        attribution=attribution,
        group_by=group_by,
    )


@router.get("/trend", response_model=TrendOut)
async def trend(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    date_from: From = None,
    date_to: To = None,
    interval: Interval = "week",
) -> TrendOut:
    """Per week (from Monday) or month: leads created, how many of them qualified, visited and
    booked, and the spend dated in it. Every bucket of the period is listed, empty ones too."""
    return await service.trend(
        auth, project_id, date_from=date_from, date_to=date_to, interval=interval
    )


@router.get("/campaigns", response_model=Page[CampaignRow])
async def campaigns(
    project_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth, page: PageQuery
) -> Page[CampaignRow]:
    """The project's campaigns, newest first, each over its whole life (not limited by the
    period): its people, how far they got, its spend and what each result cost."""
    return await service.campaigns(auth, project_id, page=page)


@router.get("/command-centre", response_model=CommandCentreOut)
async def command_centre(
    project_id: uuid.UUID, session: SessionDep, auth: CurrentAuth
) -> CommandCentreOut:
    """3-Level CRM Command Centre (Management, Manager, and Executive Workday KPIs)."""
    return await get_command_centre(session, auth, project_id)
