"""The partners module's public interface for other modules (read-only).

The global search calls ``search_partners`` and never reaches into partners' models or repository.
Nothing here commits.
"""

import uuid
from typing import Any, cast

from sqlalchemy import Select, select, update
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


async def partner_for_invitation(
    session: AsyncSession, organization_id: uuid.UUID, partner_id: uuid.UUID
) -> tuple[str, str] | None:
    """The partner's code and status when it can be given a portal login, else None (it does not
    exist in this organization, or it is terminated)."""
    row = (
        await session.execute(
            select(Partner.partner_code, Partner.status).where(
                Partner.organization_id == organization_id, Partner.id == partner_id
            )
        )
    ).first()
    if row is None or row.status == "terminated":
        return None
    return row.partner_code, row.status


async def link_portal_login(
    session: AsyncSession, organization_id: uuid.UUID, partner_id: uuid.UUID, user_id: uuid.UUID
) -> str | None:
    """Make ``user_id`` the login that uses the portal as this partner (replacing an earlier one).
    Returns the partner's code, or None when the partner is gone. Does not commit."""
    code = await session.scalar(
        update(Partner)
        .where(Partner.organization_id == organization_id, Partner.id == partner_id)
        .values(portal_user_id=user_id)
        .returning(Partner.partner_code)
    )
    return None if code is None else str(code)
