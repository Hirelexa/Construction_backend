"""The partners module's public interface for other modules (read-only).

The global search calls ``search_partners`` and never reaches into partners' models or repository.
Nothing here commits.
"""

import uuid
from typing import Any, cast

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.partners.models import Partner
from app.modules.partners.repository import PartnerFilters, apply_partner_filters
from app.modules.search.helpers import join_detail, prefix_rank, words
from app.modules.search.types import SearchHit


async def search_partners(
    session: AsyncSession, *, organization_id: uuid.UUID, text: str, limit: int
) -> list[SearchHit]:
    """The partners whose name, company name or code contains ``text``, as the Partner List's
    filter does. Names that start with the text come first, then the newest. Partners belong to the
    whole organization, so a hit has no project. The caller checks ``partners:view``. The detail
    shows the company, code and status only: no phone, email, PAN or bank detail."""
    statement = cast(
        Select[Any],
        select(
            Partner.id, Partner.name, Partner.partner_code, Partner.company_name, Partner.status
        ).where(Partner.organization_id == organization_id),
    )
    statement = apply_partner_filters(statement, PartnerFilters(q=text))
    statement = statement.order_by(
        prefix_rank(Partner.name, text), Partner.created_at.desc(), Partner.partner_code.desc()
    ).limit(limit)
    rows = (await session.execute(statement)).all()
    return [
        SearchHit(
            id=row.id,
            title=row.name,
            detail=join_detail(row.company_name, row.partner_code, words(row.status)),
            project_id=None,
        )
        for row in rows
    ]


__all__ = ["search_partners"]
