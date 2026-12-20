"""Planning & Commercial records shared by the planning services."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.modules.planning import choices as c


def _project_fk(table: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["project_id", "organization_id"],
        ["projects.id", "projects.organization_id"],
        name=f"fk_{table}_project_id_projects",
        ondelete="CASCADE",
    )


def _values(column: str, values: type[StrEnum]) -> str:
    return f"{column} IN ({', '.join(repr(value.value) for value in values)})"


class PlanningRow(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __abstract__ = True

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)


class NumberedPlanningRow(PlanningRow):
    __abstract__ = True

    number: Mapped[int] = mapped_column(Integer)


class CostCode(PlanningRow):
    __tablename__ = "cost_codes"
    __table_args__ = (
        _project_fk("cost_codes"),
        UniqueConstraint("id", "organization_id", name="uq_cost_codes_id_organization_id"),
        UniqueConstraint("project_id", "code", name="uq_cost_codes_project_id_code"),
        ForeignKeyConstraint(
            ["parent_id", "organization_id"],
            ["cost_codes.id", "cost_codes.organization_id"],
            name="fk_cost_codes_parent_id_cost_codes",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["expense_head_id", "organization_id"],
            ["expense_heads.id", "expense_heads.organization_id"],
            name="fk_cost_codes_expense_head_id_expense_heads",
        ),
        CheckConstraint("code ~ '^[A-Za-z0-9.\\-]{1,20}$'", name="code"),
        CheckConstraint(_values("cost_type", c.CostType), name="cost_type"),
        CheckConstraint("parent_id IS NULL OR parent_id <> id", name="parent"),
        CheckConstraint("char_length(name) BETWEEN 1 AND 120", name="name"),
        CheckConstraint("char_length(gl_account_code) <= 30", name="gl_account_code"),
        CheckConstraint("char_length(cost_center) <= 40", name="cost_center"),
    )

    code: Mapped[str] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(String(120))
    parent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    cost_type: Mapped[str] = mapped_column(String(10))
    gl_account_code: Mapped[str | None] = mapped_column(String(30))
    expense_head_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    budget_category: Mapped[str | None] = mapped_column(String(80))
    cost_center: Mapped[str | None] = mapped_column(String(40))
    eligible_for_boq: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true")
    )
    eligible_for_procurement: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true")
    )
    description: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    sort_order: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")


class FinanceConfiguration(NumberedPlanningRow):
    __tablename__ = "finance_configurations"
    __table_args__ = (
        _project_fk("finance_configurations"),
        UniqueConstraint("project_id", "number", name="uq_finance_configurations_project_number"),
        Index(
            "uq_finance_configurations_project_key",
            "project_id",
            "key",
            unique=True,
            postgresql_where=text("key <> 'other'"),
        ),
        CheckConstraint(_values("key", c.FinanceKey), name="key"),
        CheckConstraint(_values("scope", c.ConfigScope), name="scope"),
        CheckConstraint(_values("status", c.ApprovalStatus), name="status"),
        CheckConstraint("key <> 'currency' OR value ~ '^[A-Z]{3}$'", name="currency"),
    )

    key: Mapped[str] = mapped_column(String(30))
    label: Mapped[str] = mapped_column(String(120))
    value: Mapped[str] = mapped_column(String(120))
    scope: Mapped[str] = mapped_column(String(10))
    owner: Mapped[str | None] = mapped_column(String(120))
    effective_date: Mapped[date | None] = mapped_column(Date)
    remarks: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20))


class WbsPackage(NumberedPlanningRow):
    __tablename__ = "wbs_packages"
    __table_args__ = (
        _project_fk("wbs_packages"),
        UniqueConstraint("id", "organization_id", name="uq_wbs_packages_id_organization_id"),
        UniqueConstraint("project_id", "number", name="uq_wbs_packages_project_number"),
        UniqueConstraint("project_id", "wbs_code", name="uq_wbs_packages_project_wbs_code"),
        ForeignKeyConstraint(
            ["parent_id", "organization_id"],
            ["wbs_packages.id", "wbs_packages.organization_id"],
            name="fk_wbs_packages_parent_id_wbs_packages",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["cost_code_id", "organization_id"],
            ["cost_codes.id", "cost_codes.organization_id"],
            name="fk_wbs_packages_cost_code_id_cost_codes",
            ondelete="RESTRICT",
        ),
        CheckConstraint("wbs_code ~ '^[0-9]+(\\.[0-9]+)*$'", name="wbs_code"),
        CheckConstraint("parent_id IS NULL OR parent_id <> id", name="parent"),
        CheckConstraint(
            "planned_finish IS NULL OR planned_start IS NULL OR planned_finish >= planned_start",
            name="dates",
        ),
        CheckConstraint(_values("status", c.ApprovalStatus), name="status"),
    )

    wbs_code: Mapped[str] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(String(120))
    parent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    cost_code_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    owner: Mapped[str | None] = mapped_column(String(120))
    phase: Mapped[str | None] = mapped_column(String(40))
    planned_start: Mapped[date | None] = mapped_column(Date)
    planned_finish: Mapped[date | None] = mapped_column(Date)
    description: Mapped[str | None] = mapped_column(Text)
    sort_order: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String(20))


class ScheduleBaseline(PlanningRow):
    __tablename__ = "schedule_baselines"
    __table_args__ = (
        _project_fk("schedule_baselines"),
        UniqueConstraint("id", "organization_id", name="uq_schedule_baselines_id_organization_id"),
        UniqueConstraint("project_id", "version", name="uq_schedule_baselines_project_version"),
        Index(
            "uq_schedule_baselines_approved",
            "project_id",
            unique=True,
            postgresql_where=text("status = 'approved'"),
        ),
        CheckConstraint(_values("status", c.BaselineStatus), name="status"),
    )

    version: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    notes: Mapped[str | None] = mapped_column(Text)


class ScheduleActivity(NumberedPlanningRow):
    __tablename__ = "schedule_activities"
    __table_args__ = (
        _project_fk("schedule_activities"),
        UniqueConstraint("id", "organization_id", name="uq_schedule_activities_id_organization_id"),
        UniqueConstraint("project_id", "number", name="uq_schedule_activities_project_number"),
        ForeignKeyConstraint(
            ["wbs_package_id", "organization_id"],
            ["wbs_packages.id", "wbs_packages.organization_id"],
            name="fk_schedule_activities_wbs_package_id_wbs_packages",
            ondelete="RESTRICT",
        ),
        CheckConstraint("duration_days > 0", name="duration"),
        CheckConstraint("planned_finish >= planned_start", name="dates"),
        CheckConstraint(_values("status", c.ActivityStatus), name="status"),
    )

    name: Mapped[str] = mapped_column(String(150))
    wbs_package_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    planned_start: Mapped[date] = mapped_column(Date)
    planned_finish: Mapped[date] = mapped_column(Date)
    duration_days: Mapped[int] = mapped_column(Integer)
    responsible_person: Mapped[str | None] = mapped_column(String(120))
    is_milestone: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    external_predecessor: Mapped[str | None] = mapped_column(String(120))
    sort_order: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String(20))


class ActivityDependency(PlanningRow):
    __tablename__ = "activity_dependencies"
    __table_args__ = (
        _project_fk("activity_dependencies"),
        ForeignKeyConstraint(
            ["activity_id", "organization_id"],
            ["schedule_activities.id", "schedule_activities.organization_id"],
            name="fk_activity_dependencies_activity_id_schedule_activities",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["predecessor_id", "organization_id"],
            ["schedule_activities.id", "schedule_activities.organization_id"],
            name="fk_activity_dependencies_predecessor_id_schedule_activities",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "activity_id", "predecessor_id", name="uq_activity_dependencies_activity_predecessor"
        ),
        CheckConstraint("activity_id <> predecessor_id", name="not_self"),
        CheckConstraint("dependency_type IN ('FS', 'SS', 'FF', 'SF')", name="dependency_type"),
        CheckConstraint("lag_days BETWEEN -365 AND 365", name="lag"),
    )

    activity_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    predecessor_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    dependency_type: Mapped[str] = mapped_column(String(2), default="FS", server_default="FS")
    lag_days: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")


class ScheduleMilestone(NumberedPlanningRow):
    __tablename__ = "schedule_milestones"
    __table_args__ = (
        _project_fk("schedule_milestones"),
        UniqueConstraint("project_id", "number", name="uq_schedule_milestones_project_number"),
        ForeignKeyConstraint(
            ["linked_activity_id", "organization_id"],
            ["schedule_activities.id", "schedule_activities.organization_id"],
            name="fk_schedule_milestones_linked_activity_id_schedule_activities",
            ondelete="SET NULL (linked_activity_id)",
        ),
        ForeignKeyConstraint(
            ["construction_milestone_id", "organization_id"],
            ["construction_milestones.id", "construction_milestones.organization_id"],
            name="fk_schedule_milestones_construction_milestone",
            ondelete="RESTRICT",
        ),
        CheckConstraint(_values("status", c.MilestoneStatus), name="status"),
        CheckConstraint("(status = 'achieved') = (achieved_on IS NOT NULL)", name="achieved_on"),
    )

    name: Mapped[str] = mapped_column(String(120))
    phase: Mapped[str | None] = mapped_column(String(40))
    target_date: Mapped[date] = mapped_column(Date)
    owner: Mapped[str | None] = mapped_column(String(120))
    acceptance_criteria: Mapped[str | None] = mapped_column(Text)
    linked_activity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    construction_milestone_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    sort_order: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")
    achieved_on: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20))


class BudgetVersion(PlanningRow):
    __tablename__ = "budget_versions"
    __table_args__ = (
        _project_fk("budget_versions"),
        UniqueConstraint("id", "organization_id", name="uq_budget_versions_id_organization_id"),
        UniqueConstraint("project_id", "code", name="uq_budget_versions_project_code"),
        Index(
            "uq_budget_versions_approved_baseline",
            "project_id",
            unique=True,
            postgresql_where=text("kind = 'approved_baseline' AND status = 'approved'"),
        ),
        CheckConstraint(_values("kind", c.BudgetKind), name="kind"),
        CheckConstraint(_values("status", c.BudgetStatus), name="status"),
        CheckConstraint("declared_amount IS NULL OR declared_amount >= 0", name="declared_amount"),
    )

    code: Mapped[str] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(30))
    purpose: Mapped[str | None] = mapped_column(String(160))
    declared_amount: Mapped[Decimal | None] = mapped_column(Numeric(16, 2))
    owner: Mapped[str | None] = mapped_column(String(120))
    effective_date: Mapped[date | None] = mapped_column(Date)
    revision_reason: Mapped[str | None] = mapped_column(Text)
    approver: Mapped[str | None] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(20))


class BudgetLine(PlanningRow):
    __tablename__ = "budget_lines"
    __table_args__ = (
        _project_fk("budget_lines"),
        ForeignKeyConstraint(
            ["budget_version_id", "organization_id"],
            ["budget_versions.id", "budget_versions.organization_id"],
            name="fk_budget_lines_budget_version_id_budget_versions",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["cost_code_id", "organization_id"],
            ["cost_codes.id", "cost_codes.organization_id"],
            name="fk_budget_lines_cost_code_id_cost_codes",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("budget_version_id", "category", name="uq_budget_lines_version_category"),
        CheckConstraint("amount >= 0", name="amount"),
        CheckConstraint(_values("status", c.BudgetStatus), name="status"),
    )

    budget_version_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    cost_code_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    category: Mapped[str] = mapped_column(String(120))
    amount: Mapped[Decimal] = mapped_column(Numeric(16, 2))
    basis_of_estimate: Mapped[str | None] = mapped_column(String(200))
    assumptions: Mapped[str | None] = mapped_column(Text)
    responsible_person: Mapped[str | None] = mapped_column(String(120))
    remarks: Mapped[str | None] = mapped_column(Text)
    sort_order: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String(20))


class FeasibilityScenario(PlanningRow):
    __tablename__ = "feasibility_scenarios"
    __table_args__ = (
        _project_fk("feasibility_scenarios"),
        ForeignKeyConstraint(
            ["budget_version_id", "organization_id"],
            ["budget_versions.id", "budget_versions.organization_id"],
            name="fk_feasibility_scenarios_budget_version_id_budget_versions",
            ondelete="SET NULL (budget_version_id)",
        ),
        UniqueConstraint("project_id", "name", name="uq_feasibility_scenarios_project_name"),
        Index(
            "uq_feasibility_scenarios_primary",
            "project_id",
            unique=True,
            postgresql_where=text("is_primary"),
        ),
        CheckConstraint("saleable_area_sqft >= 0", name="saleable_area"),
        CheckConstraint("expected_rate >= 0", name="expected_rate"),
        CheckConstraint("estimated_cost >= 0", name="estimated_cost"),
    )

    name: Mapped[str] = mapped_column(String(80))
    saleable_area_sqft: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    expected_rate: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    estimated_cost: Mapped[Decimal] = mapped_column(Numeric(16, 2))
    budget_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    notes: Mapped[str | None] = mapped_column(Text)


class OwnershipAllocation(NumberedPlanningRow):
    __tablename__ = "ownership_allocations"
    __table_args__ = (
        _project_fk("ownership_allocations"),
        UniqueConstraint(
            "id", "organization_id", name="uq_ownership_allocations_id_organization_id"
        ),
        UniqueConstraint("project_id", "number", name="uq_ownership_allocations_project_number"),
        CheckConstraint(_values("owner_type", c.OwnerType), name="owner_type"),
        CheckConstraint("share_percent > 0 AND share_percent <= 100", name="share_percent"),
        CheckConstraint(_values("allocation_method", c.AllocationMethod), name="allocation_method"),
        CheckConstraint(_values("status", c.ApprovalStatus), name="status"),
    )

    name: Mapped[str] = mapped_column(String(120))
    owner_type: Mapped[str] = mapped_column(String(12))
    share_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    agreement_reference: Mapped[str | None] = mapped_column(String(60))
    eligible_for_developer_sales: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    allocation_method: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20))
