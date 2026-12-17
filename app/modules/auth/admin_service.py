"""Administration: users, roles and the audit log (docs/AUTH_REQUIREMENTS.md sections 6 and 8).

Rules enforced here, in the service layer, so a router or a future job cannot bypass them:
- Nobody changes their own role or status, and only an Administrator touches an Administrator.
- No privilege escalation: you cannot grant, assign or invite beyond the permissions you hold.
- The Administrator role is locked, and the last active Administrator can never be demoted,
  suspended or deleted (the admin rows are locked FOR UPDATE, so two admins removing each other at
  once cannot leave zero).
- A role in use cannot be deleted. Everything is scoped to the caller's organization.
"""

import csv
import io
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.auth_service import AuthContext, ClientInfo, resolve_permissions
from app.modules.auth.errors import (
    LastAdministratorError,
    ModuleNotEnabledError,
    SystemRoleLockedError,
)
from app.modules.auth.models import (
    AuditLog,
    ModuleMembership,
    ModuleRole,
    Role,
    RolePermission,
    User,
)
from app.modules.auth.module_access import ensure_may_grant_module_role
from app.modules.auth.modules import MODULE_HEAD_PERMISSIONS
from app.modules.auth.permissions import ADMINISTRATOR, MODULE_PERMISSIONS, unknown_permissions
from app.modules.auth.repository import AuthRepository
from app.modules.auth.service import IdentityService
from app.modules.hrms.interface import ensure_hrms_employee
from app.modules.projects.models import ProjectMembership, ProjectRole
from app.modules.projects.repository import ProjectRepository

EXPORT_LIMIT = 10_000
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _now() -> datetime:
    return datetime.now(UTC)


def csv_safe(value: object) -> str:
    """Stop a spreadsheet from running a cell as a formula (CSV injection)."""
    text = "" if value is None else str(value)
    return f"'{text}" if text.startswith(_FORMULA_START) else text


