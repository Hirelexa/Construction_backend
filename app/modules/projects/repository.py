"""Data access only: no business rules, no commits.

Every read takes the organization and filters on it. Row level security (app/db/tenancy.py) is a
second wall behind this one, not a substitute for it.
"""

import uuid
from collections.abc import Sequence

from sqlalchemy import Uuid, column, func, or_, select, table
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from app.modules.projects.models import Project, ProjectMembership

# The tables whose rows mean "this project holds data". They belong to other modules, so they are
# read through thin constructs, never through those modules' models or repositories. Parking bays
# always sit in a parking area, so the areas cover them.
DATA_TABLES = (
    "towers",
    "units",
    "parking_areas",
    "leads",
    "opportunities",
    "site_visits",
    "cost_sheets",
    "bookings",
    "payment_plans",
    "bank_accounts",
    "invoices",
    "payments",
    "spend_entries",
    "inventory_batches",
    "mortgages",
    "mortgage_units",
    "cost_codes",
    "finance_configurations",
    "wbs_packages",
    "schedule_baselines",
    "schedule_activities",
    "activity_dependencies",
    "schedule_milestones",
    "budget_versions",
    "budget_lines",
    "feasibility_scenarios",
    "ownership_allocations",
    "price_configurations",
)


class ProjectRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> Project | None:
        result = await self.session.execute(
            select(Project).where(
                Project.id == project_id, Project.organization_id == organization_id
            )
        )
        return result.scalar_one_or_none()

    async def get_by_code(self, organization_id: uuid.UUID, code: str) -> Project | None:
        result = await self.session.execute(
            select(Project).where(Project.organization_id == organization_id, Project.code == code)
        )
        return result.scalar_one_or_none()

    async def next_number(self, organization_id: uuid.UUID) -> int:
        """The number for the organization's next project: one more than the highest so far."""
        highest = await self.session.scalar(
            select(func.max(Project.project_number)).where(
                Project.organization_id == organization_id
            )
        )
        return (highest or 0) + 1

    async def distinct_values(
        self, organization_id: uuid.UUID, column: InstrumentedAttribute[str | None]
    ) -> list[str]:
        """The values of a text column already used by the organization's projects, A to Z."""
        result = await self.session.scalars(
            select(column)
            .where(Project.organization_id == organization_id, column.is_not(None))
            .distinct()
            .order_by(column)
            .limit(200)
        )
        return [value for value in result.all() if value]

    async def codes_like(self, organization_id: uuid.UUID, base: str) -> set[str]:
        """The codes in use that are ``base`` or ``base-<more>`` (``base`` holds no LIKE marks)."""
        result = await self.session.scalars(
            select(Project.code)
            .where(
                Project.organization_id == organization_id,
                or_(Project.code == base, Project.code.like(f"{base}-%")),
            )
            .limit(10_000)
        )
        return set(result.all())

    async def has_data(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> bool:
        """True when any tenant table holds a row for the project (one EXISTS per table)."""
        found = []
        for name in DATA_TABLES:
            rows = table(
                name,
                column("organization_id", Uuid),
                column("project_id", Uuid),
            )
            found.append(
                select(rows.c.project_id)
                .where(rows.c.organization_id == organization_id, rows.c.project_id == project_id)
                .exists()
            )
        return bool(await self.session.scalar(select(or_(*found))))

    async def list(
        self, organization_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[Sequence[Project], int]:
        mine = Project.organization_id == organization_id
        total = (
            await self.session.scalar(select(func.count()).select_from(Project).where(mine)) or 0
        )
        result = await self.session.scalars(
            select(Project)
            .where(mine)
            .order_by(Project.created_at, Project.id)
            .limit(limit)
            .offset(offset)
        )
        return result.all(), total

    async def list_for_account(
        self,
        organization_id: uuid.UUID,
        account_id: uuid.UUID,
        *,
        limit: int,
        offset: int,
    ) -> tuple[Sequence[Project], int]:
        mine = (
            Project.organization_id == organization_id,
            ProjectMembership.account_id == account_id,
            ProjectMembership.organization_id == organization_id,
            ProjectMembership.status == "active",
            ProjectMembership.project_id == Project.id,
        )
        total = (
            await self.session.scalar(
                select(func.count())
                .select_from(Project)
                .join(
                    ProjectMembership,
                    ProjectMembership.project_id == Project.id,
                )
                .where(*mine)
            )
            or 0
        )
        result = await self.session.scalars(
            select(Project)
            .join(ProjectMembership, ProjectMembership.project_id == Project.id)
            .where(*mine)
            .order_by(Project.created_at, Project.id)
            .limit(limit)
            .offset(offset)
        )
        return result.all(), total

    async def add(self, project: Project) -> Project:
        self.session.add(project)
        await self.session.flush()
        return project

    async def delete(self, project: Project) -> None:
        await self.session.delete(project)
        await self.session.flush()
