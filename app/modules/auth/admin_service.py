"""Administration: users, their module roles and the audit log.

Rules enforced here, in the service layer, so a router or a future job cannot bypass them:
- Nobody changes their own access or status, and only an organization admin touches one.
- Module roles are pre-defined (catalogue.py) or the organization's custom roles, and only in
  modules enabled for the organization.
- The last active organization admin can never be demoted, suspended or deleted (the admin rows are
  locked FOR UPDATE, so two admins removing each other at once cannot leave zero).
Everything is scoped to the caller's organization.
"""

import csv
import io
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from app.core.errors import ForbiddenError, NotFoundError
from app.modules.auth.auth_service import AuthContext, ClientInfo
from app.modules.auth.custom_roles import check_role_keys
from app.modules.auth.errors import LastAdministratorError
from app.modules.auth.models import AuditLog, User
from app.modules.auth.permissions import ADMINISTRATOR, MEMBER
from app.modules.auth.repository import AuthRepository
from app.modules.auth.service import IdentityService
from app.modules.projects.models import ProjectMembership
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
        if user is None or user.status == "removed":
            raise NotFoundError("User not found.")  # also for another organization's id
        return user

    @staticmethod
    def _guard_target(actor: AuthContext, target: User) -> None:
        if target.id == actor.user.id:
            raise ForbiddenError("You cannot change your own access or status.")
        target_role = target.role
        actor_role = actor.user.role
        if target_role is None or actor_role is None:
            raise NotFoundError("Role not found.")
        if target_role.is_system and not actor_role.is_system:
            raise ForbiddenError("Only an organization admin can change an organization admin.")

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
        status: str | None,
        is_org_admin: bool | None,
        module_roles: dict[str, str | None] | None,
        client: ClientInfo,
    ) -> User:
        """Change a user's status, organization admin flag and module roles.

        In ``module_roles`` a role key sets that module's role, None removes the module, and a
        module that is not mentioned is left as it is.
        """
        org = actor.organization.id
        target = await self._target(actor, user_id)
        self._guard_target(actor, target)
        context = self._audit(actor, client)

        if (
            is_org_admin is not None
            and target.role is not None
            and is_org_admin != target.role.is_system
        ):
            if not is_org_admin:
                await self._ensure_not_last_admin(org, target)
            role = await self.repo.get_role_by_name(org, ADMINISTRATOR if is_org_admin else MEMBER)
            if role is None:
                raise NotFoundError("Role not found.")
            target.role = role
            if target.account_id is not None:
                membership = await self.repo.get_organization_membership(target.account_id, org)
                if membership is not None:
                    membership.role_id = role.id
            await self.identity.record_audit(
                context,
                organization_id=org,
                category="Users",
                action=("Made" if is_org_admin else "Removed") + " organization admin",
                target_type="user",
                target_id=target.id,
                detail=target.email,
            )

        if module_roles:
            await self._set_module_roles(actor, target, module_roles, client)

        if status is not None and status != target.status:
            if status == "suspended":
                await self._ensure_not_last_admin(org, target)
                await self.repo.revoke_user_sessions(target.id, _now())  # out at once
                if target.account_id is not None:
                    await self.repo.set_all_membership_status(target.account_id, org, "suspended")
            elif status == "active" and target.account_id is not None:
                await self.repo.set_all_membership_status(target.account_id, org, "active")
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

    async def _set_module_roles(
        self,
        actor: AuthContext,
        target: User,
        module_roles: dict[str, str | None],
        client: ClientInfo,
    ) -> None:
        org = actor.organization.id
        await check_role_keys(self.repo, org, module_roles)
        if target.status != "active":
            raise ForbiddenError("Access cannot be changed for a suspended user.")
        for module_id, role_key in sorted(module_roles.items()):
            membership = await self.repo.get_module_membership(target.account_id, org, module_id)
            before = membership.role_key if membership else None
            if role_key == before:
                continue
            if role_key is None:
                if membership is None:
                    continue
                await self.repo.delete_module_membership(membership)
            else:
                await self.repo.set_module_role(target.account_id, org, module_id, role_key)
            await self.identity.record_audit(
                self._audit(actor, client),
                organization_id=org,
                category="Users",
                action="Changed module role",
                target_type="user",
                target_id=target.id,
                detail=f"{target.email} {module_id}: {before or 'none'} to {role_key or 'none'}",
            )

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
        # Removed, not erased: about a hundred tables (bookings, payments, the append-only audit
        # log...) record who did what, and those records must keep saying so.
        await self.repo.revoke_user_sessions(target.id, _now())  # out at once
        if target.account_id is not None:
            await self.repo.set_all_membership_status(target.account_id, org, "suspended")
            await self.repo.delete_module_memberships(target.account_id, org)
        target.status = "removed"
        await self.session.commit()

    # --- module access (one module's members) ---------------------------------------------------

    async def set_module_member_role(
        self,
        actor: AuthContext,
        module_id: str,
        user_id: uuid.UUID,
        role_key: str,
        client: ClientInfo,
    ) -> None:
        """Give the user this role in the module (or change it), through the same checks and audit
        as editing the user. A suspended module membership stays suspended."""
        target = await self._target(actor, user_id)
        self._guard_target(actor, target)
        org = actor.organization.id
        before = await self.repo.get_module_membership(target.account_id, org, module_id)
        was_suspended = before is not None and before.status == "suspended"
        await self._set_module_roles(actor, target, {module_id: role_key}, client)
        if was_suspended:
            membership = await self.repo.get_module_membership(target.account_id, org, module_id)
            if membership is not None:
                membership.status = "suspended"
        await self.session.commit()

    async def set_module_member_status(
        self,
        actor: AuthContext,
        module_id: str,
        user_id: uuid.UUID,
        status: str,
        client: ClientInfo,
    ) -> None:
        """Pause (``suspended``) or restore (``active``) the user's access to one module."""
        target = await self._target(actor, user_id)
        self._guard_target(actor, target)
        org = actor.organization.id
        membership = await self.repo.get_module_membership(target.account_id, org, module_id)
        if membership is None:
            raise NotFoundError("Module member not found.")
        if membership.status == status:
            return
        membership.status = status
        await self.identity.record_audit(
            self._audit(actor, client),
            organization_id=org,
            category="Users",
            action=(
                "Suspended module access" if status == "suspended" else "Reactivated module access"
            ),
            target_type="user",
            target_id=target.id,
            detail=f"{target.email} {module_id}",
        )
        await self.session.commit()

    async def remove_module_member(
        self, actor: AuthContext, module_id: str, user_id: uuid.UUID, client: ClientInfo
    ) -> None:
        """Take the module away from the user (as editing the user with no role there)."""
        target = await self._target(actor, user_id)
        self._guard_target(actor, target)
        await self._set_module_roles(actor, target, {module_id: None}, client)
        await self.session.commit()

    # --- project access ------------------------------------------------------------------------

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
        self, actor: AuthContext, permissions: frozenset[str], *, project_id: uuid.UUID
    ) -> None:
        if actor.is_org_admin:
            return
        if actor.account is None:
            raise ForbiddenError
        held = await self.repo.project_permissions(
            actor.account.id, actor.organization.id, project_id
        )
        if not permissions <= held:
            raise ForbiddenError("You cannot assign a role with permissions you do not hold.")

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
