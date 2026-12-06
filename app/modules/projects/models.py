import uuid
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Date,
    Enum,
    ForeignKey,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class ProjectStatus(StrEnum):
    PLANNING = "planning"
    ACTIVE = "active"
    COMPLETED = "completed"
    ARCHIVED = "archived"


class Project(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "projects"
    __table_args__ = (
        UniqueConstraint("organization_id", "code", name="uq_projects_organization_id_code"),
        # Lets other tables hold a composite foreign key (project_id, organization_id).
        UniqueConstraint("id", "organization_id", name="uq_projects_id_organization_id"),
        CheckConstraint(
            "booking_terms IS NULL OR (jsonb_typeof(booking_terms) = 'array' "
            "AND octet_length(booking_terms::text) <= 20000)",
            name="booking_terms",
        ),
        CheckConstraint("aos_cancellation_charge >= 0", name="aos_cancellation_charge"),
        CheckConstraint("collection_account_no ~ '^[0-9]{6,30}$'", name="collection_account_no"),
        CheckConstraint("collection_ifsc ~ '^[A-Z]{4}0[A-Z0-9]{6}$'", name="collection_ifsc"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    code: Mapped[str] = mapped_column(String(40))
    name: Mapped[str] = mapped_column(String(120))
    city: Mapped[str | None] = mapped_column(String(80))
    address: Mapped[str | None] = mapped_column(String(300))
    rera_number: Mapped[str | None] = mapped_column(String(60))
    launch_date: Mapped[date | None] = mapped_column(Date)
    possession_date: Mapped[date | None] = mapped_column(Date)
    # The booking form's terms and conditions, one string per numbered term. None uses the default
    # terms. The charge is levied when a booking is cancelled for missing the Agreement of Sale.
    booking_terms: Mapped[list[Any] | None] = mapped_column(JSONB(none_as_null=True))
    aos_cancellation_charge: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    # The account buyers pay into, printed in full on every demand letter of the project.
    collection_account_name: Mapped[str | None] = mapped_column(String(120))
    collection_account_no: Mapped[str | None] = mapped_column(String(30))
    collection_ifsc: Mapped[str | None] = mapped_column(String(11))
    collection_bank: Mapped[str | None] = mapped_column(String(100))
    collection_branch: Mapped[str | None] = mapped_column(String(100))
    # Reporting (marketing) uses the project's calendar days, so every day boundary agrees.
    timezone: Mapped[str] = mapped_column(
        String(50), server_default="Asia/Kolkata", default="Asia/Kolkata"
    )
    status: Mapped[ProjectStatus] = mapped_column(
        Enum(
            ProjectStatus,
            name="project_status",
            native_enum=False,
            length=20,
            create_constraint=True,
            values_callable=lambda enum: [member.value for member in enum],
        ),
        default=ProjectStatus.PLANNING,
        server_default=ProjectStatus.PLANNING.value,
    )


class ProjectRole(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "project_roles"
    __table_args__ = (
        UniqueConstraint(
            "organization_id", "project_id", "name", name="uq_project_role_project_name"
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(80))
    description: Mapped[str] = mapped_column(String(300), server_default="")


class ProjectRolePermission(Base):
    __tablename__ = "project_role_permissions"

    role_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("project_roles.id", ondelete="CASCADE"), primary_key=True
    )
    permission: Mapped[str] = mapped_column(String(80), primary_key=True)


class ProjectMembership(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "project_memberships"
    __table_args__ = (
        UniqueConstraint(
            "account_id",
            "organization_id",
            "project_id",
            name="uq_project_membership_account_org_project",
        ),
        UniqueConstraint("id", "organization_id", name="uq_project_memberships_id_org"),
        CheckConstraint("status in ('active', 'suspended')", name="status"),
    )

    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    role_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("project_roles.id", ondelete="RESTRICT"), index=True
    )
    status: Mapped[str] = mapped_column(String(20), server_default="active")
