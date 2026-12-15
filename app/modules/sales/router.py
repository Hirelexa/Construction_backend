"""HTTP only: parameters in, schemas out. The rules live in the services.

Everything is under ``/api/v1/projects/{project_id}`` and scoped to the caller's organization:
another organization's ids return 404. Each endpoint keeps its own schema, permission and limit.
Lists use keyset pagination (``cursor``), limit capped at 100.
"""

import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Response, status
from fastapi.responses import JSONResponse

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse, UnprocessableError
from app.core.pagination import MAX_LIMIT
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    SettingsDep,
    require_module_permission,
)
from app.modules.sales.bookings import BookingService
from app.modules.sales.drafts import DraftService
from app.modules.sales.repository import BookingFilters, OpportunityFilters, number
from app.modules.sales.schemas import (
    ActionResult,
    BoardOut,
    BookingActionRequest,
    BookingCreate,
    BookingDetail,
    BookingPage,
    BookingStatus,
    BookingTermsOut,
    ConvertRequest,
    CostSheetCreate,
    CostSheetDetail,
    CostSheetPage,
    DraftIn,
    DraftOut,
    OpportunityActionRequest,
    OpportunityDetail,
    OpportunityPage,
    OpportunityUpdate,
    Outcome,
    SiteVisitCreate,
    SiteVisitOut,
    SiteVisitPage,
    SiteVisitUpdate,
    StatsOut,
    TargetReport,
    TargetsOut,
    TargetsSave,
    VisitStatus,
)
from app.modules.sales.service import SalesService
from app.modules.sales.targets import TargetService

router = APIRouter(
    prefix="/projects/{project_id}",
    tags=["sales"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}
Viewer = require_module_permission("crm", "sales:view")
Editor = require_module_permission("crm", "sales:edit")
Converter = require_module_permission("crm", "sales:convert")
# Making a booking needs the sale and the inventory permission.
Booker = require_module_permission("crm", "inventory:book", "sales:edit")
Manager = require_module_permission("crm", "sales:manage_bookings")
# The permission of an opportunity action depends on the action, so the service checks it.
AnySales = require_module_permission("crm", "sales:view")

Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]
Cursor = Annotated[str | None, Query(max_length=200)]
IdemKey = Annotated[str | None, Header(alias="Idempotency-Key", min_length=8, max_length=80)]


def get_service(session: SessionDep) -> SalesService:
    return SalesService(session)


def get_booking_service(session: SessionDep, settings: SettingsDep) -> BookingService:
    return BookingService(session, settings)


def get_draft_service(session: SessionDep, settings: SettingsDep) -> DraftService:
    return DraftService(session, settings)


ServiceDep = Annotated[SalesService, Depends(get_service)]
BookingServiceDep = Annotated[BookingService, Depends(get_booking_service)]
DraftServiceDep = Annotated[DraftService, Depends(get_draft_service)]


def _require_key(key: str | None) -> str:
    if key is None:
        raise UnprocessableError("Send an Idempotency-Key header (8 to 80 characters).")
    return key


def opportunity_filters(
    stage_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    outcome: Annotated[list[Outcome] | None, Query()] = None,
    owner_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    unit_type_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
) -> OpportunityFilters:
    return OpportunityFilters(
        stage_id=tuple(stage_id or ()),
        outcome=tuple(outcome or ()),
        owner_id=tuple(owner_id or ()),
        unit_type_id=tuple(unit_type_id or ()),
        created_from=created_from,
        created_to=created_to,
        q=(q or "").strip() or None,
    )


def booking_filters(
    status: Annotated[list[BookingStatus] | None, Query()] = None,
    tower_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    unit_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    sales_executive_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    lead_id: Annotated[list[uuid.UUID] | None, Query()] = None,
    booked_from: date | None = None,
    booked_to: date | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
) -> BookingFilters:
    return BookingFilters(
        status=tuple(status or ()),
        tower_id=tuple(tower_id or ()),
        unit_id=tuple(unit_id or ()),
        sales_executive_id=tuple(sales_executive_id or ()),
        lead_id=tuple(lead_id or ()),
        booked_from=booked_from,
        booked_to=booked_to,
        q=(q or "").strip() or None,
    )


OpportunityFiltersDep = Annotated[OpportunityFilters, Depends(opportunity_filters)]
BookingFiltersDep = Annotated[BookingFilters, Depends(booking_filters)]


