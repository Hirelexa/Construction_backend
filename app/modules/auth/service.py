"""Identity use cases. This is the only place in the module that commits."""

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.security.passwords import PasswordService, check_password_policy
from app.db.tenancy import bind_account, bind_login_email, bind_tenant
from app.modules.auth.hrms_roles import HRMS_DEFAULT_ROLES
from app.modules.auth.models import (
    Account,
    ModuleMembership,
    ModuleRole,
    ModuleRolePermission,
    Organization,
    OrganizationMembership,
    OrganizationModule,
    Role,
    RolePermission,
    User,
)
from app.modules.auth.modules import MODULE_IDS
from app.modules.auth.permissions import ALL_PERMISSIONS, DEFAULT_ROLES
from app.modules.auth.repository import AuthRepository

_SLUG_INVALID = re.compile(r"[^a-z0-9]+")


def slugify(name: str) -> str:
    slug = _SLUG_INVALID.sub("-", name.lower()).strip("-")
    return slug[:80] or "organization"


@dataclass(frozen=True)
class AuditContext:
    """Who did it and from where. Resolved by the server, never supplied by the client."""

    actor_label: str
    actor_id: uuid.UUID | None = None
    ip: str | None = None
    request_id: str | None = None


class IdentityService:
    def __init__(self, session: AsyncSession, passwords: PasswordService) -> None:
        self.session = session
        self.repo = AuthRepository(session)
        self.passwords = passwords

    @staticmethod
    def _module_permissions(
        module_id: str, role_permissions: frozenset[str], is_system: bool
    ) -> frozenset[str]:
        if is_system:
            if module_id == "hrms":
                return frozenset(p for p in ALL_PERMISSIONS if p.startswith("hrms:"))
            return frozenset(
                p
                for p in ALL_PERMISSIONS
                if not p.startswith("hrms:")
                and p not in {"users:invite", "users:manage", "roles:manage", "audit:view"}
            )
        if module_id == "hrms":
            return frozenset(p for p in role_permissions if p.startswith("hrms:"))
        return frozenset(
            p
            for p in role_permissions
            if not p.startswith("hrms:")
            and p not in {"users:invite", "users:manage", "roles:manage", "audit:view"}
        )

    async def record_audit(
        self,
        context: AuditContext,
        *,
        organization_id: uuid.UUID | None,
        category: str,
        action: str,
        target_type: str | None = None,
        target_id: uuid.UUID | None = None,
        detail: str = "",
    ) -> None:
        """Append an audit entry in the caller's transaction (rolled back with the change)."""
        await self.repo.add_audit(
            organization_id=organization_id,
            actor_id=context.actor_id,
            actor_label=context.actor_label,
            category=category,
            action=action,
            target_type=target_type,
            target_id=target_id,
            detail=detail[:500],
            ip=context.ip,
            request_id=context.request_id,
        )

    async def create_organization(
        self,
        name: str,
        context: AuditContext,
        *,
        commit: bool = True,
        modules: Sequence[str] | None = None,
    ) -> Organization:
        """Create an organization with its default roles and the modules it has (both by default).
        ``commit=False`` joins the caller's transaction (support registration creates the invitation
        and idempotency record too)."""
        chosen = list(MODULE_IDS if modules is None else dict.fromkeys(modules))
        unknown = [m for m in chosen if m not in MODULE_IDS]
        if unknown or not chosen:
            raise UnprocessableError(
                "Choose at least one known module.", details=[{"field": "modules"}]
            )
        organization = Organization(id=uuid.uuid4(), name=name.strip(), slug=slugify(name))
        # Bind first: the row level security policies only allow writes for the bound organization.
        await bind_tenant(self.session, organization.id)
        try:
            await self.repo.add_organization(organization)
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("An organization with this name already exists.") from exc
        for module_id in ("crm", "hrms"):
            self.session.add(
                OrganizationModule(
                    organization_id=organization.id,
                    module_id=module_id,
                    status="active",
                )
            )
        for default in DEFAULT_ROLES:
            await self.repo.add_role(
                Role(
                    organization_id=organization.id,
                    name=default.name,
                    description=default.description,
                    is_system=default.is_system,
                    permissions=[RolePermission(permission=p) for p in sorted(default.permissions)],
                )
            )
        for module_id in chosen:
            await self.enable_module(organization.id, module_id, None)
        await self.record_audit(
            context,
            organization_id=organization.id,
            category="Security",
            action="Created organization",
            target_type="organization",
            target_id=organization.id,
            detail=organization.name,
        )
        if commit:
            await self.session.commit()
        return organization

    async def enable_module(
        self, organization_id: uuid.UUID, module_id: str, enabled_by: uuid.UUID | None
    ) -> bool:
        """Switch a module on and give it its default roles. Idempotent: enabling a module the
        company already has changes nothing and creates no second set of roles. Returns True when
        something changed. Does not commit."""
        row = await self.repo.get_organization_module(organization_id, module_id)
        changed = False
        if row is None:
            await self.repo.add_organization_module(
                OrganizationModule(
                    organization_id=organization_id,
                    module_id=module_id,
                    status="active",
                    enabled_by=enabled_by,
                )
            )
            changed = True
        elif row.status != "active":
            row.status = "active"
            row.suspended_at = None
            changed = True
        if not await self.repo.list_module_roles(organization_id, module_id):
            await self._seed_module_roles(organization_id, module_id)
            changed = True
        return changed

    async def suspend_module(self, organization_id: uuid.UUID, module_id: str) -> bool:
        """Switch a module off without deleting anything: its roles and members stay and work again
        when it is re-enabled. Returns True when something changed. Does not commit."""
        row = await self.repo.get_organization_module(organization_id, module_id)
        if row is None or row.status != "active":
            return False
        row.status = "suspended"
        row.suspended_at = datetime.now(UTC)
        await self.session.flush()
        return True

    async def _seed_module_roles(self, organization_id: uuid.UUID, module_id: str) -> None:
        if module_id == "hrms":
            # Only the organization Administrator carries over: CRM roles such as Project manager,
            # Accounts or Viewer are not HRMS roles, and HRMS has its own (HRMS_DEFAULT_ROLES).
            for default in DEFAULT_ROLES:
                if not default.is_system:
                    continue
                await self._add_module_role(
                    organization_id,
                    module_id,
                    default.name,
                    default.description,
                    self._module_permissions(module_id, default.permissions, default.is_system),
                )
            for hrms_role in HRMS_DEFAULT_ROLES:
                await self._add_module_role(
                    organization_id,
                    module_id,
                    hrms_role.name,
                    hrms_role.description,
                    hrms_role.permissions,
                    key=hrms_role.key,
                )
            return
        for default in DEFAULT_ROLES:
            permissions = self._module_permissions(
                module_id, default.permissions, default.is_system
            )
            if not permissions:  # the no-access Member role has nothing to give a CRM user
                continue
            await self._add_module_role(
                organization_id, module_id, default.name, default.description, permissions
            )

    async def _add_module_role(
        self,
        organization_id: uuid.UUID,
        module_id: str,
        name: str,
        description: str,
        permissions: frozenset[str],
        *,
        key: str | None = None,
    ) -> None:
        module_role = ModuleRole(
            organization_id=organization_id,
            module_id=module_id,
            name=name,
            description=description,
            key=key,
            is_default=key is not None,
        )
        await self.repo.add_module_role(module_role)
        for permission in sorted(permissions):
            await self.repo.add_module_role_permission(
                ModuleRolePermission(role_id=module_role.id, permission=permission)
            )

    async def create_user(
        self,
        organization_id: uuid.UUID,
        *,
        role_name: str | None = None,
        role_id: uuid.UUID | None = None,
        email: str,
        name: str,
        password: str,
        context: AuditContext,
        commit: bool = True,
    ) -> User:
        """Create a user with a policy-checked password, in a role given by name or id.

        Used by invitation acceptance (``commit=False``: the user, the audit entry and the session
        are one transaction) and by the seed command."""
        email = email.strip().lower()
        check_password_policy(password, email=email, name=name)
        await bind_tenant(self.session, organization_id)
        if role_id is not None:
            role = await self.repo.get_role(organization_id, role_id)
        elif role_name is not None:
            role = await self.repo.get_role_by_name(organization_id, role_name)
        else:
            raise ValueError("create_user needs a role_name or a role_id")
        if role is None:
            raise NotFoundError("Role not found.")
        await bind_login_email(self.session, email)
        account = await self.repo.find_account_for_login(email)
        password_hash = await self.passwords.hash_async(password)
        if account is None:
            account = Account(
                id=uuid.uuid4(),
                email=email,
                name=name.strip(),
                password_hash=password_hash,
                status="active",
            )
            self.session.add(account)
            await self.session.flush()
        await bind_account(self.session, account.id)
        await bind_tenant(self.session, organization_id)
        membership = await self.repo.get_organization_membership(account.id, organization_id)
        if membership is None:
            await self.repo.add_organization_membership(
                OrganizationMembership(
                    account_id=account.id,
                    organization_id=organization_id,
                    role_id=role.id,
                    status="active",
                )
            )
        existing = await self.repo.get_user_by_account(organization_id, account.id)
        if existing is not None:
            existing.name = name.strip()
            existing.password_hash = password_hash
            existing.status = "active"
            existing.role = role
            existing.role_id = role.id
            if commit:
                await self.record_audit(
                    context,
                    organization_id=organization_id,
                    category="Users",
                    action="Updated existing user for invitation",
                    target_type="user",
                    target_id=existing.id,
                    detail=existing.email,
                )
                await self.session.commit()
            return existing
        # An organization role gives CRM access by name. It reaches HRMS only for the
        # Administrator: every other HRMS role is granted on purpose (docs A-8).
        for module_id in ("crm", "hrms") if role.is_system else ("crm",):
            module_role = await self.repo.get_module_role(organization_id, module_id, role.name)
            if module_role is None:
                continue
            if await self.repo.module_role_permission_count(module_role.id) == 0:
                continue
            await self.repo.add_module_membership(
                ModuleMembership(
                    account_id=account.id,
                    organization_id=organization_id,
                    module_id=module_id,
                    role_id=module_role.id,
                    status="active",
                )
            )
        user = User(
            organization_id=organization_id,
            account_id=account.id,
            role=role,
            email=email,
            name=name.strip(),
            password_hash=password_hash,
        )
        try:
            await self.repo.add_user(user)
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("A user with this email already exists.") from exc
        await self.record_audit(
            context,
            organization_id=organization_id,
            category="Users",
            action="Created user",
            target_type="user",
            target_id=user.id,
            detail=user.email,
        )
        if commit:
            await self.session.commit()
        return user
