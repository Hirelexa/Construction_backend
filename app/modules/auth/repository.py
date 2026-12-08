"""Data access only: no business rules, no commits.

Tenant data is always reached through an organization: there is no unscoped ``get(id)`` for roles or
users (docs/AUTH_REQUIREMENTS.md section 7). Row level security backs this up in the database.
"""

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import (
    DateTime,
    String,
    Uuid,
    cast,
    delete,
    func,
    insert,
    literal,
    null,
    or_,
    select,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, distinct_on
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload

from app.modules.auth.models import (
    AccessRequest,
    Account,
    AuditLog,
    CustomRole,
    IdempotencyKey,
    Invitation,
    ModuleMembership,
    Organization,
    OrganizationMembership,
    OrganizationModule,
    PasswordResetToken,
    RefreshToken,
    Role,
    User,
)
from app.modules.projects.models import (
    Project,
    ProjectMembership,
    ProjectRole,
    ProjectRolePermission,
)


class AuthRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- organizations -------------------------------------------------------------------------

    async def find_account_for_login(self, email: str) -> Account | None:
        result = await self.session.execute(select(Account).where(Account.email == email))
        return result.scalar_one_or_none()

    async def get_account(self, account_id: uuid.UUID) -> Account | None:
        result = await self.session.execute(select(Account).where(Account.id == account_id))
        return result.scalar_one_or_none()

    async def get_organization_membership(
        self, account_id: uuid.UUID, organization_id: uuid.UUID
    ) -> OrganizationMembership | None:
        result = await self.session.execute(
            select(OrganizationMembership).where(
                OrganizationMembership.account_id == account_id,
                OrganizationMembership.organization_id == organization_id,
            )
        )
        return result.scalar_one_or_none()

    async def list_organization_memberships(
        self, account_id: uuid.UUID
    ) -> Sequence[OrganizationMembership]:
        result = await self.session.scalars(
            select(OrganizationMembership)
            .where(
                OrganizationMembership.account_id == account_id,
                OrganizationMembership.status == "active",
            )
            .order_by(OrganizationMembership.created_at)
        )
        return result.all()

    async def add_organization_membership(
        self, membership: OrganizationMembership
    ) -> OrganizationMembership:
        self.session.add(membership)
        await self.session.flush()
        return membership

    async def set_all_membership_status(
        self, account_id: uuid.UUID, organization_id: uuid.UUID, status: str
    ) -> None:
        await self.session.execute(
            update(OrganizationMembership)
            .where(
                OrganizationMembership.account_id == account_id,
                OrganizationMembership.organization_id == organization_id,
            )
            .values(status=status)
        )
        await self.session.execute(
            update(ModuleMembership)
            .where(
                ModuleMembership.account_id == account_id,
                ModuleMembership.organization_id == organization_id,
            )
            .values(status=status)
        )
        await self.session.execute(
            update(ProjectMembership)
            .where(
                ProjectMembership.account_id == account_id,
                ProjectMembership.organization_id == organization_id,
            )
            .values(status=status)
        )

    async def set_organization_membership_status(
        self, account_id: uuid.UUID, organization_id: uuid.UUID, status: str
    ) -> None:
        await self.session.execute(
            update(OrganizationMembership)
            .where(
                OrganizationMembership.account_id == account_id,
                OrganizationMembership.organization_id == organization_id,
            )
            .values(status=status)
        )

    async def get_module_membership(
        self, account_id: uuid.UUID, organization_id: uuid.UUID, module_id: str
    ) -> ModuleMembership | None:
        result = await self.session.execute(
            select(ModuleMembership).where(
                ModuleMembership.account_id == account_id,
                ModuleMembership.organization_id == organization_id,
                ModuleMembership.module_id == module_id,
            )
        )
        return result.scalar_one_or_none()

    async def module_roles_of(
        self, account_id: uuid.UUID, organization_id: uuid.UUID
    ) -> dict[str, str]:
        """Active module roles of the account in the organization, e.g. {"crm": "presales"}."""
        rows = await self.session.execute(
            select(ModuleMembership.module_id, ModuleMembership.role_key).where(
                ModuleMembership.account_id == account_id,
                ModuleMembership.organization_id == organization_id,
                ModuleMembership.status == "active",
            )
        )
        return {module_id: role_key for module_id, role_key in rows}

    async def module_roles_for_accounts(
        self, organization_id: uuid.UUID, account_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, dict[str, str]]:
        if not account_ids:
            return {}
        rows = await self.session.execute(
            select(
                ModuleMembership.account_id, ModuleMembership.module_id, ModuleMembership.role_key
            ).where(
                ModuleMembership.organization_id == organization_id,
                ModuleMembership.account_id.in_(account_ids),
                ModuleMembership.status == "active",
            )
        )
        result: dict[uuid.UUID, dict[str, str]] = {}
        for account_id, module_id, role_key in rows:
            result.setdefault(account_id, {})[module_id] = role_key
        return result

    async def add_module_membership(self, membership: ModuleMembership) -> ModuleMembership:
        self.session.add(membership)
        await self.session.flush()
        return membership

    async def set_module_role(
        self, account_id: uuid.UUID, organization_id: uuid.UUID, module_id: str, role_key: str
    ) -> None:
        """Give the account this role in the module, replacing any earlier one."""
        membership = await self.get_module_membership(account_id, organization_id, module_id)
        if membership is None:
            await self.add_module_membership(
                ModuleMembership(
                    account_id=account_id,
                    organization_id=organization_id,
                    module_id=module_id,
                    role_key=role_key,
                    status="active",
                )
            )
        else:
            membership.role_key = role_key
            membership.status = "active"
            await self.session.flush()

    async def join_all_projects(
        self, account_id: uuid.UUID, organization_id: uuid.UUID, role_name: str
    ) -> None:
        """Make the account a member of every project of the organization it is not in yet.

        What someone may do comes from their module roles; project membership only decides which
        projects they see, and access is company-wide. The project role carries the organization
        role's name and is created when an older project lacks it.
        """
        joined = select(ProjectMembership.project_id).where(
            ProjectMembership.account_id == account_id,
            ProjectMembership.organization_id == organization_id,
        )
        projects = await self.session.scalars(
            select(Project.id).where(
                Project.organization_id == organization_id, Project.id.not_in(joined)
            )
        )
        for project_id in projects.all():
            role = await self.session.scalar(
                select(ProjectRole).where(
                    ProjectRole.organization_id == organization_id,
                    ProjectRole.project_id == project_id,
                    ProjectRole.name == role_name,
                )
            )
            if role is None:
                role = ProjectRole(
                    organization_id=organization_id, project_id=project_id, name=role_name
                )
                self.session.add(role)
                await self.session.flush()
            self.session.add(
                ProjectMembership(
                    account_id=account_id,
                    organization_id=organization_id,
                    project_id=project_id,
                    role_id=role.id,
                    status="active",
                )
            )
        await self.session.flush()

    async def delete_module_memberships(
        self, account_id: uuid.UUID, organization_id: uuid.UUID
    ) -> None:
        await self.session.execute(
            delete(ModuleMembership).where(
                ModuleMembership.account_id == account_id,
                ModuleMembership.organization_id == organization_id,
            )
        )

    async def delete_module_membership(self, membership: ModuleMembership) -> None:
        await self.session.delete(membership)
        await self.session.flush()

    async def list_module_members(
        self, organization_id: uuid.UUID, module_id: str, *, limit: int, offset: int
    ) -> tuple[Sequence[Any], int]:
        """The organization's users with a role in the module: (user id, name, email, role key,
        membership status), by name."""
        membership_join = (ModuleMembership.account_id == User.account_id) & (
            ModuleMembership.organization_id == User.organization_id
        )
        filters = (
            User.organization_id == organization_id,
            User.status != "removed",
            ModuleMembership.organization_id == organization_id,
            ModuleMembership.module_id == module_id,
        )
        total = (
            await self.session.scalar(
                select(func.count())
                .select_from(User)
                .join(ModuleMembership, membership_join)
                .where(*filters)
            )
            or 0
        )
        rows = await self.session.execute(
            select(
                User.id,
                User.name,
                User.email,
                ModuleMembership.role_key,
                ModuleMembership.status,
            )
            .join(ModuleMembership, membership_join)
            .where(*filters)
            .order_by(User.name, User.id)
            .limit(limit)
            .offset(offset)
        )
        return rows.all(), total

    # --- enabled modules ------------------------------------------------------------------------

    # --- custom roles ----------------------------------------------------------------------------

    async def custom_roles(self, organization_id: uuid.UUID) -> Sequence[CustomRole]:
        """The organization's custom roles (a few per module at most), by module then label."""
        result = await self.session.scalars(
            select(CustomRole)
            .where(CustomRole.organization_id == organization_id)
            .order_by(CustomRole.module_id, func.lower(CustomRole.label), CustomRole.id)
        )
        return result.all()

    async def get_custom_role(
        self, organization_id: uuid.UUID, role_id: uuid.UUID
    ) -> CustomRole | None:
        return await self.session.scalar(
            select(CustomRole).where(
                CustomRole.id == role_id, CustomRole.organization_id == organization_id
            )
        )

    async def custom_roles_by_id(
        self, organization_id: uuid.UUID, role_ids: Sequence[uuid.UUID]
    ) -> Sequence[CustomRole]:
        if not role_ids:
            return []
        result = await self.session.scalars(
            select(CustomRole).where(
                CustomRole.organization_id == organization_id, CustomRole.id.in_(role_ids)
            )
        )
        return result.all()

    async def custom_role_label_taken(
        self,
        organization_id: uuid.UUID,
        module_id: str,
        label: str,
        *,
        except_id: uuid.UUID | None = None,
    ) -> bool:
        statement = select(CustomRole.id).where(
            CustomRole.organization_id == organization_id,
            CustomRole.module_id == module_id,
            func.lower(CustomRole.label) == label.lower(),
        )
        if except_id is not None:
            statement = statement.where(CustomRole.id != except_id)
        return await self.session.scalar(statement.limit(1)) is not None

    async def add_custom_role(self, role: CustomRole) -> CustomRole:
        self.session.add(role)
        await self.session.flush()
        return role

    async def delete_custom_role(self, role: CustomRole) -> None:
        await self.session.delete(role)
        await self.session.flush()

    async def active_role_holders(self, organization_id: uuid.UUID) -> dict[tuple[str, str], int]:
        """How many active users hold each (module, role key) in the organization."""
        rows = await self.session.execute(
            select(ModuleMembership.module_id, ModuleMembership.role_key, func.count())
            .join(
                User,
                (User.account_id == ModuleMembership.account_id)
                & (User.organization_id == ModuleMembership.organization_id),
            )
            .where(
                ModuleMembership.organization_id == organization_id,
                ModuleMembership.status == "active",
                User.status == "active",
            )
            .group_by(ModuleMembership.module_id, ModuleMembership.role_key)
        )
        return {(module_id, key): int(n) for module_id, key, n in rows}

    async def module_role_usage(
        self, organization_id: uuid.UUID, module_id: str, role_key: str, now: datetime
    ) -> tuple[int, int]:
        """(people holding the role, suspended ones included; open invitations giving it)."""
        people = await self.session.scalar(
            select(func.count())
            .select_from(ModuleMembership)
            .where(
                ModuleMembership.organization_id == organization_id,
                ModuleMembership.module_id == module_id,
                ModuleMembership.role_key == role_key,
            )
        )
        invitations = await self.session.scalar(
            select(func.count())
            .select_from(Invitation)
            .where(
                Invitation.organization_id == organization_id,
                Invitation.accepted_at.is_(None),
                Invitation.revoked_at.is_(None),
                Invitation.expires_at > now,
                Invitation.module_roles[module_id].astext == role_key,
            )
        )
        return int(people or 0), int(invitations or 0)

    async def enabled_modules(self, organization_id: uuid.UUID) -> frozenset[str]:
        rows = await self.session.scalars(
            select(OrganizationModule.module_id).where(
                OrganizationModule.organization_id == organization_id,
                OrganizationModule.status == "active",
            )
        )
        return frozenset(rows.all())

    async def list_organization_modules(
        self, organization_id: uuid.UUID
    ) -> Sequence[OrganizationModule]:
        result = await self.session.scalars(
            select(OrganizationModule)
            .where(OrganizationModule.organization_id == organization_id)
            .order_by(OrganizationModule.module_id)
        )
        return result.all()

    async def add_organization_module(self, module: OrganizationModule) -> OrganizationModule:
        self.session.add(module)
        await self.session.flush()
        return module

    async def project_permissions(
        self,
        account_id: uuid.UUID,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
    ) -> frozenset[str]:
        result = await self.session.execute(
            select(ProjectMembership).where(
                ProjectMembership.account_id == account_id,
                ProjectMembership.organization_id == organization_id,
                ProjectMembership.project_id == project_id,
                ProjectMembership.status == "active",
            )
        )
        membership = result.scalar_one_or_none()
        if membership is None:
            return frozenset()
        rows = await self.session.scalars(
            select(ProjectRolePermission.permission).where(
                ProjectRolePermission.role_id == membership.role_id
            )
        )
        return frozenset(rows.all())

    async def list_project_roles(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> Sequence[ProjectRole]:
        result = await self.session.scalars(
            select(ProjectRole)
            .where(
                ProjectRole.organization_id == organization_id,
                ProjectRole.project_id == project_id,
            )
            .order_by(ProjectRole.name, ProjectRole.id)
        )
        return result.all()

    async def get_project_role(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, role_id: uuid.UUID
    ) -> ProjectRole | None:
        result = await self.session.execute(
            select(ProjectRole).where(
                ProjectRole.organization_id == organization_id,
                ProjectRole.project_id == project_id,
                ProjectRole.id == role_id,
            )
        )
        return result.scalar_one_or_none()

    async def project_role_permissions(self, role_id: uuid.UUID) -> frozenset[str]:
        rows = await self.session.scalars(
            select(ProjectRolePermission.permission).where(ProjectRolePermission.role_id == role_id)
        )
        return frozenset(rows.all())

    async def list_project_members(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[Sequence[Any], int]:
        membership_join = (ProjectMembership.account_id == User.account_id) & (
            ProjectMembership.organization_id == User.organization_id
        )
        filters = (
            User.organization_id == organization_id,
            ProjectMembership.organization_id == organization_id,
            ProjectMembership.project_id == project_id,
        )
        total = (
            await self.session.scalar(
                select(func.count())
                .select_from(User)
                .join(ProjectMembership, membership_join)
                .where(*filters)
            )
            or 0
        )
        rows = await self.session.execute(
            select(
                User.id,
                User.name,
                User.email,
                ProjectMembership.role_id,
                ProjectRole.name,
                ProjectMembership.status,
            )
            .join(ProjectMembership, membership_join)
            .outerjoin(ProjectRole, ProjectRole.id == ProjectMembership.role_id)
            .where(*filters)
            .order_by(User.name, User.id)
            .limit(limit)
            .offset(offset)
        )
        return rows.all(), total

    async def get_project_membership(
        self, account_id: uuid.UUID, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> ProjectMembership | None:
        result = await self.session.execute(
            select(ProjectMembership).where(
                ProjectMembership.account_id == account_id,
                ProjectMembership.organization_id == organization_id,
                ProjectMembership.project_id == project_id,
            )
        )
        return result.scalar_one_or_none()

    async def add_project_membership(self, membership: ProjectMembership) -> ProjectMembership:
        self.session.add(membership)
        await self.session.flush()
        return membership

    async def set_project_role(
        self,
        account_id: uuid.UUID,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        role_id: uuid.UUID,
    ) -> None:
        """Make the account an active member of the project with this role (or change its role)."""
        membership = await self.get_project_membership(account_id, organization_id, project_id)
        if membership is None:
            await self.add_project_membership(
                ProjectMembership(
                    account_id=account_id,
                    organization_id=organization_id,
                    project_id=project_id,
                    role_id=role_id,
                    status="active",
                )
            )
        else:
            membership.role_id = role_id
            membership.status = "active"
            await self.session.flush()

    async def delete_project_membership(self, membership: ProjectMembership) -> None:
        await self.session.delete(membership)
        await self.session.flush()

    async def set_project_membership_status(
        self,
        account_id: uuid.UUID,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        status: str,
    ) -> bool:
        result = await self.session.execute(
            select(ProjectMembership).where(
                ProjectMembership.account_id == account_id,
                ProjectMembership.organization_id == organization_id,
                ProjectMembership.project_id == project_id,
            )
        )
        membership = result.scalar_one_or_none()
        if membership is None:
            return False
        membership.status = status
        await self.session.flush()
        return True

    async def add_organization(self, organization: Organization) -> Organization:
        self.session.add(organization)
        await self.session.flush()
        return organization

    async def get_organization(
        self, organization_id: uuid.UUID, *, lock: bool = False
    ) -> Organization | None:
        """One organization. ``lock`` takes the row for update and re-reads it, so two changes to
        the same organization (a new logo, say) take turns and each sees the other's result."""
        query = select(Organization).where(Organization.id == organization_id)
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        result = await self.session.execute(query)
        return result.scalar_one_or_none()

    # --- roles ---------------------------------------------------------------------------------

    async def add_role(self, role: Role) -> Role:
        self.session.add(role)
        await self.session.flush()
        return role

    async def get_role(self, organization_id: uuid.UUID, role_id: uuid.UUID) -> Role | None:
        result = await self.session.execute(
            select(Role).where(Role.organization_id == organization_id, Role.id == role_id)
        )
        return result.scalar_one_or_none()

    async def get_role_by_name(self, organization_id: uuid.UUID, name: str) -> Role | None:
        result = await self.session.execute(
            select(Role).where(Role.organization_id == organization_id, Role.name == name)
        )
        return result.scalar_one_or_none()

    async def list_roles(self, organization_id: uuid.UUID) -> Sequence[Role]:
        result = await self.session.scalars(
            select(Role).where(Role.organization_id == organization_id).order_by(Role.name)
        )
        return result.all()

    async def role_usage(self, organization_id: uuid.UUID, role_id: uuid.UUID) -> tuple[int, int]:
        """How many users and open invitations use this role."""
        users = await self.session.scalar(
            select(func.count())
            .select_from(User)
            .where(User.organization_id == organization_id, User.role_id == role_id)
        )
        invites = await self.session.scalar(
            select(func.count())
            .select_from(Invitation)
            .where(
                Invitation.organization_id == organization_id,
                Invitation.role_id == role_id,
                Invitation.accepted_at.is_(None),
                Invitation.revoked_at.is_(None),
            )
        )
        return users or 0, invites or 0

    async def user_counts_by_role(self, organization_id: uuid.UUID) -> dict[uuid.UUID, int]:
        rows = await self.session.execute(
            select(User.role_id, func.count())
            .where(User.organization_id == organization_id)
            .group_by(User.role_id)
        )
        return {role_id: count for role_id, count in rows.all()}

    async def delete_role(self, role: Role) -> None:
        await self.session.delete(role)
        await self.session.flush()

    # --- users ---------------------------------------------------------------------------------

    async def add_user(self, user: User) -> User:
        self.session.add(user)
        await self.session.flush()
        return user

    async def get_user(self, organization_id: uuid.UUID, user_id: uuid.UUID) -> User | None:
        result = await self.session.execute(
            select(User).where(User.organization_id == organization_id, User.id == user_id)
        )
        return result.scalar_one_or_none()

    async def get_user_by_account(
        self, organization_id: uuid.UUID, account_id: uuid.UUID
    ) -> User | None:
        result = await self.session.execute(
            select(User).where(
                User.organization_id == organization_id,
                User.account_id == account_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_user_by_email(self, organization_id: uuid.UUID, email: str) -> User | None:
        result = await self.session.execute(
            select(User).where(User.organization_id == organization_id, User.email == email)
        )
        return result.scalar_one_or_none()

    async def find_user_for_login(self, email: str) -> User | None:
        """Look a user up by email across organizations, before the organization is known.

        Only works after ``bind_login_email``: the database policy lets that one row through. The
        role is not loaded here (row level security hides it until the organization is bound); the
        caller loads it with ``load_role`` once it has bound the organization.
        """
        # An account can belong to several organizations, so the same email can match several
        # users. Pick one deterministically: an active user first, then the organization signed in
        # to most recently, then the oldest membership. The caller can switch organization after.
        result = await self.session.execute(
            select(User)
            .where(User.email == email)
            .options(lazyload(User.role))
            .order_by(
                (User.status == "active").desc(),
                User.last_login_at.desc().nulls_last(),
                User.created_at,
                User.id,
            )
            .limit(1)
        )
        return result.scalars().first()

    async def load_role(self, user: User) -> None:
        """(Re)load ``user.role``. Call after the organization is bound."""
        await self.session.refresh(user, attribute_names=["role"])

    async def lock_active_administrators(self, organization_id: uuid.UUID) -> list[uuid.UUID]:
        """Lock the organization's active Administrators and return their ids.

        Two admins removing each other at once would otherwise leave zero (section 6): the second
        transaction waits here until the first has committed, then sees the real count.
        """
        rows = await self.session.execute(
            select(User.id)
            .join(Role, Role.id == User.role_id)
            .where(
                User.organization_id == organization_id,
                User.status == "active",
                Role.is_system.is_(True),
            )
            .with_for_update(of=User)
        )
        return [row[0] for row in rows.all()]

    async def list_members(
        self, organization_id: uuid.UUID, *, limit: int, offset: int, query: str | None
    ) -> tuple[list[Any], int]:
        """Users and pending invitations as one list (pending ones show as "invited")."""
        users = (
            select(
                literal("user").label("kind"),
                User.id.label("id"),
                User.name.label("name"),
                cast(User.email, User.email.type).label("email"),
                Role.is_system.label("is_org_admin"),
                User.account_id.label("account_id"),
                cast(null(), JSONB).label("module_roles"),
                User.status.label("status"),
                User.last_login_at.label("last_login_at"),
                cast(null(), DateTime(timezone=True)).label("expires_at"),
                User.created_at.label("created_at"),
                cast(null(), String).label("target_type"),
                cast(null(), String).label("target_module_id"),
            )
            .join(Role, Role.id == User.role_id)
            .where(User.organization_id == organization_id, User.status != "removed")
        )
        invitations = (
            select(
                literal("invitation").label("kind"),
                Invitation.id,
                func.coalesce(Invitation.name, "").label("name"),
                cast(Invitation.email, Invitation.email.type).label("email"),
                Role.is_system.label("is_org_admin"),
                cast(null(), Uuid).label("account_id"),
                Invitation.module_roles.label("module_roles"),
                literal("invited").label("status"),
                cast(null(), DateTime(timezone=True)).label("last_login_at"),
                Invitation.expires_at.label("expires_at"),
                Invitation.created_at.label("created_at"),
                # Only a scoped invitation (one module or one project) says what it is for.
                func.nullif(Invitation.target_type, "organization").label("target_type"),
                Invitation.target_module_id.label("target_module_id"),
            )
            .join(Role, Role.id == Invitation.role_id)
            .where(
                Invitation.organization_id == organization_id,
                Invitation.accepted_at.is_(None),
                Invitation.revoked_at.is_(None),
            )
        )
        if query:
            needle = f"%{query.lower()}%"
            users = users.where(or_(func.lower(User.name).like(needle), User.email.ilike(needle)))
            invitations = invitations.where(
                or_(
                    func.lower(func.coalesce(Invitation.name, "")).like(needle),
                    Invitation.email.ilike(needle),
                )
            )
        combined = union_all(users, invitations).subquery()
        total = await self.session.scalar(select(func.count()).select_from(combined)) or 0
        rows = await self.session.execute(
            select(combined).order_by(combined.c.name, combined.c.email).limit(limit).offset(offset)
        )
        return list(rows.all()), total

    # --- invitations ---------------------------------------------------------------------------

    async def add_invitation(self, invitation: Invitation) -> Invitation:
        self.session.add(invitation)
        await self.session.flush()
        return invitation

    async def get_open_invitation(
        self, organization_id: uuid.UUID, invitation_id: uuid.UUID
    ) -> Invitation | None:
        result = await self.session.execute(
            select(Invitation).where(
                Invitation.organization_id == organization_id,
                Invitation.id == invitation_id,
                Invitation.accepted_at.is_(None),
                Invitation.revoked_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def get_open_admin_invitation(self, organization_id: uuid.UUID) -> Invitation | None:
        result = await self.session.execute(
            select(Invitation)
            .join(Role, Role.id == Invitation.role_id)
            .where(
                Invitation.organization_id == organization_id,
                Role.is_system.is_(True),
                Invitation.accepted_at.is_(None),
                Invitation.revoked_at.is_(None),
            )
            .order_by(Invitation.created_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def revoke_open_invitations(
        self, organization_id: uuid.UUID, email: str, now: datetime
    ) -> int:
        result = await self.session.execute(
            update(Invitation)
            .where(
                Invitation.organization_id == organization_id,
                Invitation.email == email,
                Invitation.accepted_at.is_(None),
                Invitation.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    async def open_invitation_for_email_exists(self, email: str) -> bool:
        """Across organizations. Only works after ``bind_login_email`` (database policy)."""
        found = await self.session.scalar(
            select(Invitation.id)
            .where(
                Invitation.email == email,
                Invitation.accepted_at.is_(None),
                Invitation.revoked_at.is_(None),
            )
            .limit(1)
        )
        return found is not None

    async def find_open_invitation_by_hash(
        self, token_hash: str, now: datetime
    ) -> Invitation | None:
        """Look at a still-usable invitation without consuming it. Needs ``bind_invite_hash``."""
        result = await self.session.execute(
            select(Invitation)
            .where(
                Invitation.token_hash == token_hash,
                Invitation.accepted_at.is_(None),
                Invitation.revoked_at.is_(None),
                Invitation.expires_at > now,
            )
            .options(lazyload(Invitation.role))
        )
        return result.scalar_one_or_none()

    async def consume_invitation(self, token_hash: str, now: datetime) -> bool:
        """Mark an invitation accepted, in ONE statement.

        Check-then-update in Python would let two simultaneous clicks both succeed and create two
        users; this lets exactly one win (zero rows means someone already did, or it is invalid).
        """
        result = await self.session.execute(
            update(Invitation)
            .where(
                Invitation.token_hash == token_hash,
                Invitation.accepted_at.is_(None),
                Invitation.revoked_at.is_(None),
                Invitation.expires_at > now,
            )
            .values(accepted_at=now)
            .execution_options(synchronize_session=False)
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    # --- password reset ------------------------------------------------------------------------

    async def add_reset_token(self, token: PasswordResetToken) -> None:
        self.session.add(token)
        await self.session.flush()

    async def invalidate_reset_tokens(self, user_id: uuid.UUID, now: datetime) -> None:
        await self.session.execute(
            update(PasswordResetToken)
            .where(PasswordResetToken.user_id == user_id, PasswordResetToken.used_at.is_(None))
            .values(used_at=now)
        )

    async def find_reset_token(self, token_hash: str) -> PasswordResetToken | None:
        result = await self.session.execute(
            select(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash)
        )
        return result.scalar_one_or_none()

    async def consume_reset_token(self, token_id: uuid.UUID, now: datetime) -> bool:
        """Single use, in ONE statement (same reasoning as ``consume_invitation``)."""
        result = await self.session.execute(
            update(PasswordResetToken)
            .where(
                PasswordResetToken.id == token_id,
                PasswordResetToken.used_at.is_(None),
                PasswordResetToken.expires_at > now,
            )
            .values(used_at=now)
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    # --- sessions ------------------------------------------------------------------------------

    async def revoke_user_sessions(
        self, user_id: uuid.UUID, now: datetime, *, except_family: uuid.UUID | None = None
    ) -> None:
        stmt = update(RefreshToken).where(
            RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None)
        )
        if except_family is not None:
            stmt = stmt.where(RefreshToken.family_id != except_family)
        await self.session.execute(stmt.values(revoked_at=now))

    async def revoke_family(self, user_id: uuid.UUID, family_id: uuid.UUID, now: datetime) -> int:
        result = await self.session.execute(
            update(RefreshToken)
            .where(
                RefreshToken.user_id == user_id,
                RefreshToken.family_id == family_id,
                RefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    async def list_sessions(self, user_id: uuid.UUID, now: datetime) -> list[Any]:
        """One row per live login session: when it started, last used, and where from."""
        live = (
            RefreshToken.user_id == user_id,
            RefreshToken.revoked_at.is_(None),
            RefreshToken.expires_at > now,
        )
        latest = (
            select(RefreshToken.family_id, RefreshToken.user_agent, RefreshToken.ip)
            .ext(distinct_on(RefreshToken.family_id))
            .where(*live)
            .order_by(RefreshToken.family_id, RefreshToken.created_at.desc())
            .subquery()
        )
        span = (
            select(
                RefreshToken.family_id,
                func.min(RefreshToken.created_at).label("started_at"),
                func.max(RefreshToken.last_used_at).label("last_used_at"),
            )
            .where(*live)
            .group_by(RefreshToken.family_id)
            .subquery()
        )
        rows = await self.session.execute(
            select(
                span.c.family_id,
                span.c.started_at,
                span.c.last_used_at,
                latest.c.user_agent,
                latest.c.ip,
            )
            .join(latest, latest.c.family_id == span.c.family_id)
            .order_by(span.c.last_used_at.desc())
        )
        return list(rows.all())

    # --- idempotency ---------------------------------------------------------------------------

    async def get_idempotency(self, key: str) -> IdempotencyKey | None:
        return await self.session.get(IdempotencyKey, key)

    async def add_idempotency(self, record: IdempotencyKey) -> None:
        self.session.add(record)
        await self.session.flush()

    # --- access requests (the public form; no tenant, so no organization filter) ----------------

    async def add_access_request(self, request: AccessRequest) -> AccessRequest:
        self.session.add(request)
        await self.session.flush()
        return request

    async def get_pending_access_request(self, email: str) -> AccessRequest | None:
        result = await self.session.execute(
            select(AccessRequest).where(
                AccessRequest.email == email, AccessRequest.status == "pending"
            )
        )
        return result.scalar_one_or_none()

    async def get_access_request(self, request_id: uuid.UUID) -> AccessRequest | None:
        return await self.session.get(AccessRequest, request_id)

    async def list_access_requests(self, status: str | None, limit: int) -> Sequence[AccessRequest]:
        query = select(AccessRequest).order_by(AccessRequest.created_at, AccessRequest.id)
        if status:
            query = query.where(AccessRequest.status == status)
        return (await self.session.scalars(query.limit(limit))).all()

    # --- audit ---------------------------------------------------------------------------------

    async def add_audit(self, **values: object) -> None:
        """Append one entry. Plain INSERT without RETURNING on purpose: Postgres also applies the
        SELECT policy to returned rows, and an organization-less security event (a failed login for
        an unknown email) must be writable but never readable by a tenant."""
        await self.session.execute(insert(AuditLog).values(id=uuid.uuid4(), **values))

    async def list_audit(
        self,
        organization_id: uuid.UUID,
        *,
        limit: int,
        offset: int,
        category: str | None,
        query: str | None,
    ) -> tuple[Sequence[AuditLog], int]:
        where: list[Any] = [AuditLog.organization_id == organization_id]
        if category:
            where.append(AuditLog.category == category)
        if query:
            needle = f"%{query.lower()}%"
            where.append(
                or_(
                    func.lower(AuditLog.action).like(needle),
                    func.lower(AuditLog.detail).like(needle),
                    func.lower(AuditLog.actor_label).like(needle),
                )
            )
        total = await self.session.scalar(select(func.count()).select_from(AuditLog).where(*where))
        rows = await self.session.scalars(
            select(AuditLog)
            .where(*where)
            .order_by(AuditLog.created_at.desc(), AuditLog.id)
            .limit(limit)
            .offset(offset)
        )
        return rows.all(), total or 0

    async def purge_used_reset_tokens(self, now: datetime) -> int:
        """For a scheduled job: drop used or expired password reset tokens."""
        result = await self.session.execute(
            delete(PasswordResetToken).where(
                or_(PasswordResetToken.used_at.is_not(None), PasswordResetToken.expires_at < now)
            )
        )
        return int(result.rowcount or 0)  # type: ignore[attr-defined]
