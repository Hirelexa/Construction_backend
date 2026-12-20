"""Project foundation registers: land, legal and approvals.

Every table carries ``organization_id`` and ``project_id`` and links to its project by a composite
foreign key ``(project_id, organization_id)``; a link to a parcel or an approval is composite too,
so a row can never point at another organization's record. Row level security backs the service's
filters. A record's number (``LP-001``, ``APP-004``) counts up within its project.
"""

import uuid
from datetime import date
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.modules.foundation import choices as c


def _in(column: str, choice: type[StrEnum]) -> str:
    return f"{column} IN ({c.values(choice)})"


def _project_fk(table: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["project_id", "organization_id"],
        ["projects.id", "projects.organization_id"],
        name=f"fk_{table}_project_id_projects",
        ondelete="CASCADE",
    )


class FoundationRow(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __abstract__ = True

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)


class NumberedRow(FoundationRow):
    """A record with a number that counts up within the project."""

    __abstract__ = True

    number: Mapped[int] = mapped_column(Integer)


class LandParcel(NumberedRow):
    __tablename__ = "land_parcels"
    __table_args__ = (
        _project_fk("land_parcels"),
        UniqueConstraint("project_id", "number", name="uq_land_parcels_project_id_number"),
        UniqueConstraint("id", "organization_id", name="uq_land_parcels_id_organization_id"),
        CheckConstraint("area_sqm > 0", name="area"),
        CheckConstraint(
            "net_developable_sqm IS NULL OR (net_developable_sqm >= 0 "
            "AND net_developable_sqm <= area_sqm)",
            name="net_area",
        ),
        CheckConstraint("acquisition_cost IS NULL OR acquisition_cost >= 0", name="cost"),
        CheckConstraint(_in("acquisition_type", c.AcquisitionType), name="acquisition_type"),
        CheckConstraint(_in("title_status", c.ReviewStatus), name="title_status"),
        CheckConstraint(_in("encumbrance_status", c.EncumbranceStatus), name="encumbrance"),
        CheckConstraint(_in("conversion_status", c.ConversionStatus), name="conversion"),
    )

    survey_number: Mapped[str] = mapped_column(String(60))
    village: Mapped[str | None] = mapped_column(String(120))
    area_sqm: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    net_developable_sqm: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    acquisition_type: Mapped[str] = mapped_column(String(20))
    acquisition_date: Mapped[date | None] = mapped_column(Date)
    acquisition_cost: Mapped[Decimal | None] = mapped_column(Numeric(16, 2))
    registration_number: Mapped[str | None] = mapped_column(String(60))
    title_status: Mapped[str] = mapped_column(String(20))
    encumbrance_status: Mapped[str] = mapped_column(String(20))
    conversion_status: Mapped[str] = mapped_column(String(20))
    boundary_north: Mapped[str | None] = mapped_column(String(200))
    boundary_south: Mapped[str | None] = mapped_column(String(200))
    boundary_east: Mapped[str | None] = mapped_column(String(200))
    boundary_west: Mapped[str | None] = mapped_column(String(200))


class LandOwner(NumberedRow):
    __tablename__ = "land_owners"
    __table_args__ = (
        _project_fk("land_owners"),
        ForeignKeyConstraint(
            ["parcel_id", "organization_id"],
            ["land_parcels.id", "land_parcels.organization_id"],
            name="fk_land_owners_parcel_id_land_parcels",
        ),
        UniqueConstraint("project_id", "number", name="uq_land_owners_project_id_number"),
        CheckConstraint("share_percent > 0 AND share_percent <= 100", name="share"),
        CheckConstraint(_in("ownership_type", c.OwnershipType), name="ownership_type"),
        CheckConstraint(_in("settlement_status", c.SettlementStatus), name="settlement"),
        CheckConstraint(
            "consideration_type IS NULL OR " + _in("consideration_type", c.ConsiderationType),
            name="consideration",
        ),
    )

    parcel_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(120))
    ownership_type: Mapped[str] = mapped_column(String(20))
    share_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    settlement_status: Mapped[str] = mapped_column(String(20))
    contact: Mapped[str | None] = mapped_column(String(120))
    ownership_document: Mapped[str | None] = mapped_column(String(200))
    development_agreement: Mapped[str | None] = mapped_column(String(120))
    consideration_type: Mapped[str | None] = mapped_column(String(20))
    allocation_note: Mapped[str | None] = mapped_column(String(60))