# --- opportunities ------------------------------------------------------------------------------


@router.get("/opportunities", response_model=OpportunityPage | BoardOut, dependencies=[Viewer])
async def list_opportunities(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    filters: OpportunityFiltersDep,
    view: Literal["list", "board"] = "list",
    limit: Limit = 20,
    cursor: Cursor = None,
) -> Any:
    """``view=list`` is keyset paged. ``view=board`` returns the stages with a count each and the
    first 20 cards of each; a stage pages on its own with ``stage_id`` and ``cursor``."""
    if view == "board":
        return await service.board(auth, project_id, filters)
    return await service.list_opportunities(auth, project_id, filters, limit=limit, cursor=cursor)


@router.get("/opportunities/stats", response_model=StatsOut, dependencies=[Viewer])
async def opportunity_stats(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    filters: OpportunityFiltersDep,
    group_by: Literal["stage", "owner"] = "stage",
) -> StatsOut:
    return await service.opportunity_stats(auth, project_id, filters, group_by)


@router.post(
    "/opportunities/actions",
    response_model=ActionResult,
    dependencies=[AnySales],
    responses=CONFLICT,
)
async def opportunity_actions(
    project_id: uuid.UUID,
    body: OpportunityActionRequest,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> ActionResult:
    """move_stage, assign, close_lost and reopen, for one id or many. Returns the changed count and
    the skipped ids with reasons. Each action needs its own permission."""
    return await service.act(auth, client, project_id, body)


@router.get(
    "/opportunities/{opportunity_id}", response_model=OpportunityDetail, dependencies=[Viewer]
)
async def get_opportunity(
    project_id: uuid.UUID, opportunity_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> OpportunityDetail:
    return await service.opportunity_detail(auth, project_id, opportunity_id)


@router.patch(
    "/opportunities/{opportunity_id}",
    response_model=OpportunityDetail,
    dependencies=[Editor],
    responses=CONFLICT,
)
async def update_opportunity(
    project_id: uuid.UUID,
    opportunity_id: uuid.UUID,
    data: OpportunityUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
) -> OpportunityDetail:
    """Edit the expected value, date, preferred unit and type. Never changes stage or owner."""
    return await service.update_opportunity(auth, project_id, opportunity_id, data)


@router.post(
    "/leads/{lead_id}/convert",
    response_model=OpportunityDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Converter],
    responses=CONFLICT,
)
async def convert_lead(
    project_id: uuid.UUID,
    lead_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
    data: ConvertRequest | None = None,
) -> OpportunityDetail:
    """Create the opportunity for a lead. A lead converts once: a second call is a 409."""
    return await service.convert(auth, client, project_id, lead_id, data or ConvertRequest())


# --- site visits --------------------------------------------------------------------------------


@router.get("/site-visits", response_model=SiteVisitPage, dependencies=[Viewer])
async def list_site_visits(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    lead_id: uuid.UUID | None = None,
    host_id: uuid.UUID | None = None,
    status: Annotated[list[VisitStatus] | None, Query()] = None,
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: datetime | None = None,
    limit: Limit = 20,
    cursor: Cursor = None,
) -> SiteVisitPage:
    return await service.list_visits(
        auth,
        project_id,
        lead_id=lead_id,
        host_id=host_id,
        status=tuple(status or ()),
        from_=from_,
        to=to,
        limit=limit,
        cursor=cursor,
    )


@router.post(
    "/site-visits",
    response_model=SiteVisitOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Editor],
)
async def create_site_visit(
    project_id: uuid.UUID, data: SiteVisitCreate, service: ServiceDep, auth: CurrentAuth
) -> SiteVisitOut:
    return await service.create_visit(auth, project_id, data)


@router.patch(
    "/site-visits/{visit_id}",
    response_model=SiteVisitOut,
    dependencies=[Editor],
    responses=CONFLICT,
)
async def update_site_visit(
    project_id: uuid.UUID,
    visit_id: uuid.UUID,
    data: SiteVisitUpdate,
    service: ServiceDep,
    auth: CurrentAuth,
) -> SiteVisitOut:
    """Reschedule a scheduled visit, or set its outcome. Anything else is a 409."""
    return await service.update_visit(auth, project_id, visit_id, data)


# --- cost sheets --------------------------------------------------------------------------------


