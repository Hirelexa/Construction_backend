"""HTTP only: parameters in, schemas out. The rules live in the service.

Partners belong to the organization (``/api/v1/partners``); commission rules belong to a project
(``/api/v1/projects/{project_id}/commission-rules``). Everything is scoped to the caller's
organization, and another organization's ids return 404.
"""

import uuid
from typing import Annotated, Any, Literal, get_args

from fastapi import APIRouter, Depends, Query, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse

from app.api.deps import FieldCipherDep, SessionDep
from app.core.errors import ErrorResponse
from app.core.pagination import Page, PageQuery
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    SettingsDep,
    require_any_permission,
    require_module_permission,
)
from app.modules.partners.repository import PartnerFilters
from app.modules.partners.schemas import (
    BulkAction,
    BulkResult,
    EmpanelmentSet,
    Facets,
    PartnerAction,
    PartnerAnalyticsPage,
    PartnerCreate,
    PartnerDetail,
    PartnerPage,
    PartnerStatus,
    PartnerUpdate,
    RevealOut,
    RowsPerPage,
    RuleCreate,
    RuleOut,
    RuleUpdate,
)
from app.modules.partners.service import PartnersService, analytics_csv_chunks, csv_chunks

router = APIRouter(
    tags=["partners"],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
CONFLICT: dict[int | str, dict[str, Any]] = {409: {"model": ErrorResponse}}
Reader = require_module_permission("crm", "partners:view")
Manager = require_module_permission("crm", "partners:manage")
Actor = require_any_permission("partners:approve", "partners:reveal_bank")
BulkActor = require_any_permission("partners:manage", "partners:approve")


def get_service(
    session: SessionDep, cipher: FieldCipherDep, settings: SettingsDep
) -> PartnersService:
    return PartnersService(
        session,
        cipher,
        code_prefix=settings.partner_code_prefix,
        require_rera=settings.partner_require_rera,
    )


ServiceDep = Annotated[PartnersService, Depends(get_service)]


def partner_filters(
    status: Annotated[list[PartnerStatus] | None, Query()] = None,
    label: Annotated[list[str] | None, Query(max_length=20)] = None,
    source_manager_id: Annotated[list[uuid.UUID] | None, Query(max_length=50)] = None,
    locality: Annotated[list[str] | None, Query(max_length=50)] = None,
    postal_code: Annotated[list[str] | None, Query(max_length=50)] = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
) -> PartnerFilters:
    return PartnerFilters(
        status=tuple(status or ()),
        label=tuple(label or ()),
        source_manager_id=tuple(source_manager_id or ()),
        locality=tuple(locality or ()),
        postal_code=tuple(postal_code or ()),
        q=(q or "").strip() or None,
    )


FiltersDep = Annotated[PartnerFilters, Depends(partner_filters)]


def rows_per_page(rows: Annotated[int, Query()] = 20) -> int:
    """20, 50 or 100, as the screen offers. An int first: a query string is text, which a
    ``Literal[20, 50, 100]`` would refuse."""
    if rows not in get_args(RowsPerPage):
        raise RequestValidationError(
            [
                {
                    "loc": ("query", "rows"),
                    "msg": "Input should be 20, 50 or 100",
                    "type": "literal_error",
                }
            ]
        )
    return rows


# --- the Partner List (static paths before /partners/{partner_id}) -----------------------------


@router.get("/partners", response_model=PartnerPage, dependencies=[Reader])
async def list_partners(
    ctx: CurrentAuth,
    service: ServiceDep,
    filters: FiltersDep,
    rows: Annotated[int, Depends(rows_per_page)],
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
) -> PartnerPage:
    """The Partner List: its columns only, paged with page numbers and the total."""
    return await service.list_partners(ctx, filters, page, rows)


@router.get("/partners/facets", response_model=Facets, dependencies=[Reader])
async def partner_facets(ctx: CurrentAuth, service: ServiceDep) -> Facets:
    """The choices for the label, source manager, locality and pincode filters."""
    return await service.facets(ctx)


@router.get("/partners/analytics", response_model=PartnerAnalyticsPage, dependencies=[Reader])
async def partner_analytics(
    ctx: CurrentAuth,
    service: ServiceDep,
    rows: Annotated[int, Depends(rows_per_page)],
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    q: Annotated[str | None, Query(max_length=100)] = None,
    project_id: uuid.UUID | None = None,
) -> PartnerAnalyticsPage:
    """The Partners Dashboard: each partner's leads, site visits, bookings and estimated
    commission. Search by name or code; ``project_id`` narrows it to one project."""
    return await service.analytics(ctx, q=q, project_id=project_id, page=page, rows=rows)


@router.get(
    "/partners/analytics/export",
    dependencies=[Reader],
    response_class=StreamingResponse,
    responses={200: {"content": {"text/csv": {}}}},
)
async def export_partner_analytics(
    ctx: CurrentAuth,
    service: ServiceDep,
    client: ClientDep,
    q: Annotated[str | None, Query(max_length=100)] = None,
    project_id: uuid.UUID | None = None,
) -> StreamingResponse:
    """Download the dashboard: the same numbers as CSV, audited."""
    found = await service.export_analytics(ctx, q=q, project_id=project_id, client=client)
    return StreamingResponse(
        analytics_csv_chunks(found),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="partner-analytics.csv"',
            "Cache-Control": "no-store",
        },
    )


