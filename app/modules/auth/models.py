"""Identity and access tables: organizations, roles, users and the audit log.

Design reference: schema/auth.sql. Alembic migrations are the source of truth. Every tenant table
carries ``organization_id`` and is protected by row level security as well as by the repository
filters (docs/AUTH_REQUIREMENTS.md section 7).
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import CITEXT, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

STATUSES = ("active", "suspended")
AUDIT_CATEGORIES = (
    "Roles",
    "Users",
    "Security",
    "Inventory",
    "Marketing",
    "Partners",
    "Owners",
    "Leads",
    "Sales",
    "Finance",
    "Organization",
)


class Organization(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A customer account. Created only by support; everything else belongs to one organization."""

    __tablename__ = "organizations"
    __table_args__ = (
        CheckConstraint("status in ('active', 'suspended')", name="status"),
        CheckConstraint(
            "logo_content_type in ('image/png', 'image/jpeg')", name="logo_content_type"
        ),
        CheckConstraint("logo_version >= 0", name="logo_version"),
        CheckConstraint("(logo_key IS NULL) = (logo_content_type IS NULL)", name="logo_pair"),
        CheckConstraint(
            "signature_content_type in ('image/png', 'image/jpeg')", name="signature_content_type"
        ),
        CheckConstraint(
            "(signature_key IS NULL) = (signature_content_type IS NULL) "
            "AND (signature_key IS NULL) = (signatory_name IS NULL)",
            name="signature_complete",
        ),
    )

    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    status: Mapped[str] = mapped_column(String(20), server_default="active")
    # The company logo (one per organization). The file lives in the file storage under
    # ``logo_key``; ``logo_version`` only ever goes up, so clients can cache by it.
    logo_key: Mapped[str | None] = mapped_column(String(80))
    logo_content_type: Mapped[str | None] = mapped_column(String(20))
    logo_version: Mapped[int] = mapped_column(server_default=text("0"))
    logo_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The authorised signatory's signature, printed on demand letters and invoices. The file lives
    # in the file storage under ``signature_key``.
    signature_key: Mapped[str | None] = mapped_column(String(80))
    signature_content_type: Mapped[str | None] = mapped_column(String(20))
    signatory_name: Mapped[str | None] = mapped_column(String(120))
    signatory_title: Mapped[str | None] = mapped_column(String(120))


