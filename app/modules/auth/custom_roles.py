"""Custom roles: an organization admin's own roles for a module, next to the pre-defined ones.

- A custom role belongs to one organization and one module, and is made only of that module's
  permission keys: never another module's, never the administration keys (those come with being an
  organization admin, not with a role).
- Its label is unique in the module (ignoring case), the pre-defined roles' labels included.
- It is held as ``custom:<id>``, wherever a pre-defined key would be. A key is accepted only when
  the role exists in the caller's organization for that module.
- Changes apply to everyone holding it on their next request (permissions are resolved per request).
- It cannot be deleted while anyone holds it or an open invitation gives it.
Commits are made here.
"""

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.modules.auth.auth_service import AuthContext, ClientInfo
from app.modules.auth.catalogue import (
    MODULES,
    ROLES,
    custom_role_id,
    custom_role_key,
    get_role,
    module_of,
    module_permissions,
)
from app.modules.auth.errors import RoleInUseError
from app.modules.auth.models import CustomRole
from app.modules.auth.permissions import ADMIN_PERMISSIONS, is_valid_permission
from app.modules.auth.repository import AuthRepository
from app.modules.auth.schemas_admin import (
    AccessCatalogueOut,
    CatalogueModuleOut,
    CatalogueRoleOut,
    CustomRoleCreate,
    CustomRoleOut,
    CustomRoleUpdate,
)
from app.modules.auth.service import IdentityService

_MODULE_LABELS = {m.id: m.label for m in MODULES}


async def check_role_keys(
    repo: AuthRepository, organization_id: uuid.UUID, module_roles: Mapping[str, str | None]
) -> None:
    """Every role given must be in a module enabled for the organization and be a pre-defined
    role of that module or one of the organization's custom roles for it. ``None`` (take the
    module away) is always fine. 422 listing every problem."""
    enabled = await repo.enabled_modules(organization_id)
    wanted = {m: key for m, key in module_roles.items() if key is not None}
    ids = [i for key in wanted.values() if (i := custom_role_id(key)) is not None]
    custom = {
        (r.module_id, custom_role_key(r.id))
        for r in await repo.custom_roles_by_id(organization_id, ids)
    }
    problems = []
    for module_id, key in sorted(wanted.items()):
        field = f"module_roles.{module_id}"
        if module_id not in enabled:
            problems.append({"field": field, "message": "Not enabled for your organization."})
        elif get_role(module_id, key) is None and (module_id, key) not in custom:
            problems.append({"field": field, "message": f"Unknown role: {key}"})
    if problems:
        raise UnprocessableError("Check the module roles.", details=problems)


async def role_labels(
    repo: AuthRepository, organization_id: uuid.UUID, module_roles: Mapping[str, str]
) -> dict[str, str]:
    """The label of each module's role, pre-defined or custom ("Custom role" if it is gone)."""
    ids = [i for key in module_roles.values() if (i := custom_role_id(key)) is not None]
    custom = {
        custom_role_key(r.id): r.label for r in await repo.custom_roles_by_id(organization_id, ids)
    }
    labels = {}
    for module_id, key in module_roles.items():
        role = get_role(module_id, key)
        labels[module_id] = role.label if role else custom.get(key, "Custom role")
    return labels


def _check_permissions(module_id: str, keys: list[str]) -> list[str]:
    """The module's own keys, sorted and once each; 422 naming every key that is not one."""
    problems = []
    for key in sorted(set(keys)):
        if key in ADMIN_PERMISSIONS:
            message = f"{key}: administration permissions come with being an organization admin."
        elif not is_valid_permission(key):
            message = f"{key}: unknown permission."
        elif module_of(key) != module_id:
            message = f"{key}: not a {_MODULE_LABELS[module_id]} permission."
        else:
            continue
        problems.append({"field": "permissions", "message": message})
    if problems:
        raise UnprocessableError("Check the permissions.", details=problems)
    return sorted(set(keys))


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


