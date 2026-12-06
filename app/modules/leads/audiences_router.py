"""HTTP only for lists and segments, under ``/api/v1/projects/{project_id}``.

Seeing lists and segments needs ``marketing:view``; changing them needs ``marketing:campaign``.
Their members are read through the leads list (``GET /leads?list_id=`` or ``?segment_id=``), so the
leads permissions and visibility rules apply to them unchanged.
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
    require_module_permission,
)
from app.modules.leads.audiences import AudienceService
from app.modules.leads.schemas import (
    LeadAudiences,
    ListCreate,
    ListOut,
    ListUpdate,
    MembersAdded,
    MembersChange,
    MembersRemoved,
    SegmentCount,
    SegmentCreate,
    SegmentOptions,
    SegmentOut,
    SegmentPreview,
    SegmentUpdate,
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


def get_service(session: SessionDep) -> AudienceService:
    return AudienceService(session)


ServiceDep = Annotated[AudienceService, Depends(get_service)]


def _page(
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PageParams:
    return PageParams(limit=limit, offset=offset)


PageDep = Annotated[PageParams, Depends(_page)]
NameQuery = Annotated[str | None, Query(max_length=80)]

router = APIRouter(prefix="/projects/{project_id}", tags=["lists and segments"], responses=ERRORS)


# --- lists ----------------------------------------------------------------------------------------


@router.get("/lead-lists", response_model=Page[ListOut], dependencies=[Viewer])
async def list_lists(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    page: PageDep,
    q: NameQuery = None,
) -> Page[ListOut]:
    return await service.lists(auth, project_id, (q or "").strip() or None, page)


@router.post(
    "/lead-lists",
    response_model=ListOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def create_list(
    project_id: uuid.UUID,
    data: ListCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ListOut:
    return await service.create_list(auth, client, project_id, data)


@router.get("/lead-lists/{list_id}", response_model=ListOut, dependencies=[Viewer])
async def get_list(
    project_id: uuid.UUID, list_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> ListOut:
    return await service.get_list(auth, project_id, list_id)


@router.patch(
    "/lead-lists/{list_id}", response_model=ListOut, dependencies=[Manager], responses=CONFLICT
)
async def update_list(
    project_id: uuid.UUID,
    list_id: uuid.UUID,
    data: ListUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ListOut:
    """Needs the ``version`` the edit was based on (409 if someone else changed the list)."""
    return await service.update_list(auth, client, project_id, list_id, data)


@router.delete(
    "/lead-lists/{list_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def delete_list(
    project_id: uuid.UUID,
    list_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    """Removes the list and its memberships. The leads stay. 409 while a segment uses the list."""
    await service.delete_list(auth, client, project_id, list_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/lead-lists/{list_id}/members", response_model=MembersAdded, dependencies=[Manager])
async def add_members(
    project_id: uuid.UUID,
    list_id: uuid.UUID,
    data: MembersChange,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> MembersAdded:
    """Adds leads once. Leads already in the list are counted, not added again."""
    return await service.add_members(auth, client, project_id, list_id, data)


@router.post(
    "/lead-lists/{list_id}/members/remove", response_model=MembersRemoved, dependencies=[Manager]
)
async def remove_members(
    project_id: uuid.UUID,
    list_id: uuid.UUID,
    data: MembersChange,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> MembersRemoved:
    return await service.remove_members(auth, client, project_id, list_id, data)


# --- segments -------------------------------------------------------------------------------------


@router.get("/lead-segments", response_model=Page[SegmentOut], dependencies=[Viewer])
async def list_segments(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    page: PageDep,
    q: NameQuery = None,
) -> Page[SegmentOut]:
    """Each segment with its current member count, worked out now from its rules."""
    return await service.segments(auth, project_id, (q or "").strip() or None, page)


@router.get("/lead-segments/options", response_model=SegmentOptions, dependencies=[Viewer])
async def segment_options(
    project_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> SegmentOptions:
    """Values for the segment builder: the labels on the project's leads (most used first, 200)
    and its opportunity stages."""
    return await service.options(auth, project_id)


@router.get(
    "/leads/{lead_id}/audiences",
    response_model=LeadAudiences,
    dependencies=[require_module_permission("crm", "sales:view")],
)
async def lead_audiences(
    project_id: uuid.UUID, lead_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> LeadAudiences:
    """The lists the lead is in, the segments it matches now and the campaigns it is a member
    of. The lead must be one the caller may see."""
    return await service.lead_audiences(auth, project_id, lead_id)


@router.post("/lead-segments/preview", response_model=SegmentCount, dependencies=[Viewer])
async def preview_segment(
    project_id: uuid.UUID, data: SegmentPreview, service: ServiceDep, auth: CurrentAuth
) -> SegmentCount:
    """How many leads these rules match right now. Nothing is saved."""
    return await service.preview(auth, project_id, data.rules)


@router.post(
    "/lead-segments",
    response_model=SegmentOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def create_segment(
    project_id: uuid.UUID,
    data: SegmentCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> SegmentOut:
    return await service.create_segment(auth, client, project_id, data)


@router.get("/lead-segments/{segment_id}", response_model=SegmentOut, dependencies=[Viewer])
async def get_segment(
    project_id: uuid.UUID, segment_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> SegmentOut:
    return await service.get_segment(auth, project_id, segment_id)


@router.patch(
    "/lead-segments/{segment_id}",
    response_model=SegmentOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def update_segment(
    project_id: uuid.UUID,
    segment_id: uuid.UUID,
    data: SegmentUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> SegmentOut:
    return await service.update_segment(auth, client, project_id, segment_id, data)


@router.delete(
    "/lead-segments/{segment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Manager],
)
async def delete_segment(
    project_id: uuid.UUID,
    segment_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    await service.delete_segment(auth, client, project_id, segment_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
