"""Identity use cases. This is the only place in the module that commits."""

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.security.passwords import PasswordService, check_password_policy
from app.db.tenancy import bind_account, bind_login_email, bind_tenant
from app.modules.auth.catalogue import LEGACY_ROLE_MAP, MODULE_IDS
from app.modules.auth.models import (
    Account,
    Organization,
    OrganizationMembership,
    OrganizationModule,
    Role,
    User,
)
from app.modules.auth.permissions import ADMINISTRATOR, DEFAULT_ROLES, MEMBER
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
        modules: Sequence[str] = MODULE_IDS,
        commit: bool = True,
    ) -> Organization:
        """Create an organization with its two organization roles and its enabled modules.

        ``commit=False`` joins the caller's transaction (support registration creates the
        invitation and idempotency record too)."""
        if unknown := set(modules) - set(MODULE_IDS):
            raise UnprocessableError(f"Unknown module(s): {', '.join(sorted(unknown))}.")
        organization = Organization(id=uuid.uuid4(), name=name.strip(), slug=slugify(name))
        # Bind first: the row level security policies only allow writes for the bound organization.
        await bind_tenant(self.session, organization.id)
        try:
            await self.repo.add_organization(organization)
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("An organization with this name already exists.") from exc
        for default in DEFAULT_ROLES:
            await self.repo.add_role(
                Role(
                    organization_id=organization.id,
                    name=default.name,
                    description=default.description,
                    is_system=default.is_system,
                )
            )
        for module_id in sorted(set(modules)):
            await self.repo.add_organization_module(
                OrganizationModule(organization_id=organization.id, module_id=module_id)
            )
        await self.record_audit(
            context,
            organization_id=organization.id,
            category="Security",
            action="Created organization",
            target_type="organization",
            target_id=organization.id,
            detail=f"{organization.name} ({', '.join(sorted(set(modules)))})",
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
        module_roles: dict[str, str] | None = None,
        email: str,
        name: str,
        password: str,
        context: AuditContext,
        commit: bool = True,
    ) -> User:
        """Create a user with a policy-checked password and their module roles.

        The organization role (Administrator or Member) is given by name or id. An old role name
        such as "Sales executive" is translated with ``LEGACY_ROLE_MAP`` (seeds and tests).

        Used by invitation acceptance (``commit=False``: the user, the audit entry and the session
        are one transaction) and by the seed command."""
        email = email.strip().lower()
        check_password_policy(password, email=email, name=name)
        await bind_tenant(self.session, organization_id)
        if role_name in LEGACY_ROLE_MAP:
            is_admin, legacy_roles = LEGACY_ROLE_MAP[role_name]
            role_name = ADMINISTRATOR if is_admin else MEMBER
            if module_roles is None:
                module_roles = dict(legacy_roles)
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
        else:  # someone removed or suspended earlier is invited back
            membership.status = "active"
            membership.role_id = role.id
            await self.repo.set_all_membership_status(account.id, organization_id, "active")
        for module_id, role_key in (module_roles or {}).items():
            await self.repo.set_module_role(account.id, organization_id, module_id, role_key)
        await self.repo.join_all_projects(account.id, organization_id, role.name)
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
