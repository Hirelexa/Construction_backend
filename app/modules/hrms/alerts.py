"""Who gets told about an HRMS event: the site managers of a project, HR, or one person.

Thin wrappers over the notifications interface. They add rows in the caller's transaction (the
caller commits) and never fail the action that caused the event.
"""

import uuid
from collections.abc import Iterable
from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.interface import (
    active_user_ids_for_accounts,
    active_user_ids_with_module_permission,
)
from app.modules.hrms.site_models import SiteAssignment
from app.modules.notifications.interface import notify


def event_key(prefix: str, target: uuid.UUID) -> str:
    """A key that is new for every occurrence, so a roll returned twice is told twice."""
    return f"{prefix}:{target}:{datetime.now(UTC):%Y%m%d%H%M%S%f}"[:120]


async def tell_site_managers(
    session: AsyncSession,
    org: uuid.UUID,
    project_id: uuid.UUID,
    *,
    kind: str,
    title: str,
    body: str | None,
    link: str,
    key: str,
    actor: uuid.UUID | None = None,
    work_site_ids: Iterable[uuid.UUID] | None = None,
) -> None:
    """Tell everyone currently assigned to ``project_id``. With ``work_site_ids``, only those
    assigned to one of those sites or to the whole project (an assignment without a site)."""
    today = datetime.now(UTC).date()
    filters = [
        SiteAssignment.organization_id == org,
        SiteAssignment.project_id == project_id,
        SiteAssignment.status == "active",
        SiteAssignment.valid_from <= today,
        or_(SiteAssignment.valid_to.is_(None), SiteAssignment.valid_to >= today),
    ]
    if work_site_ids is not None:
        filters.append(
            or_(
                SiteAssignment.work_site_id.is_(None),
                SiteAssignment.work_site_id.in_(set(work_site_ids)),
            )
        )
    accounts = list(
        (await session.scalars(select(SiteAssignment.account_id).where(*filters))).all()
    )
    for user_id in await active_user_ids_for_accounts(session, org, accounts):
        await notify(
            session,
            organization_id=org,
            user_id=user_id,
            kind=kind,
            title=title,
            body=body,
            link=link,
            project_id=project_id,
            dedupe_key=key,
            actor_id=actor,
        )


async def tell_hr(
    session: AsyncSession,
    org: uuid.UUID,
    permission: str,
    *,
    kind: str,
    title: str,
    body: str | None,
    link: str,
    key: str,
    project_id: uuid.UUID | None = None,
    actor: uuid.UUID | None = None,
) -> None:
    """Tell everyone whose HRMS role holds ``permission`` (HR Manager and the Administrator)."""
    for user_id in await active_user_ids_with_module_permission(session, org, "hrms", permission):
        await notify(
            session,
            organization_id=org,
            user_id=user_id,
            kind=kind,
            title=title,
            body=body,
            link=link,
            project_id=project_id,
            dedupe_key=key,
            actor_id=actor,
        )


async def tell_user(
    session: AsyncSession,
    org: uuid.UUID,
    user_id: uuid.UUID,
    *,
    kind: str,
    title: str,
    body: str | None,
    link: str,
    key: str,
    actor: uuid.UUID | None = None,
) -> None:
    await notify(
        session,
        organization_id=org,
        user_id=user_id,
        kind=kind,
        title=title,
        body=body,
        link=link,
        dedupe_key=key,
        actor_id=actor,
    )
