"""The projects module's public interface for other modules (read-only)."""

import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.projects.models import Project, ProjectMembership, ProjectStatus
from app.modules.projects.repository import ProjectRepository
from app.modules.projects.schemas import GENERAL_REQUIRED
from app.modules.projects.service import missing_general


@dataclass(frozen=True)
class ProjectCallContext:
    name: str
    city: str | None
    address: str | None
    timezone: str


async def project_exists(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> bool:
    """True when the project belongs to the organization (another organization's is not found)."""
    return await ProjectRepository(session).get(organization_id, project_id) is not None


async def project_call_context(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> ProjectCallContext | None:
    """Public, minimal project context for a voice agent; excludes legal identifiers."""
    project = await ProjectRepository(session).get(organization_id, project_id)
    if project is None:
        return None
    return ProjectCallContext(
        name=project.name,
        city=project.city,
        address=project.address,
        timezone=project.timezone,
    )


@dataclass(frozen=True)
class BookingTermsSettings:
    name: str
    terms: list[str] | None  # None: the project uses the default terms
    cancellation_charge: Decimal | None


async def booking_terms_settings(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> BookingTermsSettings | None:
    """The project's own booking-form terms and AOS cancellation charge, if it has set them."""
    project = await ProjectRepository(session).get(organization_id, project_id)
    if project is None:
        return None
    terms = project.booking_terms
    return BookingTermsSettings(
        name=project.name,
        terms=[str(t) for t in terms] if terms else None,
        cancellation_charge=project.aos_cancellation_charge,
    )


async def general_missing(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> tuple[list[str], int] | None:
    """The General Information fields still empty, and how many the page needs; None when the
    project is not the organization's."""
    project = await ProjectRepository(session).get(organization_id, project_id)
    if project is None:
        return None
    return missing_general(project), len(GENERAL_REQUIRED)


async def project_status(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> tuple[str, str] | None:
    """The project's name and status ("planning", "active", ...); None when it is not the
    organization's."""
    project = await ProjectRepository(session).get(organization_id, project_id)
    return None if project is None else (project.name, project.status)


async def project_created_at(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> datetime | None:
    """When the project was made; None when it is not the organization's."""
    project = await ProjectRepository(session).get(organization_id, project_id)
    return None if project is None else project.created_at


async def activate_project(
    session: AsyncSession, organization_id: uuid.UUID, project_id: uuid.UUID
) -> bool:
    """Move a project that is still being planned to active. Adds the change to the caller's
    transaction without committing; False when the project is not in planning (or not found)."""
    project = await ProjectRepository(session).get(organization_id, project_id)
    if project is None or project.status != ProjectStatus.PLANNING:
        return False
    project.status = ProjectStatus.ACTIVE
    await session.flush()
    return True


async def accounts_with_access(
    session: AsyncSession,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    account_ids: set[uuid.UUID],
) -> set[uuid.UUID]:
    """Those of these accounts that can open the project: they hold an active membership."""
    if not account_ids:
        return set()
    rows = await session.scalars(
        select(ProjectMembership.account_id).where(
            ProjectMembership.organization_id == organization_id,
            ProjectMembership.project_id == project_id,
            ProjectMembership.account_id.in_(account_ids),
            ProjectMembership.status == "active",
        )
    )
    return set(rows)


__all__ = [
    "BookingTermsSettings",
    "ProjectCallContext",
    "accounts_with_access",
    "activate_project",
    "booking_terms_settings",
    "general_missing",
    "project_call_context",
    "project_created_at",
    "project_exists",
    "project_status",
]


async def first_project_id(session: AsyncSession, organization_id: uuid.UUID) -> uuid.UUID | None:
    """The oldest active project of the organization, or None. Used to seed demo data."""
    found: uuid.UUID | None = await session.scalar(
        select(Project.id)
        .where(Project.organization_id == organization_id, Project.status != "archived")
        .order_by(Project.created_at)
        .limit(1)
    )
    return found
