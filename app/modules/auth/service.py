"""Identity use cases. This is the only place in the module that commits."""

import re
import uuid
from dataclasses import dataclass

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError
from app.core.security.passwords import PasswordService, check_password_policy
from app.db.tenancy import bind_tenant
from app.modules.auth.models import Organization, Role, RolePermission, User
from app.modules.auth.permissions import DEFAULT_ROLES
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
        user = User(
            organization_id=organization_id,
            role=role,
            email=email,
            name=name.strip(),
            password_hash=await self.passwords.hash_async(password),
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
