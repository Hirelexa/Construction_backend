"""Identity use cases. This is the only place in the module that commits."""

import re
import uuid
from dataclasses import dataclass

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError
from app.core.security.passwords import PasswordService, check_password_policy
from app.db.tenancy import bind_account, bind_login_email, bind_tenant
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
from app.modules.auth.modules import HRMS_DEFAULT_ROLES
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
        self, name: str, context: AuditContext, *, commit: bool = True
    ) -> Organization:
        """Create an organization with its default roles. ``commit=False`` joins the caller's
        transaction (support registration creates the invitation and idempotency record too)."""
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
        for default in DEFAULT_ROLES:
            role = await self.repo.get_role_by_name(organization.id, default.name)
            if role is None:
                continue
            for module_id in ("crm", "hrms"):
                permissions = self._module_permissions(
                    module_id, default.permissions, default.is_system
                )
                module_role = ModuleRole(
                    organization_id=organization.id,
                    module_id=module_id,
                    name=default.name,
                    description=default.description,
                )
                await self.repo.add_module_role(module_role)
                for permission in sorted(permissions):
                    await self.repo.add_module_role_permission(
                        ModuleRolePermission(role_id=module_role.id, permission=permission)
                    )
        for hrms_default in HRMS_DEFAULT_ROLES:
            module_role = ModuleRole(
                organization_id=organization.id,
                module_id="hrms",
                name=hrms_default.name,
                description=hrms_default.description,
                key=hrms_default.key,
                is_default=True,
            )
            await self.repo.add_module_role(module_role)
            for permission in sorted(hrms_default.permissions):
                await self.repo.add_module_role_permission(
                    ModuleRolePermission(role_id=module_role.id, permission=permission)
                )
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
        for module_id in ("crm", "hrms"):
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