class LandDocument(FoundationRow):
    __tablename__ = "land_documents"
    __table_args__ = (
        _project_fk("land_documents"),
        ForeignKeyConstraint(
            ["parcel_id", "organization_id"],
            ["land_parcels.id", "land_parcels.organization_id"],
            name="fk_land_documents_parcel_id_land_parcels",
        ),
        CheckConstraint(_in("category", c.LandDocumentCategory), name="category"),
        CheckConstraint(_in("status", c.ReviewStatus), name="status"),
        CheckConstraint(
            "effective_date IS NULL OR expiry_date IS NULL OR expiry_date >= effective_date",
            name="dates",
        ),
    )

    parcel_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    category: Mapped[str] = mapped_column(String(30))
    title: Mapped[str] = mapped_column(String(160))
    version: Mapped[str] = mapped_column(String(20))
    effective_date: Mapped[date | None] = mapped_column(Date)
    expiry_date: Mapped[date | None] = mapped_column(Date)
    file_reference: Mapped[str | None] = mapped_column(String(200))
    responsible_person: Mapped[str | None] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(20))


class LandAllocation(FoundationRow):
    """What share of the project's flats goes to the landowners (one row per project)."""

    __tablename__ = "land_allocations"
    __table_args__ = (
        _project_fk("land_allocations"),
        UniqueConstraint("project_id", name="uq_land_allocations_project_id"),
        CheckConstraint("landowner_share_percent BETWEEN 0 AND 100", name="share"),
    )

    landowner_share_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2))


class LegalRecord(NumberedRow):
    __tablename__ = "legal_records"
    __table_args__ = (
        _project_fk("legal_records"),
        UniqueConstraint("project_id", "number", name="uq_legal_records_project_id_number"),
        CheckConstraint(_in("status", c.ReviewStatus), name="status"),
        CheckConstraint(_in("confidentiality", c.Confidentiality), name="confidentiality"),
        CheckConstraint(
            "effective_date IS NULL OR expiry_date IS NULL OR expiry_date >= effective_date",
            name="dates",
        ),
    )

    title: Mapped[str] = mapped_column(String(160))
    category: Mapped[str] = mapped_column(String(80))
    version: Mapped[str] = mapped_column(String(20))
    owner: Mapped[str | None] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(20))
    effective_date: Mapped[date | None] = mapped_column(Date)
    expiry_date: Mapped[date | None] = mapped_column(Date)
    confidentiality: Mapped[str] = mapped_column(String(20))
    file_reference: Mapped[str | None] = mapped_column(String(200))
    observations: Mapped[str | None] = mapped_column(Text)
    approval_history: Mapped[str | None] = mapped_column(String(500))


class LegalRisk(NumberedRow):
    """A litigation or encumbrance on the project's land."""

    __tablename__ = "legal_risks"
    __table_args__ = (
        _project_fk("legal_risks"),
        ForeignKeyConstraint(
            ["parcel_id", "organization_id"],
            ["land_parcels.id", "land_parcels.organization_id"],
            name="fk_legal_risks_parcel_id_land_parcels",
        ),
        UniqueConstraint("project_id", "number", name="uq_legal_risks_project_id_number"),
        CheckConstraint(_in("risk_type", c.RiskType), name="risk_type"),
        CheckConstraint(_in("risk_level", c.Level), name="risk_level"),
        CheckConstraint(_in("status", c.RiskStatus), name="status"),
    )

    reference: Mapped[str | None] = mapped_column(String(60))
    title: Mapped[str] = mapped_column(String(160))
    risk_type: Mapped[str] = mapped_column(String(20))
    parcel_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    risk_level: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(20))
    case_authority: Mapped[str | None] = mapped_column(String(120))
    next_review_date: Mapped[date | None] = mapped_column(Date)
    responsible_person: Mapped[str | None] = mapped_column(String(120))
    notes: Mapped[str | None] = mapped_column(Text)


