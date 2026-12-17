"""HTTP only. The partner's own portal, under ``/api/v1/partner-portal``.

Every route needs ``partners:portal`` (the Channel Partner role) and reads one partner: the one the
signed-in person is linked to. Nothing in a path or query names a partner.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, status
from fastapi.responses import StreamingResponse

from app.api.deps import SessionDep
from app.core.errors import ErrorResponse
from app.core.pagination import PageQuery
from app.modules.auth.dependencies import (
    ClientDep,
    CurrentAuth,
    SettingsDep,
    require_module_permission,
)
from app.modules.partners.portal_schemas import (
    PortalCommissionPage,
    PortalLeadCreate,
    PortalLeadCreated,
    PortalLeadPage,
    PortalMe,
    PortalProjectAvailability,
    PortalSummary,
)
from app.modules.partners.portal_service import PartnerPortalService, statement_chunks

router = APIRouter(
    prefix="/partner-portal",
    tags=["partner portal"],
    dependencies=[require_module_permission("crm", "partners:portal")],
    responses={401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}},
)


def get_service(session: SessionDep, settings: SettingsDep) -> PartnerPortalService:
    return PartnerPortalService(session, default_region=settings.default_phone_region)


ServiceDep = Annotated[PartnerPortalService, Depends(get_service)]


@router.get("/me", response_model=PortalMe)
async def me(service: ServiceDep, auth: CurrentAuth) -> PortalMe:
    """Who the partner is, their last four digits of PAN and bank account, and their projects."""
    return await service.me(auth)


@router.get("/summary", response_model=PortalSummary)
async def summary(service: ServiceDep, auth: CurrentAuth) -> PortalSummary:
    """Leads, site visits, bookings and what they are worth, and commission paid and owed."""
    return await service.summary(auth)


@router.get("/leads", response_model=PortalLeadPage)
async def leads(service: ServiceDep, auth: CurrentAuth, page: PageQuery) -> PortalLeadPage:
    """The leads this partner brought, newest first, with the phone number masked."""
    return await service.leads(auth, limit=page.limit, offset=page.offset)


@router.get("/commissions", response_model=PortalCommissionPage)
async def commissions(
    service: ServiceDep, auth: CurrentAuth, page: PageQuery
) -> PortalCommissionPage:
    """This partner's commissions: gross, GST, TDS and net payable, and where each stands."""
    return await service.commissions(auth, limit=page.limit, offset=page.offset)


@router.post(
    "/leads",
    response_model=PortalLeadCreated,
    status_code=status.HTTP_201_CREATED,
    responses={409: {"model": ErrorResponse}, 422: {"model": ErrorResponse}},
)
async def register_lead(
    data: PortalLeadCreate, service: ServiceDep, auth: CurrentAuth, client: ClientDep
) -> PortalLeadCreated:
    """Register a customer in a project the partner is empanelled for. The lead is credited to
    them. 409 when the phone number is already a lead there (nothing about that lead is said)."""
    return await service.register_lead(auth, client, data)


@router.get("/projects", response_model=list[PortalProjectAvailability])
async def projects(service: ServiceDep, auth: CurrentAuth) -> list[PortalProjectAvailability]:
    """The partner's active projects with how many units are open to book, by unit type."""
    return await service.projects(auth)


@router.get(
    "/commissions/export",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/csv": {}}}},
)
async def export_statement(
    service: ServiceDep, auth: CurrentAuth, client: ClientDep
) -> StreamingResponse:
    """The partner's commission statement as CSV, newest first, audited."""
    rows = await service.statement(auth, client)
    return StreamingResponse(
        statement_chunks(rows),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="commission-statement.csv"',
            "Cache-Control": "no-store",
        },
    )
