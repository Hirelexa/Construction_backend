"""The global search: asks each module's ``interface`` for its matches, one query per group.

The groups run one after the other on the request's single session (a session cannot run two
statements at once). A group is searched only when the caller holds the permission that the
matching list endpoint demands; the others are left out without a word. Reads only, nothing here
commits except the rate limit counter (see ``app.core.rate_limit.consume``).
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.core.rate_limit import Rule, consume, rate_key
from app.modules.auth.dependencies import AuthContext
from app.modules.finance.interface import search_invoices
from app.modules.inventory.interface import search_units
from app.modules.leads.interface import search_leads
from app.modules.owners.interface import search_customers
from app.modules.partners.interface import search_partners
from app.modules.projects.interface import project_exists
from app.modules.sales.interface import search_bookings, search_opportunities
from app.modules.search.schemas import GroupKind, SearchGroup, SearchItem, SearchResponse
from app.modules.search.types import SearchHit

MIN_QUERY = 2
MAX_QUERY = 100
RATE_LIMIT = Rule(limit=60, window_seconds=60)  # per user


@dataclass(frozen=True)
class _Request:
    ctx: AuthContext
    org: uuid.UUID
    project_id: uuid.UUID | None
    text: str
    limit: int

    @property
    def see_all_sales(self) -> bool:
        return "sales:view_all" in self.ctx.permissions


Searcher = Callable[[AsyncSession, _Request], Awaitable[list[SearchHit]]]


async def _leads(session: AsyncSession, r: _Request) -> list[SearchHit]:
    return await search_leads(
        session,
        organization_id=r.org,
        project_id=r.project_id,
        viewer_id=r.ctx.user.id,
        see_all=r.see_all_sales,
        text=r.text,
        limit=r.limit,
    )


async def _opportunities(session: AsyncSession, r: _Request) -> list[SearchHit]:
    return await search_opportunities(
        session,
        organization_id=r.org,
        project_id=r.project_id,
        viewer_id=r.ctx.user.id,
        see_all=r.see_all_sales,
        text=r.text,
        limit=r.limit,
    )


async def _buyers(session: AsyncSession, r: _Request) -> list[SearchHit]:
    return await search_customers(
        session, organization_id=r.org, project_id=r.project_id, text=r.text, limit=r.limit
    )


async def _bookings(session: AsyncSession, r: _Request) -> list[SearchHit]:
    return await search_bookings(
        session,
        organization_id=r.org,
        project_id=r.project_id,
        viewer_id=r.ctx.user.id,
        see_all=r.see_all_sales,
        text=r.text,
        limit=r.limit,
    )


async def _units(session: AsyncSession, r: _Request) -> list[SearchHit]:
    return await search_units(
        session, organization_id=r.org, project_id=r.project_id, text=r.text, limit=r.limit
    )


async def _partners(session: AsyncSession, r: _Request) -> list[SearchHit]:
    # Partners belong to the whole organization, so a project never narrows them.
    return await search_partners(session, organization_id=r.org, text=r.text, limit=r.limit)


async def _invoices(session: AsyncSession, r: _Request) -> list[SearchHit]:
    return await search_invoices(
        session, organization_id=r.org, project_id=r.project_id, query=r.text, limit=r.limit
    )


# The fixed order of the groups; each needs the permission its list endpoint requires:
# leads, opportunities and bookings: sales:view (the lists GET /projects/{id}/leads,
# /opportunities and /bookings); buyers: owners:view (GET /customers); units: inventory:view
# (GET /projects/{id}/units); partners: partners:view (GET /partners); invoices: finance:view
# (GET /projects/{id}/invoices).
GROUPS: tuple[tuple[GroupKind, str, str, Searcher], ...] = (
    ("leads", "Leads", "sales:view", _leads),
    ("opportunities", "Opportunities", "sales:view", _opportunities),
    ("buyers", "Buyers", "owners:view", _buyers),
    ("bookings", "Bookings", "sales:view", _bookings),
    ("units", "Units", "inventory:view", _units),
    ("partners", "Partners", "partners:view", _partners),
    ("invoices", "Invoices", "finance:view", _invoices),
)


class SearchService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def search(
        self, ctx: AuthContext, *, text: str, project_id: uuid.UUID | None, limit: int
    ) -> SearchResponse:
        # Per user, first, because this call commits the counter.
        await consume(self.session, rate_key("search", str(ctx.user.id)), [RATE_LIMIT])
        org = ctx.organization.id
        if project_id is not None and not await project_exists(self.session, org, project_id):
            raise NotFoundError("Project not found.")
        request = _Request(ctx=ctx, org=org, project_id=project_id, text=text, limit=limit)
        groups: list[SearchGroup] = []
        for kind, label, permission, searcher in GROUPS:
            if permission not in ctx.permissions:
                continue
            hits = await searcher(self.session, request)
            if hits:
                groups.append(
                    SearchGroup(
                        kind=kind,
                        label=label,
                        items=[
                            SearchItem(
                                id=h.id, title=h.title, detail=h.detail, project_id=h.project_id
                            )
                            for h in hits
                        ],
                    )
                )
        return SearchResponse(query=text, groups=groups)
