"""HRMS contract labour & site safety tables. Migrations are the source of truth."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, ExcludeConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

CONTRACTOR_STATUSES = ("active", "inactive", "blocked")
DEPLOYMENT_STATUSES = ("active", "completed")
CONTRACTOR_WORKER_STATUSES = (
    "pending_verification",
    "active",
    "inactive",
    "blocked",
    "demobilised",
)
WORKER_DOCUMENT_STATUSES = ("pending", "verified", "rejected")
PERMIT_TYPES = ("hot_work", "height", "excavation", "electrical", "confined_space", "general")
PERMIT_STATUSES = ("draft", "active", "closed", "revoked")
INCIDENT_TYPES = ("inspection", "incident", "near_miss")
INCIDENT_SEVERITIES = ("low", "medium", "high", "critical")
INCIDENT_STATUSES = ("open", "investigating", "resolved")


def _sql_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)


def _project_fk(table_name: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["project_id", "organization_id"],
        ["projects.id", "projects.organization_id"],
        ondelete="CASCADE",
        name=f"fk_{table_name}_project_id_projects",
    )


class LabourContractor(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Registered labour contractor firm supplying trade crews to organization sites."""

    __tablename__ = "labour_contractors"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(CONTRACTOR_STATUSES)})", name="status"),
        CheckConstraint(
            "num_nonnulls(pan_enc, pan_key_id, pan_hash, pan_last4) IN (0, 4)",
            name="pan_all_or_none",
        ),
        CheckConstraint(
            "num_nonnulls(bank_account_enc, bank_account_key_id, bank_account_last4) IN (0, 3)",
            name="bank_account_all_or_none",
        ),
        UniqueConstraint("id", "organization_id", name="uq_labour_contractors_id_organization_id"),
        UniqueConstraint(
            "organization_id", "name", name="uq_labour_contractors_organization_id_name"
        ),
        Index("ix_labour_contractors_organization_id", "organization_id"),
        Index(
            "uq_labour_contractors_org_code",
            "organization_id",
            "contractor_code",
            unique=True,
            postgresql_where=text("contractor_code IS NOT NULL"),
        ),
        Index(
            "uq_labour_contractors_pan_hash",
            "organization_id",
            "pan_hash",
            unique=True,
            postgresql_where=text("pan_hash IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    name: Mapped[str] = mapped_column(String(120))
    trade: Mapped[str] = mapped_column(String(60))
    contact_person: Mapped[str | None] = mapped_column(String(120))
    phone: Mapped[str | None] = mapped_column(String(30))
    registration_no: Mapped[str | None] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")
    contractor_code: Mapped[str | None] = mapped_column(String(30))
    company_name: Mapped[str | None] = mapped_column(String(200))
    contractor_type: Mapped[str | None] = mapped_column(String(30))
    email: Mapped[str | None] = mapped_column(String(254))
    address: Mapped[str | None] = mapped_column(Text)
    pan_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    pan_key_id: Mapped[int | None] = mapped_column(SmallInteger)
    pan_hash: Mapped[str | None] = mapped_column(String(64))
    pan_last4: Mapped[str | None] = mapped_column(String(4))
    gstin: Mapped[str | None] = mapped_column(String(15))
    registration_valid_to: Mapped[date | None] = mapped_column(Date)
    bank_beneficiary: Mapped[str | None] = mapped_column(String(150))
    bank_name: Mapped[str | None] = mapped_column(String(100))
    bank_ifsc: Mapped[str | None] = mapped_column(String(11))
    bank_account_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    bank_account_key_id: Mapped[int | None] = mapped_column(SmallInteger)
    bank_account_last4: Mapped[str | None] = mapped_column(String(4))
    authorised_representative: Mapped[str | None] = mapped_column(String(150))
    escalation_contact: Mapped[str | None] = mapped_column(String(150))


class Trade(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "trades"
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_trades_id_organization_id"),
        UniqueConstraint("organization_id", "code", name="uq_trades_organization_id_code"),
        CheckConstraint("status IN ('active', 'inactive')", name="status"),
        Index("ix_trades_organization_id", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    code: Mapped[str] = mapped_column(String(30))
    name: Mapped[str] = mapped_column(String(120))
    skill_category: Mapped[str] = mapped_column(String(60))
    standard_unit: Mapped[str] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(String(20), server_default="active")


class ContractorUser(Base):
    __tablename__ = "contractor_users"
    __table_args__ = (
        CheckConstraint("role IN ('representative', 'staff')", name="role"),
        CheckConstraint("status IN ('active', 'suspended')", name="status"),
        ForeignKeyConstraint(
            ["contractor_id", "organization_id"],
            ["labour_contractors.id", "labour_contractors.organization_id"],
            ondelete="CASCADE",
        ),
        Index("ix_contractor_users_organization_id", "organization_id"),
    )

    contractor_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    role: Mapped[str] = mapped_column(String(20), server_default="representative")
    status: Mapped[str] = mapped_column(String(20), server_default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ContractorWorkerCounter(Base):
    __tablename__ = "contractor_worker_counters"
    __table_args__ = (
        CheckConstraint("last_number >= 0", name="last_number"),
        Index("ix_contractor_worker_counters_organization_id", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True
    )
    last_number: Mapped[int] = mapped_column(BigInteger, server_default="0", default=0)


class ContractorWorker(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "contractor_workers"
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_contractor_workers_id_organization_id"),
        UniqueConstraint(
            "organization_id", "worker_code", name="uq_contractor_workers_org_worker_code"
        ),
        ForeignKeyConstraint(
            ["contractor_id", "organization_id"],
            ["labour_contractors.id", "labour_contractors.organization_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["trade_id", "organization_id"],
            ["trades.id", "trades.organization_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["employee_id", "organization_id"],
            ["employees.id", "employees.organization_id"],
        ),
        CheckConstraint(f"status IN ({_sql_in(CONTRACTOR_WORKER_STATUSES)})", name="status"),
        CheckConstraint(
            "experience_years IS NULL OR experience_years >= 0", name="experience_years"
        ),
        CheckConstraint(
            "num_nonnulls(id_number_enc, id_key_id, id_hash, id_last4) IN (0, 4)",
            name="id_number_all_or_none",
        ),
        Index("ix_contractor_workers_organization_id", "organization_id"),
        Index("ix_contractor_workers_contractor_status", "contractor_id", "status"),
        Index(
            "uq_contractor_workers_mobile",
            "organization_id",
            "mobile",
            unique=True,
            postgresql_where=text("mobile IS NOT NULL"),
        ),
        Index(
            "uq_contractor_workers_id_hash",
            "organization_id",
            "id_hash",
            unique=True,
            postgresql_where=text("id_hash IS NOT NULL"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    worker_code: Mapped[str] = mapped_column(String(30))
    contractor_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    full_name: Mapped[str] = mapped_column(String(150))
    photo_key: Mapped[str | None] = mapped_column(String(120))
    date_of_birth: Mapped[date | None] = mapped_column(Date)
    gender: Mapped[str | None] = mapped_column(String(30))
    mobile: Mapped[str | None] = mapped_column(String(20))
    language: Mapped[str | None] = mapped_column(String(40))
    id_type: Mapped[str | None] = mapped_column(String(30))
    id_number_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    id_key_id: Mapped[int | None] = mapped_column(SmallInteger)
    id_hash: Mapped[str | None] = mapped_column(String(64))
    id_last4: Mapped[str | None] = mapped_column(String(4))
    trade_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    skill_level: Mapped[str] = mapped_column(String(30))
    experience_years: Mapped[Decimal | None] = mapped_column(Numeric(4, 1))
    statutory_uan: Mapped[str | None] = mapped_column(String(30))
    pf_no: Mapped[str | None] = mapped_column(String(30))
    esic_no: Mapped[str | None] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(String(30), server_default="pending_verification")
    initiated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    submitted_by_account: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("accounts.id", ondelete="SET NULL")
    )
    verified_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    biometric_user_code: Mapped[str | None] = mapped_column(String(80))
    qr_ref: Mapped[str | None] = mapped_column(String(120))
    employee_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class ContractorWorkerDocument(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "contractor_worker_documents"
    __table_args__ = (
        ForeignKeyConstraint(
            ["worker_id", "organization_id"],
            ["contractor_workers.id", "contractor_workers.organization_id"],
            ondelete="CASCADE",
        ),
        CheckConstraint(
            f"verification_status IN ({_sql_in(WORKER_DOCUMENT_STATUSES)})",
            name="verification_status",
        ),
        Index("ix_contractor_worker_documents_organization_id", "organization_id"),
        Index("ix_contractor_worker_documents_worker", "worker_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    worker_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    document_type: Mapped[str] = mapped_column(String(40))
    document_number: Mapped[str | None] = mapped_column(String(80))
    issue_date: Mapped[date | None] = mapped_column(Date)
    expiry_date: Mapped[date | None] = mapped_column(Date)
    file_key: Mapped[str | None] = mapped_column(String(120))
    verification_status: Mapped[str] = mapped_column(String(20), server_default="pending")
    verified_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SiteLocation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "site_locations"
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_site_locations_id_organization_id"),
        ForeignKeyConstraint(
            ["work_site_id", "organization_id"],
            ["work_sites.id", "work_sites.organization_id"],
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "tower IS NOT NULL OR floor IS NOT NULL OR zone IS NOT NULL",
            name="location_component_required",
        ),
        CheckConstraint(
            "(tower IS NULL OR btrim(tower) <> '') "
            "AND (floor IS NULL OR btrim(floor) <> '') "
            "AND (zone IS NULL OR btrim(zone) <> '')",
            name="location_component_nonempty",
        ),
        Index(
            "uq_site_locations_hierarchy",
            "work_site_id",
            text("coalesce(tower, '')"),
            text("coalesce(floor, '')"),
            text("coalesce(zone, '')"),
            unique=True,
        ),
        Index("ix_site_locations_organization_id", "organization_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    work_site_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    tower: Mapped[str | None] = mapped_column(Text)
    floor: Mapped[str | None] = mapped_column(Text)
    zone: Mapped[str | None] = mapped_column(Text)


class ConstructionActivity(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "construction_activities"
    __table_args__ = (
        UniqueConstraint(
            "id",
            "project_id",
            "organization_id",
            name="uq_construction_activities_id_project_organization",
        ),
        UniqueConstraint("project_id", "code", name="uq_construction_activities_project_code"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["parent_id", "project_id", "organization_id"],
            [
                "construction_activities.id",
                "construction_activities.project_id",
                "construction_activities.organization_id",
            ],
        ),
        CheckConstraint("status IN ('active', 'inactive')", name="status"),
        CheckConstraint("btrim(code) <> ''", name="code_nonempty"),
        CheckConstraint("btrim(name) <> ''", name="name_nonempty"),
        CheckConstraint("btrim(uom) <> ''", name="uom_nonempty"),
        Index("ix_construction_activities_organization_id", "organization_id"),
        Index("ix_construction_activities_project_status", "project_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    code: Mapped[str] = mapped_column(String(40))
    name: Mapped[str] = mapped_column(String(160))
    wbs_ref: Mapped[str | None] = mapped_column(String(80))
    uom: Mapped[str] = mapped_column(String(30))
    parent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(20), server_default="active")


class SiteAssignment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "site_assignments"
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_site_assignments_id_organization_id"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["work_site_id", "project_id", "organization_id"],
            [
                "work_sites.id",
                "work_sites.project_id",
                "work_sites.organization_id",
            ],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["delegated_by_account"],
            ["accounts.id"],
            ondelete="SET NULL",
        ),
        CheckConstraint("role IN ('site_manager', 'site_supervisor')", name="role"),
        CheckConstraint("status IN ('active', 'revoked')", name="status"),
        CheckConstraint(
            "valid_to IS NULL OR valid_to >= valid_from",
            name="valid_window",
        ),
        Index(
            "uq_site_assignments_active_scope",
            "account_id",
            "project_id",
            text("coalesce(work_site_id, '00000000-0000-0000-0000-000000000000'::uuid)"),
            "role",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index("ix_site_assignments_organization_id", "organization_id"),
        Index("ix_site_assignments_project_status", "project_id", "status"),
        Index("ix_site_assignments_account_dates", "account_id", "valid_from", "valid_to"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    account_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    work_site_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    role: Mapped[str] = mapped_column(String(30))
    delegated_by_account: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    valid_from: Mapped[date] = mapped_column(Date)
    valid_to: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), server_default="active")


class ContractorWorkOrder(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "contractor_work_orders"
    __table_args__ = (
        UniqueConstraint(
            "id", "organization_id", name="uq_contractor_work_orders_id_organization_id"
        ),
        UniqueConstraint(
            "id",
            "project_id",
            "organization_id",
            name="uq_contractor_work_orders_id_project_organization",
        ),
        UniqueConstraint("organization_id", "work_order_no", name="uq_contractor_work_orders_no"),
        ForeignKeyConstraint(
            ["contractor_id", "organization_id"],
            ["labour_contractors.id", "labour_contractors.organization_id"],
            ondelete="RESTRICT",
        ),
        _project_fk("contractor_work_orders"),
        CheckConstraint("authorised_manpower >= 0", name="authorised_manpower"),
        CheckConstraint("end_date IS NULL OR end_date >= start_date", name="date_order"),
        CheckConstraint(
            "max_overtime_hours_per_day >= 0 AND max_overtime_hours_per_day <= 24",
            name="max_overtime_hours_per_day",
        ),
        CheckConstraint("status IN ('draft', 'active', 'closed')", name="status"),
        Index("ix_contractor_work_orders_organization_id", "organization_id"),
        Index(
            "ix_contractor_work_orders_project_status",
            "project_id",
            "status",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    contractor_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    work_order_no: Mapped[str] = mapped_column(String(60))
    package: Mapped[str | None] = mapped_column(String(120))
    scope: Mapped[str | None] = mapped_column(Text)
    authorised_manpower: Mapped[int] = mapped_column(Integer)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    max_overtime_hours_per_day: Mapped[Decimal] = mapped_column(
        Numeric(4, 1), default=Decimal("4.0"), server_default=text("4.0")
    )
    status: Mapped[str] = mapped_column(String(20), server_default="draft")


class WorkOrderRate(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "work_order_rates"
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_work_order_rates_id_organization_id"),
        ForeignKeyConstraint(
            ["work_order_id", "organization_id"],
            ["contractor_work_orders.id", "contractor_work_orders.organization_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["trade_id", "organization_id"],
            ["trades.id", "trades.organization_id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint("daily_rate >= 0", name="daily_rate"),
        CheckConstraint("overtime_rate >= 0", name="overtime_rate"),
        CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="effective_window",
        ),
        ExcludeConstraint(
            ("work_order_id", "="),
            ("trade_id", "="),
            ("skill_level", "="),
            (text("daterange(effective_from, effective_to, '[]')"), "&&"),
            using="gist",
            name="ex_work_order_rates_no_overlap",
        ),
        Index("ix_work_order_rates_organization_id", "organization_id"),
        Index("ix_work_order_rates_lookup", "work_order_id", "trade_id", "skill_level"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    work_order_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    trade_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    skill_level: Mapped[str] = mapped_column(String(30))
    daily_rate: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    overtime_rate: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)


class WorkerAllocation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "worker_allocations"
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_worker_allocations_id_organization_id"),
        ForeignKeyConstraint(
            ["worker_id", "organization_id"],
            ["contractor_workers.id", "contractor_workers.organization_id"],
            ondelete="CASCADE",
        ),
        _project_fk("worker_allocations"),
        ForeignKeyConstraint(
            ["work_order_id", "project_id", "organization_id"],
            [
                "contractor_work_orders.id",
                "contractor_work_orders.project_id",
                "contractor_work_orders.organization_id",
            ],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["work_site_id", "project_id", "organization_id"],
            [
                "work_sites.id",
                "work_sites.project_id",
                "work_sites.organization_id",
            ],
        ),
        ForeignKeyConstraint(
            ["shift_id", "organization_id"],
            ["hrms_shifts.id", "hrms_shifts.organization_id"],
        ),
        ForeignKeyConstraint(
            ["supervisor_user_id"],
            ["users.id"],
            ondelete="SET NULL",
        ),
        CheckConstraint("end_date IS NULL OR end_date >= start_date", name="date_order"),
        CheckConstraint("status IN ('active', 'ended')", name="status"),
        ExcludeConstraint(
            ("worker_id", "="),
            (text("daterange(start_date, end_date, '[]')"), "&&"),
            using="gist",
            where=text("status = 'active'"),
            name="ex_worker_allocations_active_no_overlap",
        ),
        Index("ix_worker_allocations_organization_id", "organization_id"),
        Index("ix_worker_allocations_worker_status", "worker_id", "status"),
        Index("ix_worker_allocations_project_dates", "project_id", "start_date", "end_date"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    worker_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    work_site_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    work_order_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    shift_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    supervisor_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), server_default="active")


class WorkerAttendance(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "worker_attendance"
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_worker_attendance_id_organization_id"),
        UniqueConstraint(
            "organization_id",
            "attendance_code",
            name="uq_worker_attendance_organization_code",
        ),
        UniqueConstraint(
            "organization_id",
            "worker_id",
            "work_date",
            "shift_id",
            name="uq_worker_attendance_worker_date_shift",
        ),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["work_site_id", "project_id", "organization_id"],
            [
                "work_sites.id",
                "work_sites.project_id",
                "work_sites.organization_id",
            ],
        ),
        ForeignKeyConstraint(
            ["location_id", "organization_id"],
            ["site_locations.id", "site_locations.organization_id"],
        ),
        ForeignKeyConstraint(
            ["contractor_id", "organization_id"],
            ["labour_contractors.id", "labour_contractors.organization_id"],
        ),
        ForeignKeyConstraint(
            ["work_order_id", "project_id", "organization_id"],
            [
                "contractor_work_orders.id",
                "contractor_work_orders.project_id",
                "contractor_work_orders.organization_id",
            ],
        ),
        ForeignKeyConstraint(
            ["worker_id", "organization_id"],
            ["contractor_workers.id", "contractor_workers.organization_id"],
        ),
        ForeignKeyConstraint(
            ["trade_id", "organization_id"],
            ["trades.id", "trades.organization_id"],
        ),
        ForeignKeyConstraint(
            ["activity_id", "project_id", "organization_id"],
            [
                "construction_activities.id",
                "construction_activities.project_id",
                "construction_activities.organization_id",
            ],
        ),
        ForeignKeyConstraint(
            ["shift_id", "organization_id"],
            ["hrms_shifts.id", "hrms_shifts.organization_id"],
        ),
        ForeignKeyConstraint(["recorded_by"], ["users.id"], ondelete="SET NULL"),
        ForeignKeyConstraint(["verified_by"], ["users.id"], ondelete="SET NULL"),
        ForeignKeyConstraint(["locked_by"], ["users.id"], ondelete="SET NULL"),
        CheckConstraint("status IN ('present', 'absent', 'half_day')", name="status"),
        CheckConstraint("source IN ('manual', 'biometric', 'qr')", name="source"),
        CheckConstraint(
            "state IN ('recorded', 'submitted', 'hr_verified', 'locked')",
            name="state",
        ),
        CheckConstraint(
            "overtime_status IN ('not_applicable', 'approved', 'pending_hr')",
            name="overtime_status",
        ),
        CheckConstraint(
            "regular_hours >= 0 AND overtime_hours >= 0",
            name="hours_nonnegative",
        ),
        CheckConstraint("payable_days IN (0, 0.5, 1)", name="payable_days"),
        CheckConstraint(
            "break_minutes IS NULL OR break_minutes >= 0",
            name="break_minutes",
        ),
        CheckConstraint("daily_rate IS NULL OR daily_rate >= 0", name="daily_rate"),
        CheckConstraint("overtime_rate IS NULL OR overtime_rate >= 0", name="overtime_rate"),
        CheckConstraint("total_wage IS NULL OR total_wage >= 0", name="total_wage"),
        CheckConstraint(
            "check_out_at IS NULL OR check_in_at IS NULL OR check_out_at > check_in_at",
            name="punch_order",
        ),
        CheckConstraint(
            "status NOT IN ('present', 'half_day') OR source = 'manual' "
            "OR (check_in_at IS NOT NULL AND check_out_at IS NOT NULL)",
            name="punches_required",
        ),
        Index(
            "uq_worker_attendance_client_ref",
            "organization_id",
            "client_ref",
            unique=True,
            postgresql_where=text("client_ref IS NOT NULL"),
        ),
        ExcludeConstraint(
            ("worker_id", "="),
            (text("tstzrange(check_in_at, check_out_at, '[)')"), "&&"),
            using="gist",
            where=text("check_in_at IS NOT NULL AND check_out_at IS NOT NULL"),
            name="ex_worker_attendance_no_overlap",
        ),
        Index("ix_worker_attendance_organization_id", "organization_id"),
        Index("ix_worker_attendance_project_date", "project_id", "work_date"),
        Index("ix_worker_attendance_contractor_date", "contractor_id", "work_date"),
        Index("ix_worker_attendance_worker_date", "worker_id", "work_date"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    attendance_code: Mapped[str] = mapped_column(String(30))
    work_date: Mapped[date] = mapped_column(Date)
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    work_site_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    location_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    contractor_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    work_order_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    worker_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    trade_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    activity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    shift_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    status: Mapped[str] = mapped_column(String(12))
    check_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    check_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    break_minutes: Mapped[int | None] = mapped_column(SmallInteger)
    regular_hours: Mapped[Decimal] = mapped_column(Numeric(5, 2), server_default="0")
    overtime_hours: Mapped[Decimal] = mapped_column(Numeric(5, 2), server_default="0")
    payable_days: Mapped[Decimal] = mapped_column(Numeric(3, 1))
    daily_rate: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    overtime_rate: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    total_wage: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    source: Mapped[str] = mapped_column(String(12))
    remarks: Mapped[str | None] = mapped_column(Text)
    evidence_key: Mapped[str | None] = mapped_column(String(120))
    recorded_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    client_ref: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    state: Mapped[str] = mapped_column(String(16), server_default="recorded")
    overtime_status: Mapped[str] = mapped_column(String(20), server_default="not_applicable")
    muster_roll_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    verified_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locked_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AttendanceCorrectionRequest(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "attendance_correction_requests"
    __table_args__ = (
        UniqueConstraint(
            "id",
            "organization_id",
            name="uq_attendance_correction_requests_id_organization_id",
        ),
        ForeignKeyConstraint(
            ["target_attendance_id", "organization_id"],
            ["worker_attendance.id", "worker_attendance.organization_id"],
        ),
        ForeignKeyConstraint(
            ["target_record_id", "organization_id"],
            ["attendance_records.id", "attendance_records.organization_id"],
        ),
        ForeignKeyConstraint(["raised_by"], ["users.id"]),
        ForeignKeyConstraint(["decided_by"], ["users.id"], ondelete="SET NULL"),
        CheckConstraint(
            "(target_attendance_id IS NOT NULL AND target_record_id IS NULL) OR "
            "(target_attendance_id IS NULL AND target_record_id IS NOT NULL)",
            name="exactly_one_target",
        ),
        CheckConstraint(
            "raised_as IN ('site_manager', 'contractor_dispute', 'employee')",
            name="raised_as",
        ),
        CheckConstraint("status IN ('pending', 'approved', 'rejected')", name="status"),
        CheckConstraint("btrim(reason) <> ''", name="reason_nonempty"),
        Index("ix_attendance_correction_requests_organization_id", "organization_id"),
        Index(
            "ix_attendance_correction_requests_status",
            "organization_id",
            "status",
            "created_at",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    target_attendance_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    target_record_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    raised_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    raised_as: Mapped[str] = mapped_column(String(30))
    proposed_changes: Mapped[dict[str, object]] = mapped_column(JSONB)
    reason: Mapped[str] = mapped_column(Text)
    evidence_key: Mapped[str | None] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(20), server_default="pending")
    decided_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_note: Mapped[str | None] = mapped_column(Text)


class WorkerAttendanceChange(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "worker_attendance_changes"
    __table_args__ = (
        ForeignKeyConstraint(
            ["attendance_id", "organization_id"],
            ["worker_attendance.id", "worker_attendance.organization_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["correction_request_id", "organization_id"],
            [
                "attendance_correction_requests.id",
                "attendance_correction_requests.organization_id",
            ],
        ),
        ForeignKeyConstraint(["changed_by"], ["users.id"]),
        CheckConstraint("btrim(field) <> ''", name="field_nonempty"),
        CheckConstraint("btrim(reason) <> ''", name="reason_nonempty"),
        Index("ix_worker_attendance_changes_organization_id", "organization_id"),
        Index("ix_worker_attendance_changes_attendance", "attendance_id", "changed_at"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    attendance_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    field: Mapped[str] = mapped_column(String(40))
    previous_value: Mapped[str | None] = mapped_column(Text)
    new_value: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    changed_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    correction_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class ContractorDeployment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Contractor crew rate card and active assignment on a project site."""

    __tablename__ = "contractor_deployments"
    __table_args__ = (
        CheckConstraint("daily_wage_rate >= 0", name="daily_wage_rate"),
        CheckConstraint("overtime_hourly_rate >= 0", name="overtime_hourly_rate"),
        CheckConstraint("end_date IS NULL OR end_date >= start_date", name="date_order"),
        CheckConstraint(f"status IN ({_sql_in(DEPLOYMENT_STATUSES)})", name="status"),
        UniqueConstraint(
            "id", "organization_id", name="uq_contractor_deployments_id_organization_id"
        ),
        _project_fk("contractor_deployments"),
        ForeignKeyConstraint(
            ["contractor_id", "organization_id"],
            ["labour_contractors.id", "labour_contractors.organization_id"],
            ondelete="CASCADE",
            name="fk_contractor_deployments_contractor_id_labour_contractors",
        ),
        ForeignKeyConstraint(
            ["work_order_id", "organization_id"],
            ["contractor_work_orders.id", "contractor_work_orders.organization_id"],
            name="fk_contractor_deployments_work_order_id_contractor_work_orders",
        ),
        Index("ix_contractor_deployments_organization_id", "organization_id"),
        Index("ix_contractor_deployments_project_status", "project_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    contractor_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    trade: Mapped[str] = mapped_column(String(60))
    daily_wage_rate: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    overtime_hourly_rate: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), default=Decimal("0.00"), server_default=text("0")
    )
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")
    work_order_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class MusterRoll(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Daily headcount, overtime, and server-computed wage for one deployment."""

    __tablename__ = "muster_rolls"
    __table_args__ = (
        CheckConstraint("headcount > 0 AND headcount <= 5000", name="headcount"),
        CheckConstraint("overtime_hours >= 0", name="overtime_hours"),
        CheckConstraint("total_wage >= 0", name="total_wage"),
        UniqueConstraint(
            "deployment_id", "work_date", name="uq_muster_rolls_deployment_id_work_date"
        ),
        _project_fk("muster_rolls"),
        ForeignKeyConstraint(
            ["deployment_id", "organization_id"],
            ["contractor_deployments.id", "contractor_deployments.organization_id"],
            ondelete="CASCADE",
            name="fk_muster_rolls_deployment_id_contractor_deployments",
        ),
        Index("ix_muster_rolls_organization_id", "organization_id"),
        Index("ix_muster_rolls_project_date", "project_id", "work_date"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    deployment_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    work_date: Mapped[date] = mapped_column(Date)
    headcount: Mapped[int] = mapped_column(SmallInteger)
    overtime_hours: Mapped[Decimal] = mapped_column(
        Numeric(7, 2), default=Decimal("0.00"), server_default=text("0")
    )
    total_wage: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    notes: Mapped[str | None] = mapped_column(String(300))
    recorded_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )


class SiteMusterRoll(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """System-calculated muster for a site, contractor, work order, shift, and date."""

    __tablename__ = "site_muster_rolls"
    __table_args__ = (
        UniqueConstraint("id", "organization_id", name="uq_site_muster_rolls_id_organization_id"),
        UniqueConstraint(
            "organization_id",
            "project_id",
            "work_site_id",
            "contractor_id",
            "work_order_id",
            "shift_id",
            "work_date",
            name="uq_site_muster_rolls_scope_date",
        ),
        _project_fk("site_muster_rolls"),
        ForeignKeyConstraint(
            ["work_site_id", "project_id", "organization_id"],
            ["work_sites.id", "work_sites.project_id", "work_sites.organization_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["contractor_id", "organization_id"],
            ["labour_contractors.id", "labour_contractors.organization_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["work_order_id", "project_id", "organization_id"],
            [
                "contractor_work_orders.id",
                "contractor_work_orders.project_id",
                "contractor_work_orders.organization_id",
            ],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["shift_id", "organization_id"],
            ["hrms_shifts.id", "hrms_shifts.organization_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        ForeignKeyConstraint(["submitted_by"], ["users.id"], ondelete="SET NULL"),
        ForeignKeyConstraint(["verified_by"], ["users.id"], ondelete="SET NULL"),
        ForeignKeyConstraint(["locked_by"], ["users.id"], ondelete="SET NULL"),
        ForeignKeyConstraint(["returned_by"], ["users.id"], ondelete="SET NULL"),
        CheckConstraint(
            "status IN ('draft', 'submitted', 'hr_verified', 'returned', 'locked')",
            name="status",
        ),
        CheckConstraint("attendance_count > 0", name="attendance_count_positive"),
        CheckConstraint("total_payable_days >= 0", name="payable_days_nonnegative"),
        CheckConstraint("total_regular_hours >= 0", name="regular_hours_nonnegative"),
        CheckConstraint("total_overtime_hours >= 0", name="overtime_hours_nonnegative"),
        CheckConstraint("total_wage >= 0", name="total_wage_nonnegative"),
        Index("ix_site_muster_rolls_organization_id", "organization_id"),
        Index("ix_site_muster_rolls_status_date", "organization_id", "status", "work_date"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    work_site_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    contractor_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    work_order_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    shift_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    work_date: Mapped[date] = mapped_column(Date, nullable=False)
    attendance_count: Mapped[int] = mapped_column(Integer, nullable=False)
    present_count: Mapped[int] = mapped_column(Integer, nullable=False)
    absent_count: Mapped[int] = mapped_column(Integer, nullable=False)
    half_day_count: Mapped[int] = mapped_column(Integer, nullable=False)
    total_payable_days: Mapped[Decimal] = mapped_column(Numeric(10, 1), nullable=False)
    total_regular_hours: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    total_overtime_hours: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    total_wage: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    status: Mapped[str] = mapped_column(String(20), server_default="draft", nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    submitted_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locked_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    returned_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    returned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    return_reason: Mapped[str | None] = mapped_column(Text)


class SiteMusterRollLine(UUIDPrimaryKeyMixin, Base):
    """Immutable attendance and rate snapshot attached to a generated muster."""

    __tablename__ = "site_muster_roll_lines"
    __table_args__ = (
        ForeignKeyConstraint(
            ["muster_roll_id", "organization_id"],
            ["site_muster_rolls.id", "site_muster_rolls.organization_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["attendance_id", "organization_id"],
            ["worker_attendance.id", "worker_attendance.organization_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["worker_id", "organization_id"],
            ["contractor_workers.id", "contractor_workers.organization_id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["trade_id", "organization_id"],
            ["trades.id", "trades.organization_id"],
            ondelete="RESTRICT",
        ),
        UniqueConstraint("organization_id", "attendance_id", name="uq_site_muster_line_attendance"),
        CheckConstraint("payable_days IN (0, 0.5, 1)", name="payable_days"),
        CheckConstraint("regular_hours >= 0 AND overtime_hours >= 0", name="hours_nonnegative"),
        CheckConstraint("total_wage >= 0", name="total_wage_nonnegative"),
        Index("ix_site_muster_roll_lines_roll", "muster_roll_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    muster_roll_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    attendance_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    attendance_code: Mapped[str] = mapped_column(String(30), nullable=False)
    worker_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    worker_code: Mapped[str] = mapped_column(String(30), nullable=False)
    worker_name: Mapped[str] = mapped_column(String(160), nullable=False)
    trade_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    trade_name: Mapped[str] = mapped_column(String(80), nullable=False)
    contractor_name: Mapped[str] = mapped_column(String(160), nullable=False)
    work_order_no: Mapped[str] = mapped_column(String(60), nullable=False)
    shift_name: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    check_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    check_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    break_minutes: Mapped[int | None] = mapped_column(SmallInteger)
    payable_days: Mapped[Decimal] = mapped_column(Numeric(3, 1), nullable=False)
    regular_hours: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    overtime_hours: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    overtime_status: Mapped[str] = mapped_column(String(20), nullable=False)
    daily_rate: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    overtime_rate: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    total_wage: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)


class SafetyPermit(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Permit-to-Work (PTW) governing hazardous site work on a project."""

    __tablename__ = "safety_permits"
    __table_args__ = (
        CheckConstraint(f"permit_type IN ({_sql_in(PERMIT_TYPES)})", name="permit_type"),
        CheckConstraint("valid_to >= valid_from", name="valid_window"),
        CheckConstraint(f"status IN ({_sql_in(PERMIT_STATUSES)})", name="status"),
        _project_fk("safety_permits"),
        Index("ix_safety_permits_organization_id", "organization_id"),
        Index("ix_safety_permits_project_status", "project_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    title: Mapped[str] = mapped_column(String(160))
    permit_type: Mapped[str] = mapped_column(String(30))
    location: Mapped[str] = mapped_column(String(120))
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    valid_to: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), default="draft", server_default="draft")
    issuer_name: Mapped[str | None] = mapped_column(String(120))
    remarks: Mapped[str | None] = mapped_column(String(500))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )


class ToolboxTalk(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """On-site safety briefing log with attendee count."""

    __tablename__ = "toolbox_talks"
    __table_args__ = (
        CheckConstraint("attendee_count >= 1 AND attendee_count <= 5000", name="attendee_count"),
        _project_fk("toolbox_talks"),
        Index("ix_toolbox_talks_organization_id", "organization_id"),
        Index("ix_toolbox_talks_project_date", "project_id", "talk_date"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    talk_date: Mapped[date] = mapped_column(Date)
    topic: Mapped[str] = mapped_column(String(160))
    conductor_name: Mapped[str] = mapped_column(String(120))
    attendee_count: Mapped[int] = mapped_column(SmallInteger)
    summary: Mapped[str | None] = mapped_column(String(500))


class SafetyIncident(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Site safety inspection findings, near misses, and incidents."""

    __tablename__ = "safety_incidents"
    __table_args__ = (
        CheckConstraint(f"record_type IN ({_sql_in(INCIDENT_TYPES)})", name="record_type"),
        CheckConstraint(f"severity IN ({_sql_in(INCIDENT_SEVERITIES)})", name="severity"),
        CheckConstraint(f"status IN ({_sql_in(INCIDENT_STATUSES)})", name="status"),
        _project_fk("safety_incidents"),
        Index("ix_safety_incidents_organization_id", "organization_id"),
        Index("ix_safety_incidents_project_status", "project_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    record_type: Mapped[str] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(String(160))
    severity: Mapped[str] = mapped_column(String(20))
    location: Mapped[str] = mapped_column(String(120))
    reported_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="open", server_default="open")
    corrective_action: Mapped[str | None] = mapped_column(String(500))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