class OrganizationModule(Base):
    __tablename__ = "organization_modules"
    __table_args__ = (CheckConstraint("status in ('active', 'suspended')", name="status"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    module_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), server_default=text("'active'"))
    enabled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    enabled_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Role(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Per-organization role. The Administrator role is ``is_system`` and has no permission rows."""

    __tablename__ = "roles"
    __table_args__ = (UniqueConstraint("organization_id", "name"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE")
    )
    name: Mapped[str] = mapped_column(String(80))
    description: Mapped[str] = mapped_column(String(300), server_default="")
    is_system: Mapped[bool] = mapped_column(server_default=text("false"))

    permissions: Mapped[list["RolePermission"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin"
    )


class RolePermission(Base):
    __tablename__ = "role_permissions"

    role_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True
    )
    permission: Mapped[str] = mapped_column(String(80), primary_key=True)


class Account(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Global identity shared across organizations.

    Existing users are migrated into one Account each. Credentials move here as the source of
    truth while ``User.password_hash`` remains as a compatibility mirror during rollout.
    """

    __tablename__ = "accounts"
    __table_args__ = (CheckConstraint("status in ('active', 'suspended')", name="status"),)

    email: Mapped[str] = mapped_column(CITEXT, unique=True)
    name: Mapped[str] = mapped_column(String(150))
    password_hash: Mapped[str] = mapped_column(String(255))
    password_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    status: Mapped[str] = mapped_column(String(20), server_default="active")
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OrganizationMembership(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "organization_memberships"
    __table_args__ = (
        UniqueConstraint("account_id", "organization_id", name="uq_org_membership_account_org"),
        CheckConstraint("status in ('active', 'suspended')", name="status"),
    )

    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    role_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("roles.id", ondelete="RESTRICT"), index=True
    )
    status: Mapped[str] = mapped_column(String(20), server_default="active")


class ModuleRole(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "module_roles"
    __table_args__ = (
        UniqueConstraint(
            "organization_id", "module_id", "name", name="uq_module_role_org_module_name"
        ),
        Index(
            "uq_module_roles_org_module_key",
            "organization_id",
            "module_id",
            "key",
            unique=True,
            postgresql_where=text("key IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    module_id: Mapped[str] = mapped_column(String(40), index=True)
    name: Mapped[str] = mapped_column(String(80))
    description: Mapped[str] = mapped_column(String(300), server_default="")
    key: Mapped[str | None] = mapped_column(String(60))
    is_default: Mapped[bool] = mapped_column(server_default=text("false"))


class ModuleRolePermission(Base):
    __tablename__ = "module_role_permissions"

    role_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("module_roles.id", ondelete="CASCADE"), primary_key=True
    )
    permission: Mapped[str] = mapped_column(String(80), primary_key=True)


class ModuleMembership(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "module_memberships"
    __table_args__ = (
        UniqueConstraint(
            "account_id",
            "organization_id",
            "module_id",
            name="uq_module_membership_account_org_module",
        ),
        CheckConstraint("status in ('active', 'suspended')", name="status"),
    )

    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    module_id: Mapped[str] = mapped_column(String(40), index=True)
    role_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("module_roles.id", ondelete="SET NULL"), index=True
    )
    status: Mapped[str] = mapped_column(String(20), server_default="active")


class User(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A user exists only after an invitation is accepted, so ``password_hash`` is always set."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("status in ('active', 'suspended')", name="status"),
        UniqueConstraint(
            "account_id", "organization_id", name="uq_users_account_id_organization_id"
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    role_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("roles.id", ondelete="RESTRICT"), index=True
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    email: Mapped[str] = mapped_column(CITEXT, index=True)
    name: Mapped[str] = mapped_column(String(150))
    password_hash: Mapped[str] = mapped_column(String(255))  # argon2id
    password_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    status: Mapped[str] = mapped_column(String(20), server_default="active")
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    role: Mapped[Role] = relationship(lazy="joined")


class AuditLog(UUIDPrimaryKeyMixin, Base):
    """Append-only (a trigger enforces it). Never holds tokens, passwords or request bodies."""

    __tablename__ = "audit_log"
    __table_args__ = (
        CheckConstraint(
            "category in ('Roles', 'Users', 'Security', 'Inventory', 'Marketing', 'Partners', "
            "'Owners', 'Leads', 'Sales', 'Finance', 'Organization', 'HRMS')",
            name="category",
        ),
        Index("ix_audit_log_org_created", "organization_id", text("created_at DESC")),
    )

    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE")
    )
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    actor_label: Mapped[str] = mapped_column(String(150))  # survives user deletion
    category: Mapped[str] = mapped_column(String(20))
    action: Mapped[str] = mapped_column(String(80))
    target_type: Mapped[str | None] = mapped_column(String(40))
    target_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    detail: Mapped[str] = mapped_column(String(500), server_default="")
    ip: Mapped[str | None] = mapped_column(String(45))
    request_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RefreshToken(UUIDPrimaryKeyMixin, Base):
    """One opaque, rotating refresh token. Only its SHA-256 is stored.

    ``family_id`` is one login session (and the ``sid`` claim of its access tokens). Presenting a
    token that was already rotated, outside a short grace window, revokes the whole family.
    """

    __tablename__ = "refresh_tokens"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    account_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    # Kept here so the anonymous refresh endpoint can bind the organization before reading the user.
    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE")
    )
    family_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    replaced_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("refresh_tokens.id", ondelete="SET NULL")
    )
    # "Keep me signed in": the cookie outlives the browser session. Carried through every rotation.
    persistent: Mapped[bool] = mapped_column(server_default=text("false"))
    user_agent: Mapped[str | None] = mapped_column(String(300))
    ip: Mapped[str | None] = mapped_column(String(45))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # absolute limit
    last_used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # idle limit
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Invitation(UUIDPrimaryKeyMixin, Base):
    """A pending invitation. The user row is created only when it is accepted.

    The emailed token is 32 random bytes; only its SHA-256 is stored. Single use, 7 days. At most
    one open invitation per email and organization (a partial unique index); inviting again revokes
    the previous one first, which is also how "resend" works.
    """

    __tablename__ = "invitations"
    __table_args__ = (
        Index(
            "uq_invitations_open_email",
            "organization_id",
            "email",
            unique=True,
            postgresql_where=text("accepted_at IS NULL AND revoked_at IS NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    role_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("roles.id", ondelete="RESTRICT"), index=True
    )
    target_type: Mapped[str] = mapped_column(String(20), server_default="organization")
    target_module_id: Mapped[str | None] = mapped_column(String(40), index=True)
    target_project_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    module_role_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("module_roles.id", ondelete="RESTRICT"), index=True
    )
    project_role_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("project_roles.id", ondelete="RESTRICT"), index=True
    )
    # Set for an HRMS "Contractor" invitation: the contractor this person will act for.
    contractor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # Set for a channel partner's portal invitation: the partner whose login this person becomes.
    partner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    email: Mapped[str] = mapped_column(CITEXT)
    name: Mapped[str | None] = mapped_column(String(150))  # prefilled for the first admin
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    invited_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )  # NULL when created by support
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    role: Mapped[Role] = relationship(lazy="joined")


class AccessRequest(UUIDPrimaryKeyMixin, Base):
    """A company asking for Construction OS through the public form.

    It belongs to no organization until the platform team approves it, so there is no tenant column
    and no row level security here. One pending request per email (a partial unique index).
    """

    __tablename__ = "access_requests"
    __table_args__ = (
        CheckConstraint("status in ('pending', 'approved', 'rejected')", name="status"),
        Index("ix_access_requests_status_created", "status", "created_at"),
        Index(
            "uq_access_requests_pending_email",
            "email",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )

    company_name: Mapped[str] = mapped_column(String(200))
    contact_name: Mapped[str] = mapped_column(String(150))
    email: Mapped[str] = mapped_column(CITEXT)
    phone: Mapped[str | None] = mapped_column(String(40))
    message: Mapped[str | None] = mapped_column(String(1000))
    status: Mapped[str] = mapped_column(String(20), server_default="pending")
    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="SET NULL")
    )
    reviewed_by: Mapped[str | None] = mapped_column(String(100))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reject_reason: Mapped[str | None] = mapped_column(String(500))
    ip: Mapped[str | None] = mapped_column(String(45))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PasswordResetToken(UUIDPrimaryKeyMixin, Base):
    """Same pattern as invitations: hashed token, single use, 30 minutes."""

    __tablename__ = "password_reset_tokens"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    account_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    # Lets the anonymous reset endpoint bind the organization before it touches the user (RLS).
    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE")
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class IdempotencyKey(Base):
    """Support registration must not create two organizations when a request is retried."""

    __tablename__ = "idempotency_keys"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    request_hash: Mapped[str] = mapped_column(
        String(64)
    )  # the same key with another body is refused
    response_code: Mapped[int]
    response_body: Mapped[dict[str, object]] = mapped_column(JSONB)  # never holds a token or link
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