@router.get(
    "/partners/export",
    dependencies=[Reader],
    response_class=StreamingResponse,
    responses={200: {"content": {"text/csv": {}}}},
)
async def export_partners(
    ctx: CurrentAuth,
    service: ServiceDep,
    client: ClientDep,
    filters: FiltersDep,
    format: Annotated[Literal["csv"], Query()] = "csv",
) -> StreamingResponse:
    """Download: the list's filters and columns, at most 50,000 rows, audited."""
    rows = await service.export_rows(ctx, filters, client)
    return StreamingResponse(
        csv_chunks(rows),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="partners.csv"',
            "Cache-Control": "no-store",
        },
    )


@router.post(
    "/partners/actions", response_model=BulkResult, dependencies=[BulkActor], responses=CONFLICT
)
async def bulk_action(
    body: BulkAction, ctx: CurrentAuth, service: ServiceDep, client: ClientDep
) -> BulkResult:
    """Bulk actions from the list, by ids or by the list's filters. The same code as one partner."""
    return await service.bulk(ctx, body, client)


@router.post(
    "/partners",
    response_model=PartnerDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def create_partner(
    body: PartnerCreate, ctx: CurrentAuth, service: ServiceDep, client: ClientDep
) -> PartnerDetail:
    return await service.create(ctx, body, client)


# --- one partner -----------------------------------------------------------------------------


@router.get("/partners/{partner_id}", response_model=PartnerDetail, dependencies=[Reader])
async def get_partner(
    partner_id: uuid.UUID, ctx: CurrentAuth, service: ServiceDep
) -> PartnerDetail:
    return await service.detail(ctx, partner_id)


@router.patch(
    "/partners/{partner_id}",
    response_model=PartnerDetail,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def update_partner(
    partner_id: uuid.UUID,
    body: PartnerUpdate,
    ctx: CurrentAuth,
    service: ServiceDep,
    client: ClientDep,
) -> PartnerDetail:
    return await service.update(ctx, partner_id, body, client)


@router.post(
    "/partners/{partner_id}/actions",
    response_model=PartnerDetail | RevealOut,
    dependencies=[Actor],
    responses=CONFLICT,
)
async def partner_action(
    partner_id: uuid.UUID,
    body: PartnerAction,
    ctx: CurrentAuth,
    service: ServiceDep,
    client: ClientDep,
    response: Response,
) -> PartnerDetail | RevealOut:
    """approve, suspend, reactivate, terminate; reveal_pan and reveal_bank return the value."""
    result = await service.act(ctx, partner_id, body, client)
    if isinstance(result, RevealOut):
        response.headers["Cache-Control"] = "no-store"
    return result


@router.put(
    "/partners/{partner_id}/projects",
    response_model=PartnerDetail,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def set_partner_projects(
    partner_id: uuid.UUID,
    body: EmpanelmentSet,
    ctx: CurrentAuth,
    service: ServiceDep,
    client: ClientDep,
) -> PartnerDetail:
    """Replace the projects the partner is empanelled for, each with its rule (or the default)."""
    return await service.set_projects(ctx, partner_id, body, client)


# --- commission rules ------------------------------------------------------------------------


@router.get(
    "/projects/{project_id}/commission-rules",
    response_model=Page[RuleOut],
    dependencies=[Reader],
)
async def list_rules(
    project_id: uuid.UUID, ctx: CurrentAuth, service: ServiceDep, page: PageQuery
) -> Page[RuleOut]:
    items, total = await service.list_rules(ctx, project_id, page.limit, page.offset)
    return Page(items=items, total=total, limit=page.limit, offset=page.offset)


@router.post(
    "/projects/{project_id}/commission-rules",
    response_model=RuleOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def create_rule(
    project_id: uuid.UUID,
    body: RuleCreate,
    ctx: CurrentAuth,
    service: ServiceDep,
    client: ClientDep,
) -> RuleOut:
    """A rule and its tranches in one body, checked together."""
    return await service.create_rule(ctx, project_id, body, client)


@router.patch(
    "/projects/{project_id}/commission-rules/{rule_id}",
    response_model=RuleOut,
    dependencies=[Manager],
    responses=CONFLICT,
)
async def update_rule(
    project_id: uuid.UUID,
    rule_id: uuid.UUID,
    body: RuleUpdate,
    ctx: CurrentAuth,
    service: ServiceDep,
    client: ClientDep,
) -> RuleOut:
    return await service.update_rule(ctx, project_id, rule_id, body, client)


@router.get("/partners/commissions", dependencies=[Reader])
async def list_partner_commissions(
    ctx: CurrentAuth,
    service: ServiceDep,
    partner_id: uuid.UUID | None = None,
) -> list[dict[str, object]]:
    """List accrued/approved/paid channel partner commissions (E12 / S28)."""
    from sqlalchemy import text

    sql = (
        "SELECT id, project_id, partner_id, booking_id, gross_amount, tds_amount, "
        "gst_amount, net_payable, status, paid_at, created_at "
        "FROM partner_commissions WHERE organization_id = :oid"
    )
    params: dict[str, object] = {"oid": ctx.organization.id}
    if partner_id is not None:
        sql += " AND partner_id = :pid"
        params["pid"] = partner_id
    sql += " ORDER BY created_at DESC LIMIT 100"
    rows = (await service.session.execute(text(sql), params)).all()
    return [
        {
            "id": str(r[0]),
            "project_id": str(r[1]),
            "partner_id": str(r[2]),
            "booking_id": str(r[3]) if r[3] else None,
            "gross_amount": str(r[4]),
            "tds_amount": str(r[5]),
            "gst_amount": str(r[6]),
            "net_payable": str(r[7]),
            "status": r[8],
            "paid_at": r[9].isoformat() if r[9] else None,
            "created_at": r[10].isoformat(),
        }
        for r in rows
    ]
