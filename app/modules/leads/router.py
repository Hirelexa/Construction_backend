"""HTTP only: parameters in, schemas out. The rules live in the services.

Lead endpoints are under ``/api/v1/projects/{project_id}``; sources are organization-wide under
``/api/v1/lead-sources``. Every call is scoped to the caller's organization (another organization's
ids return 404) and to who may see which lead. Each endpoint keeps its own schema, permission and
limit: the sharing happens inside the repository and service, never by widening an API.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Header, Query, Request, Response, UploadFile, status
from fastapi.responses import JSONResponse, StreamingResponse

from app.api.deps import SessionDep
from app.core.errors import AppError, ErrorResponse
from app.core.files import FileStorage, content_disposition
from app.core.mailer import EmailSender, build_email_sender
from app.core.pagination import MAX_LIMIT
from app.core.storage import document_storage
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    SettingsDep,
    require_any_permission,
    require_module_permission,
)
from app.modules.leads.importer import MAX_BYTES
from app.modules.leads.repository import STAT_GROUPS, LeadFilters
from app.modules.leads.schemas import (
    MAX_BUDGET,
    MAX_CITIES,
    ActionRequest,
    ActionResult,
    ActivityCreate,
    ActivityOut,
    BotConversationItem,
    CaptureFormCreate,
    CaptureFormOut,
    CaptureFormUpdate,
    CityName,
    CreateResult,
    DraftMessageOut,
    DraftMessageRequest,
    ImportReport,
    IntakeKeyCreate,
    IntakeKeyCreated,
    LeadCreate,
    LeadDetail,
    LeadDocumentOut,
    LeadEmailCreate,
    LeadInsightsOut,
    LeadPage,
    LeadStatus,
    LeadUpdate,
    MergeRequest,
    PropertyType,
    PurchaseTimeline,
    Qualification,
    Rating,
    RuleOut,
    RulePut,
    RulesOut,
    SourceCreate,
    SourceKind,
    SourceList,
    SourceOut,
    SourceUpdate,
    StatsOut,
    SubSourceCreate,
    SubSourceOut,
    SubSourceUpdate,
)
from app.modules.leads.service import LeadService
from app.modules.leads.sources import SourceService, etag_of

ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}

Viewer = require_module_permission("crm", "sales:view")
# Sources and sub-sources are names only (no lead is in them); marketing planning needs them too.
SourceViewer = require_any_permission("sales:view", "marketing:view")
Editor = require_module_permission("crm", "sales:edit")
ViewAll = require_module_permission("crm", "sales:view_all")
Exporter = require_module_permission("crm", "sales:export")
Importer = require_module_permission("crm", "sales:import")
SourceManager = require_module_permission("crm", "sales:sources")
ChannelConnector = require_any_permission("sales:sources", "marketing:connect")
FormViewer = require_any_permission(
    "sales:view", "marketing:view", "sales:sources", "marketing:connect"
)
# Merge moves ownership, so it needs both.
Merger = require_module_permission("crm", "sales:edit", "sales:assign")


class UnsupportedMediaTypeError(AppError):
    status_code = 415
    code = "unsupported_media_type"
    message = "Send the file as text/csv."


class PayloadTooLargeError(AppError):
    status_code = 413
    code = "payload_too_large"
    message = "The file is too large."


def get_service(session: SessionDep, settings: SettingsDep) -> LeadService:
    return LeadService(session, default_region=settings.default_phone_region)


def get_source_service(session: SessionDep) -> SourceService:
    return SourceService(session)


ServiceDep = Annotated[LeadService, Depends(get_service)]
SourceServiceDep = Annotated[SourceService, Depends(get_source_service)]


def get_storage(settings: SettingsDep) -> FileStorage:
    return document_storage(settings)


def get_mailer(settings: SettingsDep) -> EmailSender:
    return build_email_sender(settings)


StorageDep = Annotated[FileStorage, Depends(get_storage)]
MailerDep = Annotated[EmailSender, Depends(get_mailer)]


def lead_filters(
    source_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    source_kind: Annotated[list[SourceKind] | None, Query()] = None,
    sub_source_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    partner_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    campaign: Annotated[str | None, Query(max_length=200)] = None,
    status: Annotated[list[LeadStatus] | None, Query()] = None,
    qualification: Annotated[list[Qualification] | None, Query()] = None,
    rating: Annotated[list[Rating] | None, Query()] = None,
    owner_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    label: Annotated[list[str] | None, Query()] = None,
    unassigned: bool = False,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    follow_up_due: bool = False,
    archived: bool = False,
    q: Annotated[str | None, Query(max_length=100)] = None,
    list_id: uuid.UUID | None = None,
    segment_id: uuid.UUID | None = None,
    budget_min: Annotated[Decimal | None, Query(gt=0, le=MAX_BUDGET)] = None,
    budget_max: Annotated[Decimal | None, Query(gt=0, le=MAX_BUDGET)] = None,
    property_type: Annotated[list[PropertyType] | None, Query()] = None,
    purchase_timeline: Annotated[list[PurchaseTimeline] | None, Query()] = None,
    city: Annotated[list[CityName] | None, Query(max_length=MAX_CITIES)] = None,
    nri: bool | None = None,
    campaign_id: uuid.UUID | None = None,
    score_min: Annotated[int | None, Query(ge=0, le=100)] = None,
    score_max: Annotated[int | None, Query(ge=0, le=100)] = None,
) -> LeadFilters:
    return LeadFilters(
        source_id=tuple(source_id or ()),
        source_kind=tuple(source_kind or ()),
        sub_source_id=tuple(sub_source_id or ()),
        partner_id=tuple(partner_id or ()),
        campaign=(campaign or "").strip() or None,
        status=tuple(status or ()),
        qualification=tuple(qualification or ()),
        rating=tuple(rating or ()),
        owner_id=tuple(owner_id or ()),
        labels=tuple(s.strip() for s in (label or ()) if s.strip()),
        unassigned=unassigned,
        created_from=created_from,
        created_to=created_to,
        follow_up_due=follow_up_due,
        archived=archived,
        q=(q or "").strip() or None,
        list_id=list_id,
        segment_id=segment_id,
        budget_min=budget_min,
        budget_max=budget_max,
        property_types=tuple(property_type or ()),
        purchase_timeline=tuple(purchase_timeline or ()),
        cities=tuple(city or ()),
        nri=nri,
        campaign_id=campaign_id,
        score_min=score_min,
        score_max=score_max,
    )


FiltersDep = Annotated[LeadFilters, Depends(lead_filters)]
GroupBy = Annotated[str, Query(pattern="^(" + "|".join(STAT_GROUPS) + ")$")]

# --- organization-wide: sources, and the cross-project lead counts --------------------------------

org_router = APIRouter(prefix="/lead-sources", tags=["leads"], responses=ERRORS)


@org_router.get("", response_model=SourceList, dependencies=[SourceViewer])
async def list_sources(
    service: SourceServiceDep,
    auth: CurrentAuth,
    response: Response,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Any:
    """Sources and their sub-sources, with an ETag (304 when unchanged)."""
    listed = await service.list_sources(auth)
    tag = etag_of(listed)
    headers = {"ETag": tag, "Cache-Control": "private, no-cache"}
    if if_none_match is not None and tag in {t.strip() for t in if_none_match.split(",")}:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    response.headers.update(headers)
    return listed


@org_router.post(
    "",
    response_model=SourceOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[SourceManager],
    responses=CONFLICT,
)
async def create_source(
    data: SourceCreate, service: SourceServiceDep, auth: CurrentAuth, client: ClientDep
) -> SourceOut:
    return await service.create_source(auth, client, data)


@org_router.patch(
    "/{source_id}", response_model=SourceOut, dependencies=[SourceManager], responses=CONFLICT
)
async def update_source(
    source_id: uuid.UUID,
    data: SourceUpdate,
    service: SourceServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> SourceOut:
    return await service.update_source(auth, client, source_id, data)


@org_router.post(
    "/{source_id}/sub-sources",
    response_model=SubSourceOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[SourceManager],
    responses=CONFLICT,
)
async def create_sub_source(
    source_id: uuid.UUID,
    data: SubSourceCreate,
    service: SourceServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> SubSourceOut:
    return await service.create_sub_source(auth, client, source_id, data)


@org_router.patch(
    "/{source_id}/sub-sources/{sub_id}",
    response_model=SubSourceOut,
    dependencies=[SourceManager],
    responses=CONFLICT,
)
async def update_sub_source(
    source_id: uuid.UUID,
    sub_id: uuid.UUID,
    data: SubSourceUpdate,
    service: SourceServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> SubSourceOut:
    return await service.update_sub_source(auth, client, source_id, sub_id, data)


org_leads_router = APIRouter(prefix="/leads", tags=["leads"], responses=ERRORS)


@org_leads_router.get("/stats", response_model=StatsOut, dependencies=[ViewAll])
async def organization_lead_stats(
    service: ServiceDep, auth: CurrentAuth, filters: FiltersDep, group_by: GroupBy = "project"
) -> StatsOut:
    """Counts across every project of the organization, for the owner's multi-project view."""
    return await service.stats(auth, None, filters, group_by)


