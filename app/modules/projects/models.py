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
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

# What kind of development it is and how it is carried out. The catalogue is code; a CHECK in the
# database keeps a stray value out (migration 0102).
PROJECT_TYPES = (
    "residential_apartments",
    "residential_villas",
    "plotted_development",
    "office_buildings",
    "retail",
    "industrial",
    "infrastructure",
    "institutional",
    "mixed_use",
)
DEVELOPMENT_MODELS = (
    "joint_development",
    "owned_development",
    "lease",
    "contract_development",
)
MEASUREMENT_SYSTEMS = ("metric", "imperial")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IS NULL OR {column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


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
        UniqueConstraint(
            "organization_id", "project_number", name="uq_projects_organization_id_project_number"
        ),
        CheckConstraint(_in("project_type", PROJECT_TYPES), name="project_type"),
        CheckConstraint(_in("development_model", DEVELOPMENT_MODELS), name="development_model"),
        CheckConstraint(_in("measurement_system", MEASUREMENT_SYSTEMS), name="measurement_system"),
        CheckConstraint("latitude IS NULL OR latitude BETWEEN -90 AND 90", name="latitude"),
        CheckConstraint("longitude IS NULL OR longitude BETWEEN -180 AND 180", name="longitude"),
        CheckConstraint(
            "planned_start_date IS NULL OR planned_completion_date IS NULL "
            "OR planned_completion_date >= planned_start_date",
            name="planned_dates",
        ),
        CheckConstraint("(logo_key IS NULL) = (logo_content_type IS NULL)", name="logo"),
        CheckConstraint("(cover_key IS NULL) = (cover_content_type IS NULL)", name="cover"),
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
    # --- Project foundation: general information (the name, city, address and status above are
    # part of it too, so nothing is kept twice). Everything here is optional at the database; the
    # page shows what is still missing.
    # The number in the project's "PRJ-0001" id: one more than the organization's last.
    project_number: Mapped[int] = mapped_column(Integer)
    legal_name: Mapped[str | None] = mapped_column(String(200))
    company: Mapped[str | None] = mapped_column(String(120))
    business_unit: Mapped[str | None] = mapped_column(String(120))
    project_type: Mapped[str | None] = mapped_column(String(30))
    development_model: Mapped[str | None] = mapped_column(String(30))
    description: Mapped[str | None] = mapped_column(String(2000))
    country: Mapped[str | None] = mapped_column(String(80))
    state: Mapped[str | None] = mapped_column(String(80))
    district: Mapped[str | None] = mapped_column(String(80))
    locality: Mapped[str | None] = mapped_column(String(120))
    pin_code: Mapped[str | None] = mapped_column(String(10))
    latitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    longitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    planned_start_date: Mapped[date | None] = mapped_column(Date)
    planned_completion_date: Mapped[date | None] = mapped_column(Date)
    actual_start_date: Mapped[date | None] = mapped_column(Date)
    measurement_system: Mapped[str | None] = mapped_column(String(10))
    financial_year: Mapped[str | None] = mapped_column(String(7))
    # The logo and the cover image: one stored file each, named by a key the server makes. The
    # version only goes up (a removal counts too) so a browser can cache by it.
    logo_key: Mapped[str | None] = mapped_column(String(200))
    logo_content_type: Mapped[str | None] = mapped_column(String(20))
    logo_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    cover_key: Mapped[str | None] = mapped_column(String(200))
    cover_content_type: Mapped[str | None] = mapped_column(String(20))
    cover_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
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