class AdminService:
    def __init__(self, identity: IdentityService) -> None:
        self.identity = identity
        self.session = identity.session
        self.repo = AuthRepository(identity.session)

    def _audit(self, actor: AuthContext, client: ClientInfo) -> Any:
        return actor.audit(ip=client.ip, request_id=client.request_id)

    # --- users ---------------------------------------------------------------------------------

    async def _target(self, actor: AuthContext, user_id: uuid.UUID) -> User:
        user = await self.repo.get_user(actor.organization.id, user_id)
        if user is None:
            raise NotFoundError("User not found.")  # also for another organization's id
        return user

    @staticmethod
    def _guard_target(actor: AuthContext, target: User) -> None:
        if target.id == actor.user.id:
            raise ForbiddenError("You cannot change your own role or status.")
        target_role = target.role
        actor_role = actor.user.role
        if target_role is None or actor_role is None:
            raise NotFoundError("Role not found.")
        if target_role.is_system and not actor_role.is_system:
            raise ForbiddenError("Only an Administrator can change an Administrator.")

    async def _ensure_not_last_admin(self, organization_id: uuid.UUID, target: User) -> None:
        if target.role is not None and target.role.is_system and target.status == "active":
            active = await self.repo.lock_active_administrators(organization_id)
            if active == [target.id]:
                raise LastAdministratorError

    async def update_member(
        self,
        actor: AuthContext,
        user_id: uuid.UUID,
        *,
        role_id: uuid.UUID | None,
        status: str | None,
        client: ClientInfo,
    ) -> User:
        org = actor.organization.id
        target = await self._target(actor, user_id)
        self._guard_target(actor, target)
        context = self._audit(actor, client)

        if role_id is not None and role_id != target.role_id:
            role = await self.repo.get_role(org, role_id)
            if role is None:
                raise NotFoundError("Role not found.")
            actor_role = actor.user.role
            if actor_role is None:
                raise NotFoundError("Role not found.")
            if role.is_system and not actor_role.is_system:
                raise ForbiddenError("Only an Administrator can make someone an Administrator.")
            if not resolve_permissions(role) <= actor.permissions:
                raise ForbiddenError("You cannot assign a role with permissions you do not hold.")
            if not role.is_system:
                await self._ensure_not_last_admin(org, target)
            if target.role is None:
                raise NotFoundError("Role not found.")
            old = target.role.name
            target.role = role
            await self.identity.record_audit(
                context,
                organization_id=org,
                category="Users",
                action="Changed role",
                target_type="user",
                target_id=target.id,
                detail=f"{target.email}: {old} to {role.name}",
            )

        if status is not None and status != target.status:
            if status == "suspended":
                await self._ensure_not_last_admin(org, target)
                await self.repo.revoke_user_sessions(target.id, _now())  # out at once
                if target.account_id is not None:
                    await self.repo.set_all_membership_status(target.account_id, org, "suspended")
            elif status == "active" and target.account_id is not None:
                await self.repo.set_organization_membership_status(target.account_id, org, "active")
            target.status = status
            await self.identity.record_audit(
                context,
                organization_id=org,
                category="Users",
                action="Suspended user" if status == "suspended" else "Reactivated user",
                target_type="user",
                target_id=target.id,
                detail=target.email,
            )
        await self.session.commit()
        await self.session.refresh(target, attribute_names=["role"])
        return target

    async def delete_member(
        self, actor: AuthContext, user_id: uuid.UUID, client: ClientInfo
    ) -> None:
        org = actor.organization.id
        target = await self._target(actor, user_id)
        self._guard_target(actor, target)
        await self._ensure_not_last_admin(org, target)
        await self.identity.record_audit(
            self._audit(actor, client),
            organization_id=org,
            category="Users",
            action="Deleted user",
            target_type="user",
            target_id=target.id,
            detail=target.email,
        )
        if target.account_id is not None:
            await self.repo.set_all_membership_status(target.account_id, org, "suspended")
        await self.session.delete(target)
        await self.session.commit()

    # --- roles ---------------------------------------------------------------------------------

    def _check_permissions(self, actor: AuthContext, permissions: set[str]) -> None:
        if bad := unknown_permissions(permissions):
            raise UnprocessableError(
                "Unknown permission.",
                details=[
                    {"field": "permissions", "message": f"Unknown permission: {p}"}
                    for p in sorted(bad)
                ],
            )
        actor_role = actor.user.role
        if actor_role is None:
            raise ForbiddenError
        if not actor_role.is_system and not permissions <= actor.permissions:
            raise ForbiddenError("You cannot grant permissions you do not hold.")

    async def create_role(
        self,
        actor: AuthContext,
        *,
        name: str,
        description: str,
        permissions: set[str],
        client: ClientInfo,
    ) -> Role:
        org = actor.organization.id
        self._check_permissions(actor, permissions)
        if await self.repo.get_role_by_name(org, name):
            raise ConflictError("A role with this name already exists.")
        role = await self.repo.add_role(
            Role(
                organization_id=org,
                name=name,
                description=description,
                permissions=[RolePermission(permission=p) for p in sorted(permissions)],
            )
        )
        crm_permissions = frozenset(
            p for p in permissions if p in MODULE_PERMISSIONS and not p.startswith("hrms:")
        )
        crm_module = await self.repo.get_organization_module(org, "crm")
        if crm_module is not None and crm_module.status == "active":
            existing_crm = {mr.name for mr in await self.repo.list_module_roles(org, "crm")}
            if name not in existing_crm:
                created_module_role = await self.repo.add_module_role(
                    ModuleRole(
                        organization_id=org,
                        module_id="crm",
                        name=name,
                        description=description,
                    )
                )
                if crm_permissions:
                    await self.repo.replace_module_role_permissions(
                        created_module_role.id, crm_permissions
                    )
        projects, _ = await ProjectRepository(self.session).list(org, limit=200, offset=0)
        for project in projects:
            existing_project_roles = {
                pr.name for pr in await self.repo.list_project_roles(org, project.id)
            }
            if name in existing_project_roles:
                continue
            created_project_role = await self.repo.add_project_role(
                ProjectRole(
                    organization_id=org,
                    project_id=project.id,
                    name=name,
                    description=description,
                )
            )
            if crm_permissions:
                await self.repo.replace_project_role_permissions(
                    created_project_role.id, crm_permissions
                )
        await self.identity.record_audit(
            self._audit(actor, client),
            organization_id=org,
            category="Roles",
            action="Created role",
            target_type="role",
            target_id=role.id,
            detail=f"{name}: {len(permissions)} permissions",
        )
        await self.session.commit()
        return role

    async def update_role(
        self,
        actor: AuthContext,
        role_id: uuid.UUID,
        *,
        name: str | None,
        description: str | None,
        permissions: set[str] | None,
        client: ClientInfo,
    ) -> Role:
        org = actor.organization.id
        role = await self.repo.get_role(org, role_id)
        if role is None:
            raise NotFoundError("Role not found.")
        if role.is_system:
            raise SystemRoleLockedError
        actor_role = actor.user.role
        if actor_role is None:
            raise ForbiddenError
        if role.id == actor.user.role_id and not actor_role.is_system:
            raise ForbiddenError("You cannot change the permissions of your own role.")
        changes: list[str] = []
        previous_name = role.name
        if name is not None and name != role.name:
            if await self.repo.get_role_by_name(org, name):
                raise ConflictError("A role with this name already exists.")
            changes.append(f"renamed from {role.name}")
            role.name = name
        if description is not None:
            role.description = description
        if permissions is not None:
            self._check_permissions(actor, permissions)
            before = {p.permission for p in role.permissions}
            added, removed = sorted(permissions - before), sorted(before - permissions)
            role.permissions = [RolePermission(permission=p) for p in sorted(permissions)]
            changes += [f"+{p}" for p in added] + [f"-{p}" for p in removed]
        await self._sync_crm_module_role(org, previous_name, role, permissions)
        await self.identity.record_audit(
            self._audit(actor, client),
            organization_id=org,
            category="Roles",
            action="Updated role",
            target_type="role",
            target_id=role.id,
            detail=f"{role.name}: {' '.join(changes) or 'no permission changes'}",
        )
        await self.session.commit()
        await self.session.refresh(role, attribute_names=["permissions"])
        return role

    async def _sync_crm_module_role(
        self,
        organization_id: uuid.UUID,
        previous_name: str,
        role: Role,
        permissions: set[str] | None,
    ) -> None:
        """Sync matching CRM module roles when an org role is edited in Site configuration."""
        crm_permissions = (
            frozenset(
                p for p in permissions if p in MODULE_PERMISSIONS and not p.startswith("hrms:")
            )
            if permissions is not None
            else None
        )
        for module_role in await self.repo.list_module_roles(organization_id, "crm"):
            if module_role.name != previous_name or module_role.name == ADMINISTRATOR:
                continue
            module_role.name = role.name
            module_role.description = role.description
            if crm_permissions is not None:
                await self.repo.replace_module_role_permissions(module_role.id, crm_permissions)
        for project_role in await self.repo.list_org_project_roles_by_name(
            organization_id, previous_name
        ):
            if project_role.name == ADMINISTRATOR:
                continue
            project_role.name = role.name
            project_role.description = role.description
            if crm_permissions is not None:
                await self.repo.replace_project_role_permissions(project_role.id, crm_permissions)

    async def delete_role(self, actor: AuthContext, role_id: uuid.UUID, client: ClientInfo) -> None:
        org = actor.organization.id
        role = await self.repo.get_role(org, role_id)
        if role is None:
            raise NotFoundError("Role not found.")
        if role.is_system:
            raise SystemRoleLockedError
        users, invites = await self.repo.role_usage(org, role.id)
        if users or invites:
            raise ConflictError(
                f"This role is in use by {users} user(s) and {invites} pending invitation(s)."
            )
        for module_role in await self.repo.list_module_roles(org, "crm"):
            if module_role.name != role.name:
                continue
            m_users, m_invites = await self.repo.module_role_usage(org, module_role.id)
            if m_users or m_invites:
                raise ConflictError(
                    f"This role is in use in CRM by {m_users} user(s) "
                    f"and {m_invites} pending invitation(s)."
                )
            await self.repo.delete_module_role(module_role)
        for project_role in await self.repo.list_org_project_roles_by_name(org, role.name):
            p_users, p_invites = await self.repo.project_role_usage(org, project_role.id)
            if p_users or p_invites:
                raise ConflictError(
                    f"This role is in use on a project by {p_users} user(s) "
                    f"and {p_invites} pending invitation(s)."
                )
            await self.repo.delete_project_role(project_role)
        await self.identity.record_audit(
            self._audit(actor, client),
            organization_id=org,
            category="Roles",
            action="Deleted role",
            target_type="role",
            target_id=role.id,
            detail=role.name,
        )
        await self.repo.delete_role(role)
        await self.session.commit()

    # --- module roles: custom roles made by an Administrator or the head of the module ------------

    async def _module_role_ceiling(
        self, actor: AuthContext, module_id: str
    ) -> frozenset[str] | None:
        """The permissions the actor may put in a module role; None for an Administrator (any)."""
        actor_role = actor.user.role
        if actor_role is None:
            raise ForbiddenError
        if actor_role.is_system:
            return None
        if actor.account is None:
            raise ForbiddenError
        return await self.repo.module_permissions(
            actor.account.id, actor.organization.id, module_id
        )

    async def _module_role_for_change(
        self, actor: AuthContext, role_id: uuid.UUID
    ) -> tuple[ModuleRole, frozenset[str], frozenset[str] | None]:
        """Load a custom role the actor may change, with its permissions and the actor's ceiling."""
        org = actor.organization.id
        role = await self.repo.get_module_role_in_org(org, role_id)
        if role is None:
            raise NotFoundError("Role not found.")
        self._custom_roles_available(role.module_id)
        if role.is_default or role.key is not None or role.name == ADMINISTRATOR:
            raise ForbiddenError("A built-in role cannot be changed or deleted.")
        if not await self.repo.is_module_enabled(org, role.module_id):
            raise ModuleNotEnabledError
        ceiling = await self._module_role_ceiling(actor, role.module_id)
        current = await self.repo.module_role_permissions(role.id)
        if ceiling is not None and not current <= ceiling:
            raise ForbiddenError("You cannot change a role with permissions you do not hold.")
        if ceiling is not None and actor.account is not None:
            own = await self.repo.get_module_membership(actor.account.id, org, role.module_id)
            if own is not None and own.role_id == role.id:
                raise ForbiddenError("You cannot change your own role.")
        return role, current, ceiling

    @staticmethod
    def _custom_roles_available(module_id: str) -> None:
        if module_id not in MODULE_HEAD_PERMISSIONS:
            raise UnprocessableError("Custom roles are not available for this module yet.")

    @staticmethod
    def _check_module_role_permissions(
        module_id: str, permissions: frozenset[str], ceiling: frozenset[str] | None
    ) -> None:
        if not permissions:
            raise UnprocessableError(
                "Choose at least one permission.",
                details=[{"field": "permissions", "message": "Choose at least one permission."}],
            )
        if bad := unknown_permissions(set(permissions)):
            raise UnprocessableError(
                "Unknown permission.",
                details=[
                    {"field": "permissions", "message": f"Unknown permission: {p}"}
                    for p in sorted(bad)
                ],
            )
        if not all(p.startswith(f"{module_id}:") for p in permissions):
            raise UnprocessableError(
                "A role can only hold permissions of its own module.",
                details=[{"field": "permissions"}],
            )
        if ceiling is not None and not permissions <= ceiling:
            raise ForbiddenError("You cannot give a role permissions you do not hold.")
        if ceiling is not None and MODULE_HEAD_PERMISSIONS[module_id] in permissions:
            raise ForbiddenError("Only an Administrator can make a role that manages access.")

    async def create_module_role(
        self,
        actor: AuthContext,
        module_id: str,
        *,
        name: str,
        description: str,
        permissions: frozenset[str],
        client: ClientInfo,
    ) -> ModuleRole:
        org = actor.organization.id
        self._custom_roles_available(module_id)
        if not await self.repo.is_module_enabled(org, module_id):
            raise ModuleNotEnabledError
        ceiling = await self._module_role_ceiling(actor, module_id)
        self._check_module_role_permissions(module_id, permissions, ceiling)
        if await self.repo.get_module_role(org, module_id, name):
            raise ConflictError("A role with this name already exists.")
        role = await self.repo.add_module_role(
            ModuleRole(organization_id=org, module_id=module_id, name=name, description=description)
        )
        await self.repo.replace_module_role_permissions(role.id, permissions)
        await self.identity.record_audit(
            self._audit(actor, client),
            organization_id=org,
            category="Roles",
            action="Created module role",
            target_type="module_role",
            target_id=role.id,
            detail=f"{module_id}: {name}, {len(permissions)} permissions",
        )
        await self.session.commit()
        return role

    async def update_module_role(
        self,
        actor: AuthContext,
        role_id: uuid.UUID,
        *,
        name: str | None,
        description: str | None,
        permissions: frozenset[str] | None,
        client: ClientInfo,
    ) -> tuple[ModuleRole, frozenset[str]]:
        org = actor.organization.id
        role, current, ceiling = await self._module_role_for_change(actor, role_id)
        changes: list[str] = []
        if name is not None and name != role.name:
            if await self.repo.get_module_role(org, role.module_id, name):
                raise ConflictError("A role with this name already exists.")
            changes.append(f"renamed from {role.name}")
            role.name = name
        if description is not None:
            role.description = description
        result = current
        if permissions is not None:
            self._check_module_role_permissions(role.module_id, permissions, ceiling)
            changes += [f"+{p}" for p in sorted(permissions - current)]
            changes += [f"-{p}" for p in sorted(current - permissions)]
            await self.repo.replace_module_role_permissions(role.id, permissions)
            result = permissions
        await self.identity.record_audit(
            self._audit(actor, client),
            organization_id=org,
            category="Roles",
            action="Updated module role",
            target_type="module_role",
            target_id=role.id,
            detail=f"{role.module_id}: {role.name} {' '.join(changes) or 'no permission changes'}",
        )
        await self.session.commit()
        return role, result

    async def delete_module_role(
        self, actor: AuthContext, role_id: uuid.UUID, client: ClientInfo
    ) -> None:
        org = actor.organization.id
        role, _, _ = await self._module_role_for_change(actor, role_id)
        members, invites = await self.repo.module_role_usage(org, role.id)
        if members or invites:
            raise ConflictError(
                f"This role is in use by {members} person(s) and {invites} pending invitation(s)."
            )
        await self.identity.record_audit(
            self._audit(actor, client),
            organization_id=org,
            category="Roles",
            action="Deleted module role",
            target_type="module_role",
            target_id=role.id,
            detail=f"{role.module_id}: {role.name}",
        )
        await self.repo.delete_module_role(role)
        await self.session.commit()

    # --- scoped module and project access -------------------------------------------------------

    async def _active_organization_user(self, actor: AuthContext, target: User) -> None:
        if target.status != "active":
            raise ForbiddenError("Access cannot be granted to a suspended user.")
        if target.account_id is None:
            raise NotFoundError("User not found.")
        membership = await self.repo.get_organization_membership(
            target.account_id, actor.organization.id
        )
        if membership is None or membership.status != "active":
            raise ForbiddenError("The user is not an active member of this organization.")

    async def _check_scoped_role_permissions(
        self,
        actor: AuthContext,
        permissions: frozenset[str],
        *,
        module_id: str | None = None,
        project_id: uuid.UUID | None = None,
    ) -> None:
        actor_role = actor.user.role
        if actor_role is None:
            raise ForbiddenError
        if actor_role.is_system:
            return
        if actor.account is None:
            raise ForbiddenError
        if module_id is not None:
            held = await self.repo.module_permissions(
                actor.account.id, actor.organization.id, module_id
            )
        elif project_id is not None:
            held = await self.repo.project_permissions(
                actor.account.id, actor.organization.id, project_id
            )
        else:
            raise ValueError("A module_id or project_id is required.")
        if not permissions <= held:
            raise ForbiddenError("You cannot assign a role with permissions you do not hold.")

    async def set_module_member_role(
        self,
        actor: AuthContext,
        module_id: str,
        user_id: uuid.UUID,
        role_id: uuid.UUID,
        client: ClientInfo,
    ) -> None:
        org = actor.organization.id
        if not await self.repo.is_module_enabled(org, module_id):
            raise ModuleNotEnabledError
        target = await self._target(actor, user_id)
        self._guard_target(actor, target)
        await self._active_organization_user(actor, target)
        role = await self.repo.get_module_role_by_id(org, module_id, role_id)
        if role is None:
            raise NotFoundError("Module role not found.")
        await ensure_may_grant_module_role(self.repo, actor, module_id, role)

        membership = await self.repo.get_module_membership(target.account_id, org, module_id)
        action = "Changed module role" if membership else "Granted module access"
        previous = membership.role_id if membership else None
        if membership is None:
            await self.repo.add_module_membership(
                ModuleMembership(
                    account_id=target.account_id,
                    organization_id=org,
                    module_id=module_id,
                    role_id=role.id,
                    status="active",
                )
            )
        else:
            membership.role_id = role.id
            await self.session.flush()
        owner = target.role is not None and target.role.is_system
        if module_id == "hrms" and role.key != "contractor" and not owner:
            # Whoever works in HRMS for the organization is also one of its employees (a
            # contractor's staff work for the contractor; the organization's Administrators run
            # it). Links or creates their record once.
            await ensure_hrms_employee(self.session, org, target.email, target.name, target.id)
        await self.identity.record_audit(
            self._audit(actor, client),
            organization_id=org,
            category="Users",
            action=action,
            target_type="module_membership",
            target_id=target.id,
            detail=f"{module_id}: {previous or 'none'} to {role.name}",
        )
        await self.session.commit()

    async def set_module_member_status(
        self,
        actor: AuthContext,
        module_id: str,
        user_id: uuid.UUID,
        status: str,
        client: ClientInfo,
    ) -> None:
        org = actor.organization.id
        target = await self._target(actor, user_id)
        self._guard_target(actor, target)
        membership = await self.repo.get_module_membership(target.account_id, org, module_id)
        if membership is None:
            raise NotFoundError("Module membership not found.")
        if status == "active":
            await self._active_organization_user(actor, target)
            if membership.role_id is not None:
                held_role = await self.repo.get_module_role_by_id(
                    org, module_id, membership.role_id
                )
                if held_role is not None:
                    await ensure_may_grant_module_role(self.repo, actor, module_id, held_role)
        if membership.status != status:
            membership.status = status
            await self.identity.record_audit(
                self._audit(actor, client),
                organization_id=org,
                category="Users",
                action=(
                    "Reactivated module access" if status == "active" else "Suspended module access"
                ),
                target_type="module_membership",
                target_id=target.id,
                detail=module_id,
            )
        await self.session.commit()

    async def remove_module_member(
        self, actor: AuthContext, module_id: str, user_id: uuid.UUID, client: ClientInfo
    ) -> None:
        org = actor.organization.id
        target = await self._target(actor, user_id)
        self._guard_target(actor, target)
        membership = await self.repo.get_module_membership(target.account_id, org, module_id)
        if membership is None:
            raise NotFoundError("Module membership not found.")
        await self.repo.delete_module_membership(membership)
        await self.identity.record_audit(
            self._audit(actor, client),
            organization_id=org,
            category="Users",
            action="Removed module access",
            target_type="module_membership",
            target_id=target.id,
            detail=module_id,
        )
        await self.session.commit()

    async def _project(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> None:
        if await ProjectRepository(self.session).get(organization_id, project_id) is None:
            raise NotFoundError("Project not found.")

    async def set_project_member_role(
        self,
        actor: AuthContext,
        project_id: uuid.UUID,
        user_id: uuid.UUID,
        role_id: uuid.UUID,
        client: ClientInfo,
    ) -> None:
        org = actor.organization.id
        await self._project(org, project_id)
        target = await self._target(actor, user_id)
        self._guard_target(actor, target)
        await self._active_organization_user(actor, target)
        role = await self.repo.get_project_role(org, project_id, role_id)
        if role is None:
            raise NotFoundError("Project role not found.")
        permissions = await self.repo.project_role_permissions(role.id)
        await self._check_scoped_role_permissions(actor, permissions, project_id=project_id)

        membership = await self.repo.get_project_membership(target.account_id, org, project_id)
        action = "Changed project role" if membership else "Granted project access"
        previous = membership.role_id if membership else None
        if membership is None:
            await self.repo.add_project_membership(
                ProjectMembership(
                    account_id=target.account_id,
                    organization_id=org,
                    project_id=project_id,
                    role_id=role.id,
                    status="active",
                )
            )
        else:
            membership.role_id = role.id
            await self.session.flush()
        await self.identity.record_audit(
            self._audit(actor, client),
            organization_id=org,
            category="Users",
            action=action,
            target_type="project_membership",
            target_id=target.id,
            detail=f"{project_id}: {previous or 'none'} to {role.name}",
        )
        await self.session.commit()

    async def set_project_member_status(
        self,
        actor: AuthContext,
        project_id: uuid.UUID,
        user_id: uuid.UUID,
        status: str,
        client: ClientInfo,
    ) -> None:
        org = actor.organization.id
        await self._project(org, project_id)
        target = await self._target(actor, user_id)
        self._guard_target(actor, target)
        membership = await self.repo.get_project_membership(target.account_id, org, project_id)
        if membership is None:
            raise NotFoundError("Project membership not found.")
        if status == "active":
            await self._active_organization_user(actor, target)
            permissions = await self.repo.project_role_permissions(membership.role_id)
            await self._check_scoped_role_permissions(actor, permissions, project_id=project_id)
        if membership.status != status:
            membership.status = status
            await self.identity.record_audit(
                self._audit(actor, client),
                organization_id=org,
                category="Users",
                action=(
                    "Reactivated project access"
                    if status == "active"
                    else "Suspended project access"
                ),
                target_type="project_membership",
                target_id=target.id,
                detail=str(project_id),
            )
        await self.session.commit()

    async def remove_project_member(
        self, actor: AuthContext, project_id: uuid.UUID, user_id: uuid.UUID, client: ClientInfo
    ) -> None:
        org = actor.organization.id
        await self._project(org, project_id)
        target = await self._target(actor, user_id)
        self._guard_target(actor, target)
        membership = await self.repo.get_project_membership(target.account_id, org, project_id)
        if membership is None:
            raise NotFoundError("Project membership not found.")
        await self.repo.delete_project_membership(membership)
        await self.identity.record_audit(
            self._audit(actor, client),
            organization_id=org,
            category="Users",
            action="Removed project access",
            target_type="project_membership",
            target_id=target.id,
            detail=str(project_id),
        )
        await self.session.commit()

    # --- audit log -----------------------------------------------------------------------------

    async def export_audit_csv(
        self, actor: AuthContext, *, category: str | None, query: str | None
    ) -> AsyncIterator[str]:
        """Stream the audit log as CSV, newest first, capped at EXPORT_LIMIT rows."""
        header = io.StringIO()
        csv.writer(header).writerow(
            ["time", "actor", "category", "action", "target", "detail", "ip"]
        )
        yield header.getvalue()
        sent = 0
        while sent < EXPORT_LIMIT:
            rows, _ = await self.repo.list_audit(
                actor.organization.id, limit=1000, offset=sent, category=category, query=query
            )
            if not rows:
                break
            buffer = io.StringIO()
            writer = csv.writer(buffer)
            for e in rows:
                writer.writerow(
                    [
                        csv_safe(e.created_at.isoformat()),
                        csv_safe(e.actor_label),
                        csv_safe(e.category),
                        csv_safe(e.action),
                        csv_safe(e.target_type),
                        csv_safe(e.detail),
                        csv_safe(e.ip),
                    ]
                )
            yield buffer.getvalue()
            sent += len(rows)


def audit_row(entry: AuditLog) -> dict[str, Any]:
    return {
        "id": entry.id,
        "created_at": entry.created_at,
        "actor_label": entry.actor_label,
        "category": entry.category,
        "action": entry.action,
        "target_type": entry.target_type,
        "target_id": entry.target_id,
        "detail": entry.detail,
        "ip": entry.ip,
    }