class LegalObligation(NumberedRow):
    __tablename__ = "legal_obligations"
    __table_args__ = (
        _project_fk("legal_obligations"),
        UniqueConstraint("project_id", "number", name="uq_legal_obligations_project_id_number"),
        CheckConstraint(_in("priority", c.Level), name="priority"),
        CheckConstraint(_in("status", c.ObligationStatus), name="status"),
    )

    title: Mapped[str] = mapped_column(String(160))
    related_agreement: Mapped[str | None] = mapped_column(String(120))
    responsible_person: Mapped[str | None] = mapped_column(String(120))
    due_date: Mapped[date | None] = mapped_column(Date)
    priority: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(20))
    effective_date: Mapped[date | None] = mapped_column(Date)
    deliverable_details: Mapped[str | None] = mapped_column(Text)


class Approval(NumberedRow):
    __tablename__ = "approvals"
    __table_args__ = (
        _project_fk("approvals"),
        UniqueConstraint("project_id", "number", name="uq_approvals_project_id_number"),
        UniqueConstraint("id", "organization_id", name="uq_approvals_id_organization_id"),
        CheckConstraint(_in("category", c.ApprovalCategory), name="category"),
        CheckConstraint(_in("applicability", c.Applicability), name="applicability"),
        CheckConstraint(_in("status", c.ApprovalStatus), name="status"),
        CheckConstraint("government_fee IS NULL OR government_fee >= 0", name="fee"),
        CheckConstraint(
            "approval_date IS NULL OR expiry_date IS NULL OR expiry_date >= approval_date",
            name="dates",
        ),
    )

    name: Mapped[str] = mapped_column(String(160))
    authority: Mapped[str] = mapped_column(String(120))
    category: Mapped[str] = mapped_column(String(20))
    applicability: Mapped[str] = mapped_column(String(20))
    target_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20))
    application_number: Mapped[str | None] = mapped_column(String(60))
    application_date: Mapped[date | None] = mapped_column(Date)
    government_fee: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    approval_date: Mapped[date | None] = mapped_column(Date)
    expiry_date: Mapped[date | None] = mapped_column(Date)
    liaison_officer: Mapped[str | None] = mapped_column(String(120))
    supporting_documents: Mapped[str | None] = mapped_column(String(300))
    remarks: Mapped[str | None] = mapped_column(Text)


class ApprovalFollowUp(NumberedRow):
    __tablename__ = "approval_follow_ups"
    __table_args__ = (
        _project_fk("approval_follow_ups"),
        ForeignKeyConstraint(
            ["approval_id", "organization_id"],
            ["approvals.id", "approvals.organization_id"],
            name="fk_approval_follow_ups_approval_id_approvals",
        ),
        UniqueConstraint("project_id", "number", name="uq_approval_follow_ups_project_id_number"),
        CheckConstraint(_in("status", c.FollowUpStatus), name="status"),
    )

    title: Mapped[str] = mapped_column(String(160))
    approval_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    owner: Mapped[str | None] = mapped_column(String(120))
    due_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20))
    communication_date: Mapped[date | None] = mapped_column(Date)
    remarks: Mapped[str | None] = mapped_column(Text)


class AreaStatement(NumberedRow):
    """One line of a project's area statement: an area classification, approved and as proposed."""

    __tablename__ = "area_statement_rows"
    __table_args__ = (
        _project_fk("area_statement_rows"),
        UniqueConstraint("project_id", "number", name="uq_area_statement_rows_project_id_number"),
        CheckConstraint("approved_sqm IS NULL OR approved_sqm >= 0", name="approved"),
        CheckConstraint("proposed_sqm >= 0", name="proposed"),
        CheckConstraint(_in("status", c.AreaStatus), name="status"),
    )

    name: Mapped[str] = mapped_column(String(120))
    basis: Mapped[str | None] = mapped_column(String(160))
    approved_sqm: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    proposed_sqm: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    status: Mapped[str] = mapped_column(String(20))
    remarks: Mapped[str | None] = mapped_column(Text)


