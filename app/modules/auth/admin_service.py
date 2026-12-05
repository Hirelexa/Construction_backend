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
from app.modules.auth.errors import LastAdministratorError, SystemRoleLockedError
from app.modules.auth.models import AuditLog, Role, RolePermission, User
from app.modules.auth.permissions import unknown_permissions
from app.modules.auth.repository import AuthRepository
from app.modules.auth.service import IdentityService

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
