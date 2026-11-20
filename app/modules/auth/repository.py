"""Data access only: no business rules, no commits.

Tenant data is always reached through an organization: there is no unscoped ``get(id)`` for roles or
users (docs/AUTH_REQUIREMENTS.md section 7). Row level security backs this up in the database.
"""

import uuid
from collections.abc import Sequence

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload

from app.modules.auth.models import AuditLog, Organization, Role, User


class AuthRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- organizations -------------------------------------------------------------------------

    async def add_organization(self, organization: Organization) -> Organization:
        self.session.add(organization)
        await self.session.flush()
        return organization

    async def get_organization(self, organization_id: uuid.UUID) -> Organization | None:
        result = await self.session.execute(
            select(Organization).where(Organization.id == organization_id)
        )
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
        result = await self.session.execute(
            select(User).where(User.email == email).options(lazyload(User.role))
        )
        return result.scalar_one_or_none()

    async def load_role(self, user: User) -> None:
        """(Re)load ``user.role``. Call after the organization is bound."""
        await self.session.refresh(user, attribute_names=["role"])

    # --- audit ---------------------------------------------------------------------------------

    async def add_audit(self, **values: object) -> None:
        """Append one entry. Plain INSERT without RETURNING on purpose: Postgres also applies the
        SELECT policy to returned rows, and an organization-less security event (a failed login for
        an unknown email) must be writable but never readable by a tenant."""
        await self.session.execute(insert(AuditLog).values(id=uuid.uuid4(), **values))