class FloorConfiguration(NumberedRow):
    """One floor of a building: what it is used for, its area and height, and how many flats it
    holds. A floor is named once within its building."""

    __tablename__ = "floor_configuration_rows"
    __table_args__ = (
        _project_fk("floor_configuration_rows"),
        ForeignKeyConstraint(
            ["tower_id", "organization_id"],
            ["towers.id", "towers.organization_id"],
            name="fk_floor_configuration_rows_tower_id_towers",
        ),
        UniqueConstraint(
            "project_id", "number", name="uq_floor_configuration_rows_project_id_number"
        ),
        UniqueConstraint("tower_id", "name", name="uq_floor_configuration_rows_tower_id_name"),
        CheckConstraint("area_sqm IS NULL OR area_sqm > 0", name="area"),
        CheckConstraint("height_m IS NULL OR (height_m > 0 AND height_m <= 30)", name="height"),
        CheckConstraint("unit_count IS NULL OR unit_count BETWEEN 0 AND 500", name="unit_count"),
        CheckConstraint(_in("floor_type", c.FloorType), name="floor_type"),
        CheckConstraint(_in("status", c.AreaStatus), name="status"),
    )

    tower_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(80))
    floor_type: Mapped[str] = mapped_column(String(20))
    area_sqm: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    height_m: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    unit_count: Mapped[int | None] = mapped_column(SmallInteger)
    drawing_reference: Mapped[str | None] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(20))
    remarks: Mapped[str | None] = mapped_column(Text)


class TeamRole(FoundationRow):
    """A role the project needs filled (Project director, Finance manager, ...). It is vacant while
    nobody active holds it. Responsibilities and, later, approvals point at a role, not a person,
    so they keep working when the person changes."""

    __tablename__ = "team_roles"
    __table_args__ = (
        _project_fk("team_roles"),
        UniqueConstraint("project_id", "name", name="uq_team_roles_project_id_name"),
        UniqueConstraint("id", "organization_id", name="uq_team_roles_id_organization_id"),
    )

    name: Mapped[str] = mapped_column(String(60))
    department: Mapped[str | None] = mapped_column(String(60))
    required: Mapped[bool] = mapped_column(Boolean, server_default="true")
    description: Mapped[str | None] = mapped_column(String(300))


class TeamMember(NumberedRow):
    """An employee (the HRMS keeps the record) holding a role on this project."""

    __tablename__ = "team_members"
    __table_args__ = (
        _project_fk("team_members"),
        ForeignKeyConstraint(
            ["role_id", "organization_id"],
            ["team_roles.id", "team_roles.organization_id"],
            name="fk_team_members_role_id_team_roles",
        ),
        ForeignKeyConstraint(
            ["employee_id", "organization_id"],
            ["employees.id", "employees.organization_id"],
            name="fk_team_members_employee_id_employees",
        ),
        ForeignKeyConstraint(
            ["reports_to_id", "organization_id"],
            ["team_members.id", "team_members.organization_id"],
            name="fk_team_members_reports_to_id_team_members",
        ),
        UniqueConstraint("project_id", "number", name="uq_team_members_project_id_number"),
        UniqueConstraint(
            "project_id", "employee_id", "role_id", name="uq_team_members_project_employee_role"
        ),
        UniqueConstraint("id", "organization_id", name="uq_team_members_id_organization_id"),
        CheckConstraint("allocation_percent > 0 AND allocation_percent <= 100", name="allocation"),
        CheckConstraint(
            "end_date IS NULL OR start_date IS NULL OR end_date >= start_date", name="dates"
        ),
        CheckConstraint("reports_to_id IS NULL OR reports_to_id <> id", name="reports_to"),
        CheckConstraint(_in("status", c.TeamMemberStatus), name="status"),
    )

    role_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    employee_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    allocation_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    reports_to_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    access_scope: Mapped[str | None] = mapped_column(String(120))
    responsibilities: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20))


class TeamResponsibility(NumberedRow):
    """One line of the responsibility matrix: who is Responsible, Accountable, Consulted and
    Informed for a process, each given as a role of the project."""

    __tablename__ = "team_responsibilities"
    __table_args__ = (
        _project_fk("team_responsibilities"),
        *(
            ForeignKeyConstraint(
                [column, "organization_id"],
                ["team_roles.id", "team_roles.organization_id"],
                name=f"fk_team_responsibilities_{column}_team_roles",
            )
            for column in ("responsible_id", "accountable_id", "consulted_id", "informed_id")
        ),
        UniqueConstraint("project_id", "number", name="uq_team_responsibilities_project_id_number"),
        UniqueConstraint("project_id", "process", name="uq_team_responsibilities_project_process"),
    )

    process: Mapped[str] = mapped_column(String(160))
    area: Mapped[str | None] = mapped_column(String(120))
    responsible_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    accountable_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    consulted_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    informed_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    delegation_rules: Mapped[str | None] = mapped_column(Text)