@router.get("/cost-sheets", response_model=CostSheetPage, dependencies=[Viewer])
async def list_cost_sheets(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
    lead_id: uuid.UUID | None = None,
    unit_id: uuid.UUID | None = None,
    limit: Limit = 20,
    cursor: Cursor = None,
) -> CostSheetPage:
    return await service.list_sheets(
        auth, project_id, lead_id=lead_id, unit_id=unit_id, limit=limit, cursor=cursor
    )


@router.get("/cost-sheets/{sheet_id}", response_model=CostSheetDetail, dependencies=[Viewer])
async def get_cost_sheet(
    project_id: uuid.UUID, sheet_id: uuid.UUID, service: ServiceDep, auth: CurrentAuth
) -> CostSheetDetail:
    """The stored sheet, with its printable document form. Never the unit's current numbers."""
    return await service.sheet_detail(auth, project_id, sheet_id)


@router.post(
    "/cost-sheets",
    response_model=CostSheetDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Editor],
    responses=CONFLICT,
)
async def create_cost_sheet(
    project_id: uuid.UUID,
    data: CostSheetCreate,
    service: ServiceDep,
    auth: CurrentAuth,
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    """The server builds the sheet from the unit's current price. Idempotent by key: a retry
    returns the first sheet (200) and never makes a second."""
    code, sheet = await service.create_sheet(auth, project_id, data, _require_key(idempotency_key))
    return JSONResponse(status_code=code, content=sheet.model_dump(mode="json"))


# --- bookings -----------------------------------------------------------------------------------


# --- booking drafts: the person's own unfinished "New booking" form -------------------------


@router.get("/booking-drafts/mine", response_model=DraftOut | None, dependencies=[Booker])
async def get_booking_draft(
    project_id: uuid.UUID, service: DraftServiceDep, auth: CurrentAuth
) -> DraftOut | None:
    """The caller's draft for this project, or null when there is none."""
    return await service.get(auth, project_id)


@router.put(
    "/booking-drafts/mine", response_model=DraftOut, dependencies=[Booker], responses=CONFLICT
)
async def save_booking_draft(
    project_id: uuid.UUID,
    data: DraftIn,
    service: DraftServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> DraftOut:
    """Save the draft and hold its unit. A unit that cannot be held is a 409 and nothing changes."""
    return await service.save(auth, client, project_id, data)


@router.delete(
    "/booking-drafts/mine", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Booker]
)
async def discard_booking_draft(
    project_id: uuid.UUID, service: DraftServiceDep, auth: CurrentAuth
) -> Response:
    """Discard the draft and give its unit back."""
    await service.discard(auth, project_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/bookings", response_model=BookingPage, dependencies=[Viewer])
async def list_bookings(
    project_id: uuid.UUID,
    service: BookingServiceDep,
    auth: CurrentAuth,
    filters: BookingFiltersDep,
    limit: Limit = 20,
    cursor: Cursor = None,
) -> BookingPage:
    return await service.list_bookings(auth, project_id, filters, limit=limit, cursor=cursor)


@router.get("/bookings/stats", response_model=StatsOut, dependencies=[Viewer])
async def booking_stats(
    project_id: uuid.UUID,
    service: BookingServiceDep,
    auth: CurrentAuth,
    filters: BookingFiltersDep,
    group_by: Literal["status", "tower", "executive"] = "status",
) -> StatsOut:
    return await service.stats(auth, project_id, filters, group_by)


@router.get("/bookings/terms", response_model=BookingTermsOut, dependencies=[Booker])
async def booking_terms(
    project_id: uuid.UUID, service: BookingServiceDep, auth: CurrentAuth
) -> BookingTermsOut:
    """The booking form's terms for the project (its own, or the default terms)."""
    return await service.booking_terms(auth, project_id)


@router.post(
    "/bookings",
    response_model=BookingDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Booker],
    responses=CONFLICT,
)
async def create_booking(
    project_id: uuid.UUID,
    data: BookingCreate,
    service: BookingServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
    idempotency_key: IdemKey = None,
) -> JSONResponse:
    """Everything happens in one transaction or none of it does. Needs an Idempotency-Key: a retry
    returns the first booking (200) and never makes a second."""
    code, booking = await service.create(
        auth, client, project_id, data, _require_key(idempotency_key)
    )
    return JSONResponse(status_code=code, content=booking.model_dump(mode="json"))


@router.post(
    "/bookings/actions",
    response_model=BookingDetail,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def booking_actions(
    project_id: uuid.UUID,
    body: BookingActionRequest,
    service: BookingServiceDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> BookingDetail:
    """register, cancel, reassign and reprice. Needs the booking's current ``version``."""
    return await service.act(auth, client, project_id, body)


@router.get("/bookings/{booking_id}", response_model=BookingDetail, dependencies=[Viewer])
async def get_booking(
    project_id: uuid.UUID, booking_id: uuid.UUID, service: BookingServiceDep, auth: CurrentAuth
) -> BookingDetail:
    return await service.detail(auth, project_id, booking_id)


# --- sales targets and receivables ---------------------------------------------------------------


def get_targets(session: SessionDep) -> TargetService:
    return TargetService(session)


TargetsDep = Annotated[TargetService, Depends(get_targets)]
StartMonth = Annotated[str, Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")]
Months = Annotated[int, Query(ge=1, le=24)]


@router.get("/sales-targets", response_model=TargetsOut, dependencies=[Viewer])
async def list_sales_targets(
    project_id: uuid.UUID, service: TargetsDep, auth: CurrentAuth, start: StartMonth,
    months: Months = 12,
) -> TargetsOut:  # fmt: skip
    """Each tower's target (units, and the average price aimed for) for the months shown."""
    return await service.get_targets(auth, project_id, start, months)


@router.put("/sales-targets", response_model=TargetsOut, dependencies=[Manager])
async def save_sales_targets(
    project_id: uuid.UUID,
    data: TargetsSave,
    service: TargetsDep,
    auth: CurrentAuth,
    client: ClientDep,
) -> TargetsOut:
    """Set targets per tower and month; zero units and no price clears one."""
    return await service.save_targets(auth, client, project_id, data)


@router.get("/sales-targets/report", response_model=TargetReport, dependencies=[Viewer])
async def sales_targets_report(
    project_id: uuid.UUID, service: TargetsDep, auth: CurrentAuth, start: StartMonth,
    months: Months = 12, tower_id: uuid.UUID | None = None,
) -> TargetReport:  # fmt: skip
    """Targets against sales per tower and month (units not sold are carried to the next
    month), and the money expected against the money received."""
    return await service.report(auth, project_id, start, months, tower_id)


@router.post("/cost-sheets/calculate", dependencies=[Viewer])
async def calculate_unit_cost_sheet(
    project_id: uuid.UUID,
    body: dict[str, Any],
    service: ServiceDep,
    auth: CurrentAuth,
) -> dict[str, Any]:
    """Deterministic unit cost-sheet calculation (E6 / S15)."""
    from decimal import Decimal

    from sqlalchemy import text

    from app.modules.sales.cost_sheet_calc import calculate_cost_sheet

    unit_id = body.get("unit_id")
    unit_row = None
    if unit_id:
        unit_row = (
            await service.session.execute(
                text(
                    "SELECT super_builtup_area, floor_number, facing FROM units "
                    "WHERE id = :uid AND project_id = :pid AND organization_id = :oid"
                ),
                {"uid": unit_id, "pid": project_id, "oid": auth.organization.id},
            )
        ).first()
    area = Decimal(str(body.get("area_sqft") or (unit_row[0] if unit_row else 1200)))
    floor_no = int(body.get("floor_number") or (unit_row[1] if unit_row else 1))
    facing = body.get("facing") or (unit_row[2] if unit_row else None)
    base_rate = Decimal(str(body.get("base_rate_per_sqft") or 6500))
    gst = Decimal(str(body.get("gst_percent") or 5))
    discount = Decimal(str(body.get("discount_amount") or 0))
    parking = Decimal(str(body.get("parking_amount") or 0))
    components = list(body.get("components") or [])
    return calculate_cost_sheet(
        area_sqft=area,
        floor_number=floor_no,
        facing=facing,
        base_rate_per_sqft=base_rate,
        gst_percent=gst,
        components=components,
        discount_amount=discount,
        parking_amount=parking,
    )


@router.post("/opportunities/{opportunity_id}/booking-request", dependencies=[Editor])
async def submit_booking_request(
    project_id: uuid.UUID,
    opportunity_id: uuid.UUID,
    body: dict[str, Any],
    service: ServiceDep,
    auth: CurrentAuth,
) -> dict[str, object]:
    """Emit booking_request.submitted outbox event for Post-Sales CRM (E5 / S13)."""
    from app.modules.automations.outbox import emit_domain_event

    ev = await emit_domain_event(
        service.session,
        organization_id=auth.organization.id,
        project_id=project_id,
        event_type="booking_request.submitted",
        entity_type="opportunity",
        entity_id=opportunity_id,
        payload={
            "unit_id": body.get("unit_id"),
            "cost_sheet_id": body.get("cost_sheet_id"),
            "requested_by": str(auth.user.id),
        },
    )
    await service.session.commit()
    # emit_domain_event returns None only without a project; this route always has one.
    return {"event_id": str(ev.id) if ev is not None else None, "status": "submitted"}


@router.get("/negotiations", dependencies=[Viewer])
async def list_project_negotiations(
    project_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> list[dict[str, object]]:
    """List the discount/price negotiations across a project's opportunities (E5 / S13): those on
    the caller's own opportunities, or all of them with ``sales:view_all`` or the permission that
    decides them. As on the Opportunities screen, deactivated and merged leads are left out."""
    from sqlalchemy import text

    viewer = service.negotiation_viewer(auth)
    rows = (
        await service.session.execute(
            text(
                "SELECT n.id, n.opportunity_id, o.opportunity_number, "
                "l.first_name, l.last_name, n.unit_id, n.requested_discount, "
                "n.approved_discount, n.status, n.notes, n.created_at "
                "FROM opportunity_negotiations n "
                "JOIN opportunities o ON o.id = n.opportunity_id "
                "JOIN leads l ON l.id = o.lead_id "
                "WHERE n.organization_id = :oid AND n.project_id = :pid "
                "AND l.archived_at IS NULL AND l.merged_into_id IS NULL "
                # The same rule as apply_opportunity_filters.
                "AND (CAST(:see_all AS boolean) OR o.owner_id = :uid OR o.created_by = :uid) "
                "ORDER BY n.created_at DESC"
            ),
            {
                "oid": auth.organization.id,
                "pid": project_id,
                "see_all": viewer.see_all,
                "uid": viewer.user_id,
            },
        )
    ).all()
    return [
        {
            "id": str(r[0]),
            "opportunity_id": str(r[1]),
            "opportunity_number": number("OP", r[2]),
            "lead_name": f"{r[3] or ''} {r[4] or ''}".strip() or number("OP", r[2]),
            "unit_id": str(r[5]) if r[5] else None,
            "requested_discount": str(r[6]),
            "approved_discount": str(r[7]) if r[7] is not None else None,
            "status": r[8],
            "notes": r[9],
            "created_at": r[10].isoformat(),
        }
        for r in rows
    ]


@router.get("/opportunities/{opportunity_id}/negotiations", dependencies=[Viewer])
async def list_negotiations(
    project_id: uuid.UUID,
    opportunity_id: uuid.UUID,
    service: ServiceDep,
    auth: CurrentAuth,
) -> list[dict[str, object]]:
    """List discount/price negotiation rounds on an opportunity (E5 / S13)."""
    from sqlalchemy import text

    viewer = service.negotiation_viewer(auth)
    await service.check_opportunity(auth, project_id, opportunity_id, viewer)
    rows = (
        await service.session.execute(
            text(
                "SELECT id, unit_id, requested_discount, approved_discount, "
                "status, notes, created_at "
                "FROM opportunity_negotiations "
                "WHERE organization_id = :oid AND project_id = :pid AND opportunity_id = :opid "
                "ORDER BY created_at DESC"
            ),
            {"oid": auth.organization.id, "pid": project_id, "opid": opportunity_id},
        )
    ).all()
    return [
        {
            "id": str(r[0]),
            "unit_id": str(r[1]) if r[1] else None,
            "requested_discount": str(r[2]),
            "approved_discount": str(r[3]) if r[3] is not None else None,
            "status": r[4],
            "notes": r[5],
            "created_at": r[6].isoformat(),
        }
        for r in rows
    ]


@router.post("/opportunities/{opportunity_id}/negotiations", status_code=201, dependencies=[Editor])
async def create_negotiation(
    project_id: uuid.UUID,
    opportunity_id: uuid.UUID,
    body: dict[str, Any],
    service: ServiceDep,
    auth: CurrentAuth,
) -> dict[str, object]:
    """Log a requested discount/negotiation round (E5 / S13)."""
    from decimal import Decimal

    from sqlalchemy import text

    from app.modules.leads.interface import log_activity

    await service.check_opportunity(auth, project_id, opportunity_id, service.viewer(auth))
    neg_id = uuid.uuid4()
    req_disc = Decimal(str(body.get("requested_discount") or 0))
    notes = (body.get("notes") or "").strip() or None
    await service.session.execute(
        text(
            "INSERT INTO opportunity_negotiations "
            "(id, organization_id, project_id, opportunity_id, "
            "unit_id, requested_discount, status, notes) "
            "VALUES (:id, :oid, :pid, :opid, :uid, :rd, 'pending', :notes)"
        ),
        {
            "id": neg_id,
            "oid": auth.organization.id,
            "pid": project_id,
            "opid": opportunity_id,
            "uid": body.get("unit_id"),
            "rd": req_disc,
            "notes": notes,
        },
    )
    opp_row = (
        await service.session.execute(
            text(
                "SELECT lead_id FROM opportunities "
                "WHERE id = :opid AND project_id = :pid AND organization_id = :oid"
            ),
            {"opid": opportunity_id, "pid": project_id, "oid": auth.organization.id},
        )
    ).first()
    if opp_row is not None:
        detail = f"Negotiation requested for Rs. {req_disc:,.0f} discount"
        if notes:
            detail += f" — {notes}"
        await log_activity(
            service.session,
            org=auth.organization.id,
            lead_id=opp_row[0],
            kind="note",
            detail=detail,
            actor_id=auth.user.id,
            actor_label=auth.user.name,
        )
        await service.session.execute(
            text(
                "UPDATE opportunities SET stage_id = ("
                "  SELECT id FROM opportunity_stages "
                "  WHERE project_id = :pid AND name = 'Negotiation' LIMIT 1"
                ") "
                "WHERE id = :opid AND organization_id = :oid "
                "  AND EXISTS (SELECT 1 FROM opportunity_stages "
                "              WHERE project_id = :pid AND name = 'Negotiation') "
                "  AND stage_id IN ("
                "    SELECT id FROM opportunity_stages "
                "    WHERE project_id = :pid "
                "      AND name IN ('New', 'Follow Up', 'Site Visit Scheduled', 'Site Visit Done')"
                "  )"
            ),
            {"opid": opportunity_id, "pid": project_id, "oid": auth.organization.id},
        )
    await service.session.commit()
    return {"id": str(neg_id), "requested_discount": str(req_disc), "status": "pending"}


@router.patch("/negotiations/{negotiation_id}", dependencies=[Manager])
async def decide_negotiation(
    project_id: uuid.UUID,
    negotiation_id: uuid.UUID,
    body: dict[str, Any],
    service: ServiceDep,
    auth: CurrentAuth,
) -> dict[str, object]:
    """Approve or reject a discount negotiation request (E5 / S13)."""
    from decimal import Decimal

    from sqlalchemy import text

    from app.modules.leads.interface import log_activity

    decision = "approved" if body.get("status") == "approved" else "rejected"
    approved_disc = (
        Decimal(str(body["approved_discount"]))
        if body.get("approved_discount") is not None
        else None
    )
    neg_row = (
        await service.session.execute(
            text(
                "UPDATE opportunity_negotiations "
                "SET status = :st, approved_discount = :ad, approver_id = :uid "
                "WHERE id = :nid AND project_id = :pid AND organization_id = :oid "
                "RETURNING opportunity_id, requested_discount"
            ),
            {
                "st": decision,
                "ad": approved_disc,
                "uid": auth.user.id,
                "nid": negotiation_id,
                "pid": project_id,
                "oid": auth.organization.id,
            },
        )
    ).first()
    if neg_row is not None:
        opp_row = (
            await service.session.execute(
                text(
                    "SELECT lead_id FROM opportunities "
                    "WHERE id = :opid AND project_id = :pid AND organization_id = :oid"
                ),
                {"opid": neg_row[0], "pid": project_id, "oid": auth.organization.id},
            )
        ).first()
        if opp_row is not None:
            amt = approved_disc if approved_disc is not None else Decimal(str(neg_row[1]))
            verb = "accepted" if decision == "approved" else "rejected"
            await log_activity(
                service.session,
                org=auth.organization.id,
                lead_id=opp_row[0],
                kind="note",
                detail=f"Negotiation {verb}: Rs. {amt:,.0f} discount",
                actor_id=auth.user.id,
                actor_label=auth.user.name,
            )
    await service.session.commit()
    return {"id": str(negotiation_id), "status": decision}