# --- one project's leads --------------------------------------------------------------------------

router = APIRouter(prefix="/projects/{project_id}", tags=["leads"], responses=ERRORS)


@router.get("/leads", response_model=LeadPage, dependencies=[Viewer])
async def list_leads(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    filters: FiltersDep,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 20,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> LeadPage:
    """The list, the by-channel view, the unassigned queue, follow-ups due and 'my leads', all
    from one filter. Keyset pagination: pass ``next_cursor`` back as ``cursor``."""
    return await service.list_leads(auth, project_id, filters, limit=limit, cursor=cursor)


@router.get("/leads/stats", response_model=StatsOut, dependencies=[Viewer])
async def lead_stats(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    filters: FiltersDep,
    group_by: GroupBy = "status",
) -> StatsOut:
    return await service.stats(auth, project_id, filters, group_by)


@router.get("/leads/export", dependencies=[Exporter])
async def export_leads(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
    filters: FiltersDep,
) -> StreamingResponse:
    """CSV of the same filtered set, capped at 50,000 rows, streamed, and audited."""
    stream: AsyncIterator[str] = await service.export(auth, client, project_id, filters)
    return StreamingResponse(
        stream,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="leads.csv"'},
    )


@router.post(
    "/leads/actions", response_model=ActionResult, dependencies=[Viewer], responses=CONFLICT
)
async def lead_actions(
    project_id: uuid.UUID,
    body: ActionRequest,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ActionResult:
    """The only way to change status, owner, archive state or favourites. One lead and a bulk
    selection are the same call. The permission depends on the action."""
    return await service.act(auth, client, project_id, body)


@router.post("/leads/import", response_model=ImportReport, dependencies=[Importer])
async def import_leads(
    project_id: uuid.UUID,
    request: Request,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
    dry_run: bool = True,
    source_id: uuid.UUID | None = None,
    file_name: Annotated[str, Query(max_length=255)] = "leads.csv",
    list_id: uuid.UUID | None = None,
) -> ImportReport:
    """Send a CSV as the request body (``Content-Type: text/csv``). ``dry_run=true`` (the default)
    checks every row and writes nothing; ``dry_run=false`` imports all of it or none of it.
    With ``list_id`` (needs ``marketing:campaign`` too), every person in the file joins that list
    once, whether they were new or already a lead."""
    if (request.headers.get("content-type") or "").split(";")[0].strip().lower() not in {
        "text/csv",
        "application/csv",
    }:
        raise UnsupportedMediaTypeError
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BYTES:
        raise PayloadTooLargeError
    body = bytearray()
    async for chunk in request.stream():  # streamed, and stopped as soon as it is too big
        body.extend(chunk)
        if len(body) > MAX_BYTES:
            raise PayloadTooLargeError
    return await service.import_csv(
        auth,
        client,
        project_id,
        raw=bytes(body),
        file_name=file_name,
        default_source_id=source_id,
        dry_run=dry_run,
        list_id=list_id,
    )


@router.get("/leads/imports/{import_id}", response_model=ImportReport, dependencies=[Importer])
async def get_import(
    project_id: uuid.UUID, import_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> ImportReport:
    return await service.get_import(auth, project_id, import_id)


@router.post("/leads", response_model=CreateResult, dependencies=[Editor])
async def create_lead(
    project_id: uuid.UUID,
    data: LeadCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> JSONResponse:
    """Manual entry, through the same capture function as import and intake. 201 when a lead was
    created, 200 when the person was already a lead in this project (a repeat arrival)."""
    result = await service.create(auth, client, project_id, data)
    return JSONResponse(
        status_code=201 if result.outcome == "created" else 200,
        content=result.model_dump(mode="json"),
    )


@router.get("/leads/{lead_id}", response_model=LeadDetail, dependencies=[Viewer])
async def get_lead(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    include: Annotated[str, Query(max_length=40)] = "",
) -> LeadDetail:
    """Detail. ``include=activities,duplicates`` adds the latest entries (bounded)."""
    wanted = {p.strip() for p in include.split(",") if p.strip()} & {"activities", "duplicates"}
    return await service.detail(auth, project_id, lead_id, include=wanted)


@router.get("/leads/{lead_id}/touchpoints", dependencies=[Viewer])
async def list_lead_touchpoints(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> list[dict[str, object]]:
    """Multi-touch attribution timeline for a lead (S4)."""
    from sqlalchemy import select

    from app.modules.leads.models import Lead, LeadSource, LeadTouchpoint

    lead = await service.session.scalar(
        select(Lead).where(
            Lead.id == lead_id,
            Lead.project_id == project_id,
            Lead.organization_id == auth.organization.id,
        )
    )
    if lead is None:
        return []
    rows = (
        await service.session.execute(
            select(LeadTouchpoint, LeadSource.name)
            .outerjoin(LeadSource, LeadSource.id == LeadTouchpoint.source_id)
            .where(
                LeadTouchpoint.lead_id == lead_id,
                LeadTouchpoint.organization_id == auth.organization.id,
            )
            .order_by(LeadTouchpoint.arrived_at.desc())
        )
    ).all()
    return [
        {
            "id": str(tp.id),
            "touch_type": tp.touch_type,
            "source_name": src_name,
            "arrived_at": tp.arrived_at.isoformat(),
            "payload": tp.payload,
        }
        for tp, src_name in rows
    ]


@router.get("/leads/{lead_id}/temperature", dependencies=[Viewer])
async def get_lead_temperature(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> dict[str, object]:
    """Return AI temperature score, band, factors, and override history (E10 / S24-S25)."""
    from sqlalchemy import text

    row = (
        await service.session.execute(
            text(
                "SELECT temperature_score, temperature_band, score_factors FROM leads "
                "WHERE id = :lid AND project_id = :pid AND organization_id = :oid"
            ),
            {"lid": lead_id, "pid": project_id, "oid": auth.organization.id},
        )
    ).first()
    if row is None:
        return {"score": 0, "band": "Cold", "factors": {}, "history": []}
    hist = (
        await service.session.execute(
            text(
                "SELECT id, previous_score, new_score, previous_band, new_band, "
                "trigger_source, reason, created_at FROM lead_temperature_history "
                "WHERE lead_id = :lid AND organization_id = :oid ORDER BY created_at DESC LIMIT 20"
            ),
            {"lid": lead_id, "oid": auth.organization.id},
        )
    ).all()
    return {
        "score": row[0],
        "band": row[1],
        "factors": row[2],
        "history": [
            {
                "id": str(h[0]),
                "previous_score": h[1],
                "new_score": h[2],
                "previous_band": h[3],
                "new_band": h[4],
                "trigger_source": h[5],
                "reason": h[6],
                "created_at": h[7].isoformat(),
            }
            for h in hist
        ],
    }


@router.patch("/leads/{lead_id}/temperature", dependencies=[Editor])
async def override_lead_temperature(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    body: dict[str, object],
    service: ServiceDep,
    auth: CurrentAuth,
) -> dict[str, object]:
    """Manually override lead temperature with mandatory reason (E10 / S25)."""
    import uuid as _uuid

    from sqlalchemy import text

    from app.core.errors import NotFoundError, UnprocessableError
    from app.modules.automations.outbox import emit_domain_event

    reason = str(body.get("reason") or "").strip()
    if not reason:
        raise UnprocessableError("A reason is required when overriding lead temperature.")
    raw_score = body.get("score")
    new_score = max(0, min(100, int(raw_score) if isinstance(raw_score, (int, float, str)) else 50))
    new_band = "Hot" if new_score >= 70 else ("Warm" if new_score >= 40 else "Cold")

    cur = (
        await service.session.execute(
            text(
                "SELECT temperature_score, temperature_band FROM leads "
                "WHERE id = :lid AND project_id = :pid AND organization_id = :oid"
            ),
            {"lid": lead_id, "pid": project_id, "oid": auth.organization.id},
        )
    ).first()
    if cur is None:
        raise NotFoundError("Lead not found.")
    prev_score, prev_band = int(cur[0] or 0), str(cur[1] or "Cold")

    await service.session.execute(
        text(
            "UPDATE leads SET temperature_score = :sc, temperature_band = :bd "
            "WHERE id = :lid AND project_id = :pid AND organization_id = :oid"
        ),
        {
            "sc": new_score,
            "bd": new_band,
            "lid": lead_id,
            "pid": project_id,
            "oid": auth.organization.id,
        },
    )
    await service.session.execute(
        text(
            "INSERT INTO lead_temperature_history "
            "(id, organization_id, project_id, lead_id, previous_score, new_score, "
            "previous_band, new_band, trigger_source, reason, changed_by) "
            "VALUES (:id, :oid, :pid, :lid, :ps, :ns, :pb, :nb, 'manual', :rs, :uid)"
        ),
        {
            "id": _uuid.uuid4(),
            "oid": auth.organization.id,
            "pid": project_id,
            "lid": lead_id,
            "ps": prev_score,
            "ns": new_score,
            "pb": prev_band,
            "nb": new_band,
            "rs": reason,
            "uid": auth.user.id,
        },
    )
    if prev_band != new_band:
        await emit_domain_event(
            service.session,
            organization_id=auth.organization.id,
            project_id=project_id,
            event_type="temperature.changed",
            entity_type="lead",
            entity_id=lead_id,
            payload={"previous_band": prev_band, "new_band": new_band, "new_score": new_score},
        )
    await service.session.commit()
    return {"score": new_score, "band": new_band}


@router.patch(
    "/leads/{lead_id}", response_model=LeadDetail, dependencies=[Editor], responses=CONFLICT
)
async def update_lead(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    data: LeadUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> LeadDetail:
    """Edit fields. Needs the ``version`` the edit was based on (409 if someone else changed it)."""
    return await service.update(auth, client, project_id, lead_id, data)


@router.post(
    "/leads/{lead_id}/activities",
    response_model=ActivityOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Editor],
    responses=CONFLICT,
)
async def add_activity(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    data: ActivityCreate,
    service: ServiceDep,
    auth: CurrentAuth,
) -> ActivityOut:
    return await service.add_activity(auth, project_id, lead_id, data)


@router.post(
    "/leads/{lead_id}/activities/{activity_id}/complete",
    response_model=ActivityOut,
    dependencies=[Editor],
    responses=CONFLICT,
)
async def complete_follow_up(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    activity_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> ActivityOut:
    """Mark a follow-up done. Completing it twice returns the first completion."""
    return await service.complete_follow_up(auth, project_id, lead_id, activity_id)


@router.post(
    "/leads/{lead_id}/merge", response_model=LeadDetail, dependencies=[Merger], responses=CONFLICT
)
async def merge_leads(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    data: MergeRequest,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> LeadDetail:
    """The lead in the path survives; the one in the body is marked merged and hidden."""
    return await service.merge(auth, client, project_id, lead_id, data)


# --- round robin rules and intake keys ------------------------------------------------------------


@router.get("/lead-sources/rules", response_model=RulesOut, dependencies=[FormViewer])
async def get_rules(
    project_id: uuid.UUID, service: SourceServiceDep, auth: CurrentAuth
) -> RulesOut:
    """This project's round robin rules and its intake-key status (never the key itself)."""
    return await service.rules(auth, project_id)


@router.put("/lead-sources/rules/{source_id}", response_model=RuleOut, dependencies=[SourceManager])
async def put_rule(
    project_id: uuid.UUID,
    source_id: uuid.UUID,
    data: RulePut,
    service: SourceServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> RuleOut:
    return await service.put_rule(auth, client, project_id, source_id, data)


@router.post(
    "/lead-sources/{source_id}/intake-keys",
    response_model=IntakeKeyCreated,
    status_code=status.HTTP_201_CREATED,
    dependencies=[ChannelConnector],
)
async def create_intake_key(
    project_id: uuid.UUID,
    source_id: uuid.UUID,
    data: IntakeKeyCreate,
    service: SourceServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> IntakeKeyCreated:
    """The key is returned once. Only its hash is stored."""
    return await service.create_key(auth, client, project_id, source_id, data)


@router.delete(
    "/lead-sources/{source_id}/intake-keys/{key_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[ChannelConnector],
)
async def revoke_intake_key(
    project_id: uuid.UUID,
    source_id: uuid.UUID,
    key_id: uuid.UUID,
    service: SourceServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    await service.revoke_key(auth, client, project_id, source_id, key_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- public capture forms & QR destinations -------------------------------------------------------


@router.get("/lead-forms", response_model=list[CaptureFormOut], dependencies=[FormViewer])
async def list_capture_forms(
    project_id: uuid.UUID,
    service: SourceServiceDep,
    auth: CurrentAuth,
    source_id: uuid.UUID | None = None,
) -> list[CaptureFormOut]:
    """Lead capture forms & QR code links for this project, optionally filtered by source."""
    return await service.list_forms(auth, project_id, source_id=source_id)


@router.post(
    "/lead-sources/{source_id}/forms",
    response_model=CaptureFormOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[ChannelConnector],
)
async def create_capture_form(
    project_id: uuid.UUID,
    source_id: uuid.UUID,
    data: CaptureFormCreate,
    service: SourceServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> CaptureFormOut:
    """Create a shareable public lead form & QR destination bound to one source and project."""
    return await service.create_form(auth, client, project_id, source_id, data)


@router.patch(
    "/lead-forms/{form_id}",
    response_model=CaptureFormOut,
    dependencies=[ChannelConnector],
)
async def update_capture_form(
    project_id: uuid.UUID,
    form_id: uuid.UUID,
    data: CaptureFormUpdate,
    service: SourceServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> CaptureFormOut:
    return await service.update_form(auth, client, project_id, form_id, data)


@router.delete(
    "/lead-forms/{form_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[ChannelConnector],
)
async def delete_capture_form(
    project_id: uuid.UUID,
    form_id: uuid.UUID,
    service: SourceServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> Response:
    await service.delete_form(auth, client, project_id, form_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/leads/{lead_id}/emails",
    response_model=ActivityOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Editor],
    responses=CONFLICT,
)
async def send_lead_email(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    data: LeadEmailCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    mailer: MailerDep,
) -> ActivityOut:
    return await service.send_email(auth, project_id, lead_id, data, mailer)


@router.get(
    "/leads/{lead_id}/documents", response_model=list[LeadDocumentOut], dependencies=[Viewer]
)
async def list_lead_documents(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> list[LeadDocumentOut]:
    return await service.list_documents(auth, project_id, lead_id)


@router.post(
    "/leads/{lead_id}/documents",
    response_model=LeadDocumentOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Editor],
    responses={**CONFLICT, 413: {"model": ErrorResponse}, 415: {"model": ErrorResponse}},
)
async def upload_lead_document(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    storage: StorageDep,
    file: Annotated[UploadFile, File()],
) -> LeadDocumentOut:
    return await service.upload_document(auth, project_id, lead_id, file, storage)


@router.get(
    "/leads/{lead_id}/documents/{document_id}/download",
    dependencies=[Viewer],
)
async def download_lead_document(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    document_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    storage: StorageDep,
) -> StreamingResponse:
    doc, stream = await service.download_document(auth, project_id, lead_id, document_id, storage)
    headers = {
        "Content-Disposition": content_disposition("attachment", doc.file_name),
        "Content-Type": doc.content_type,
        "Content-Length": str(doc.size_bytes),
    }
    return StreamingResponse(stream, headers=headers)


@router.delete(
    "/leads/{lead_id}/documents/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Editor],
)
async def delete_lead_document(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    document_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    storage: StorageDep,
) -> Response:
    await service.delete_document(auth, project_id, lead_id, document_id, storage)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/leads/{lead_id}/insights", response_model=LeadInsightsOut, dependencies=[Viewer])
async def get_lead_insights(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> LeadInsightsOut:
    return await service.get_insights(auth, project_id, lead_id)


@router.post(
    "/leads/{lead_id}/draft-message",
    response_model=DraftMessageOut,
    dependencies=[Viewer],
)
async def draft_lead_message(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    data: DraftMessageRequest,
    service: ServiceDep,
    auth: CurrentAuth,
) -> DraftMessageOut:
    return await service.draft_message(auth, project_id, lead_id, data.channel)


@router.get(
    "/leads/{lead_id}/bot-conversations",
    response_model=list[BotConversationItem],
    dependencies=[Viewer],
)
async def list_lead_bot_conversations(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> list[BotConversationItem]:
    return await service.list_bot_conversations(auth, project_id, lead_id)
