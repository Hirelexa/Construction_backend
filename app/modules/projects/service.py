"""Business rules and transaction boundaries (commit happens here, once per use case)."""

import re
import unicodedata
import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.auth.models import Role, User
from app.modules.auth.permissions import ALL_PERMISSIONS
from app.modules.projects.models import (
    Project,
    ProjectMembership,
    ProjectRole,
    ProjectRolePermission,
)
from app.modules.projects.repository import ProjectRepository
from app.modules.projects.schemas import (
    GENERAL_REQUIRED,
    GeneralInfoUpdate,
    GeneralOptions,
    ProjectCreate,
    ProjectUpdate,
)

MIN_CODE = 2
MAX_CODE = 40
GENERATED_CODE_ATTEMPTS = 5


class ProjectService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = ProjectRepository(session)

    async def create(
        self,
        data: ProjectCreate,
        organization_id: uuid.UUID,
        *,
        account_id: uuid.UUID | None = None,
        permissions: frozenset[str] | set[str] = frozenset(),
    ) -> Project:
        values = data.model_dump(exclude={"code"})
        if data.code is not None:
            return await self._insert(
                organization_id,
                data.code,
                values,
                account_id=account_id,
                permissions=permissions,
            )
        # No code given: make one from the name. Two creates can pick the same free code at once;
        # the loser retries, and sees the winner's code as taken.
        for _ in range(GENERATED_CODE_ATTEMPTS):
            code = await self._free_code(organization_id, data.name)
            try:
                return await self._insert(
                    organization_id,
                    code,
                    values,
                    account_id=account_id,
                    permissions=permissions,
                )
            except ConflictError:
                continue
        raise _code_taken(code)

    async def _insert(
        self,
        organization_id: uuid.UUID,
        code: str,
        values: dict[str, object],
        *,
        account_id: uuid.UUID | None,
        permissions: frozenset[str] | set[str],
    ) -> Project:
        if await self.repo.get_by_code(organization_id, code):
            raise _code_taken(code)
        try:
            project = Project(
                organization_id=organization_id,
                code=code,
                project_number=await self.repo.next_number(organization_id),
                **values,
            )
            await self.repo.add(project)
            roles = (
                await self.session.scalars(
                    select(Role).where(Role.organization_id == organization_id)
                )
            ).all()
            users = (
                await self.session.scalars(
                    select(User).where(User.organization_id == organization_id)
                )
            ).all()
            project_roles: dict[uuid.UUID, ProjectRole] = {}
            for role in roles:
                if role.is_system:
                    held = ALL_PERMISSIONS
                else:
                    held = frozenset(permission.permission for permission in role.permissions)
                scoped = frozenset(
                    permission
                    for permission in held
                    if not permission.startswith("hrms:")
                    and permission
                    not in {
                        "users:invite",
                        "users:manage",
                        "roles:manage",
                        "audit:view",
                    }
                )
                project_role = ProjectRole(
                    organization_id=organization_id,
                    project_id=project.id,
                    name=role.name,
                    description="Compatibility project role",
                )
                self.session.add(project_role)
                await self.session.flush()
                for permission in sorted(scoped):
                    self.session.add(
                        ProjectRolePermission(role_id=project_role.id, permission=permission)
                    )
                project_roles[role.id] = project_role
            for user in users:
                membership_role = project_roles.get(user.role_id)
                if membership_role is not None:
                    self.session.add(
                        ProjectMembership(
                            account_id=user.account_id,
                            organization_id=organization_id,
                            project_id=project.id,
                            role_id=membership_role.id,
                            status="active",
                        )
                    )
            await self.session.commit()
        except IntegrityError as exc:  # lost a race with a concurrent create
            await self.session.rollback()
            raise _code_taken(code) from exc
        return project

    async def _free_code(self, organization_id: uuid.UUID, name: str) -> str:
        base = code_from_name(name)
        taken = await self.repo.codes_like(organization_id, base)
        if base not in taken:
            return base
        number = 2
        while True:
            suffix = f"-{number}"
            candidate = base[: MAX_CODE - len(suffix)].rstrip("-") + suffix
            if candidate not in taken:
                return candidate
            number += 1

    async def get(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        *,
        account_id: uuid.UUID | None = None,
    ) -> Project:
        project = await self.repo.get(organization_id, project_id)
        if project is None:
            raise NotFoundError("Project not found.")
        if account_id is not None:
            membership = await self.session.scalar(
                select(ProjectMembership).where(
                    ProjectMembership.account_id == account_id,
                    ProjectMembership.organization_id == organization_id,
                    ProjectMembership.project_id == project_id,
                    ProjectMembership.status == "active",
                )
            )
            if membership is None:
                raise NotFoundError("Project not found.")
        return project

    async def list(
        self,
        organization_id: uuid.UUID,
        *,
        limit: int,
        offset: int,
        account_id: uuid.UUID | None = None,
    ) -> tuple[Sequence[Project], int]:
        if account_id is not None:
            return await self.repo.list_for_account(
                organization_id, account_id, limit=limit, offset=offset
            )
        return await self.repo.list(organization_id, limit=limit, offset=offset)

    async def update(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, data: ProjectUpdate
    ) -> Project:
        project = await self.get(organization_id, project_id)
        for field, value in data.model_dump(exclude_unset=True).items():
            setattr(project, field, value)
        await self.session.commit()
        return project

    async def general_options(self, organization_id: uuid.UUID) -> GeneralOptions:
        return GeneralOptions(
            companies=await self.repo.distinct_values(organization_id, Project.company),
            business_units=await self.repo.distinct_values(organization_id, Project.business_unit),
        )

    async def update_general(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, data: GeneralInfoUpdate
    ) -> Project:
        """Save the General Information page. The dates are checked against what is already
        stored, because a request may send only one of them."""
        project = await self.get(organization_id, project_id)
        changes = data.model_dump(exclude_unset=True)
        start = changes.get("planned_start_date", project.planned_start_date)
        end = changes.get("planned_completion_date", project.planned_completion_date)
        if start is not None and end is not None and end < start:
            raise UnprocessableError(
                "The planned completion date cannot be before the planned start date."
            )
        if project.status == "archived" and "status" in changes:
            raise ConflictError("An archived project's status cannot be changed here.")
        for field, value in changes.items():
            setattr(project, field, value)
        await self.session.commit()
        await self.session.refresh(project)  # the saved form of every value, as a later read has it
        return project

    async def delete(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> None:
        project = await self.get(organization_id, project_id)
        if await self.repo.has_data(organization_id, project_id):
            raise _has_data()
        try:
            await self.repo.delete(project)
            await self.session.commit()
        except IntegrityError as exc:  # a table the check does not list still points at it
            await self.session.rollback()
            raise _has_data() from exc


def missing_general(project: Project) -> list[str]:
    """The fields marked * on the General Information page that are still empty."""
    return [field for field in GENERAL_REQUIRED if not getattr(project, field)]


def code_from_name(name: str) -> str:
    """Lowercase letters and digits, words joined by ``-``, 2 to 40 characters.

    ``"Cedar Heights Phase 2"`` becomes ``cedar-heights-phase-2``. Accents are dropped
    (``Café`` becomes ``cafe``); a name with nothing usable, or only one character, falls back to
    ``project`` (``"X"`` becomes ``x-project``).
    """
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    code = "-".join(re.findall(r"[a-z0-9]+", plain.lower()))[:MAX_CODE].rstrip("-")
    if len(code) < MIN_CODE:
        code = f"{code}-project".strip("-")
    return code


def _code_taken(code: str) -> ConflictError:
    return ConflictError(f"A project with code '{code}' already exists.")


def _has_data() -> ConflictError:
    return ConflictError(
        "This project has data (towers, flats, leads or bookings). Archive it instead."
    )