class CustomRoleService:
    def __init__(self, identity: IdentityService) -> None:
        self.identity = identity
        self.session = identity.session
        self.repo = AuthRepository(identity.session)

    async def catalogue(self, actor: AuthContext) -> AccessCatalogueOut:
        org = actor.organization.id
        holders = await self.repo.active_role_holders(org)
        custom = await self.repo.custom_roles(org)
        modules = []
        for module in MODULES:
            if module.id not in actor.enabled_modules:
                continue
            roles = [
                CatalogueRoleOut(
                    key=role.key,
                    label=role.label,
                    description=role.description,
                    permissions=sorted(role.permissions),
                    custom=False,
                    id=None,
                    user_count=holders.get((module.id, role.key), 0),
                )
                for role in ROLES[module.id]
            ] + [
                CatalogueRoleOut(
                    key=custom_role_key(r.id),
                    label=r.label,
                    description=r.description,
                    permissions=sorted(r.permissions),
                    custom=True,
                    id=r.id,
                    user_count=holders.get((module.id, custom_role_key(r.id)), 0),
                )
                for r in custom
                if r.module_id == module.id
            ]
            modules.append(
                CatalogueModuleOut(
                    id=module.id,
                    label=module.label,
                    permissions=module_permissions(module.id),
                    roles=roles,
                )
            )
        return AccessCatalogueOut(modules=modules)

    async def _out(self, role: CustomRole) -> CustomRoleOut:
        key = custom_role_key(role.id)
        holders = await self.repo.active_role_holders(role.organization_id)
        return CustomRoleOut(
            id=role.id,
            key=key,
            module_id=role.module_id,
            label=role.label,
            description=role.description,
            permissions=sorted(role.permissions),
            user_count=holders.get((role.module_id, key), 0),
        )

    async def _check_label(
        self, org: uuid.UUID, module_id: str, label: str, except_id: uuid.UUID | None = None
    ) -> None:
        taken = any(r.label.lower() == label.lower() for r in ROLES[module_id])
        if taken or await self.repo.custom_role_label_taken(
            org, module_id, label, except_id=except_id
        ):
            raise ConflictError(
                f"{_MODULE_LABELS[module_id]} already has a role called {label!r}. "
                "Choose another name."
            )

    async def _get(self, actor: AuthContext, role_id: uuid.UUID) -> CustomRole:
        role = await self.repo.get_custom_role(actor.organization.id, role_id)
        if role is None:
            raise NotFoundError("Role not found.")  # also for another organization's id
        return role

    async def _commit(self, module_id: str, label: str) -> None:
        try:
            await self.session.commit()
        except IntegrityError as exc:  # two admins naming a role the same at once
            await self.session.rollback()
            raise ConflictError(
                f"{_MODULE_LABELS[module_id]} already has a role called {label!r}. "
                "Choose another name."
            ) from exc

    async def create(
        self, actor: AuthContext, data: CustomRoleCreate, client: ClientInfo
    ) -> CustomRoleOut:
        org = actor.organization.id
        if data.module_id not in actor.enabled_modules:
            raise UnprocessableError(
                "Check the module.",
                details=[{"field": "module_id", "message": "Not enabled for your organization."}],
            )
        permissions = _check_permissions(data.module_id, data.permissions)
        await self._check_label(org, data.module_id, data.label)
        role = await self.repo.add_custom_role(
            CustomRole(
                organization_id=org,
                module_id=data.module_id,
                label=data.label,
                description=data.description,
                permissions=permissions,
            )
        )
        await self.identity.record_audit(
            actor.audit(ip=client.ip, request_id=client.request_id),
            organization_id=org,
            category="Roles",
            action="Created role",
            target_type="custom_role",
            target_id=role.id,
            detail=f"{data.module_id}: {role.label} ({', '.join(permissions) or 'no permissions'})",
        )
        await self._commit(role.module_id, role.label)
        return await self._out(role)

    async def update(
        self, actor: AuthContext, role_id: uuid.UUID, data: CustomRoleUpdate, client: ClientInfo
    ) -> CustomRoleOut:
        org = actor.organization.id
        role = await self._get(actor, role_id)
        changes = []
        if data.label is not None and data.label != role.label:
            await self._check_label(org, role.module_id, data.label, except_id=role.id)
            changes.append(f"renamed {role.label!r} to {data.label!r}")
            role.label = data.label
        if data.description is not None and data.description != role.description:
            role.description = data.description
            changes.append("description changed")
        if data.permissions is not None:
            permissions = _check_permissions(role.module_id, data.permissions)
            before = set(role.permissions)
            added = sorted(set(permissions) - before)
            removed = sorted(before - set(permissions))
            changes += [f"+{k}" for k in added] + [f"-{k}" for k in removed]
            if added or removed:
                role.permissions = permissions
        if changes:
            await self.identity.record_audit(
                actor.audit(ip=client.ip, request_id=client.request_id),
                organization_id=org,
                category="Roles",
                action="Updated role",
                target_type="custom_role",
                target_id=role.id,
                detail=f"{role.module_id}: {role.label}: {', '.join(changes)}"[:500],
            )
        await self._commit(role.module_id, role.label)
        await self.session.refresh(role)
        return await self._out(role)

    async def delete(self, actor: AuthContext, role_id: uuid.UUID, client: ClientInfo) -> None:
        org = actor.organization.id
        role = await self._get(actor, role_id)
        people, invitations = await self.repo.module_role_usage(
            org, role.module_id, custom_role_key(role.id), datetime.now(UTC)
        )
        if people or invitations:
            raise RoleInUseError(
                f"Used by {_plural(people, 'person', 'people')} and "
                f"{_plural(invitations, 'pending invitation', 'pending invitations')}. "
                "Give them another role first."
            )
        await self.identity.record_audit(
            actor.audit(ip=client.ip, request_id=client.request_id),
            organization_id=org,
            category="Roles",
            action="Deleted role",
            target_type="custom_role",
            target_id=role.id,
            detail=f"{role.module_id}: {role.label}",
        )
        await self.repo.delete_custom_role(role)
        await self.session.commit()
