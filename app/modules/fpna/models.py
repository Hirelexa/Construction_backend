"""Financial planning records (RC4): budget plans and their months, adjustments, revenue plans, company
facilities and their events, bank-match allocations, cash projections, forecasts, insights, closures
and period locks.

Existing records stay the source of truth for money that moved (receipts, expenses, contractor bills,
pay runs, bank rows): these tables hold only what planning adds. Every table carries ``organization_id``
and a composite project foreign key; row level security is in the migration.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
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
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

STATES = (
    "draft",
    "submitted",
    "returned",
    "approved",
    "active",
    "rejected",
    "superseded",
    "cancelled",
    "closed",
)
TRANSFER_STATES = (
    "draft",
    "submitted",
    "returned",
    "rejected",
    "cancelled",
    "approved",
    "recorded",
    "reversed",
)
MOVE_KINDS = ("carry_next", "spread", "transfer", "reserve", "defer", "lapse", "supplement")
METHODS = (
    "equal",
    "manual",
    "percentage",
    "seasonal",
    "sales",
    "milestone",
    "history",
    "recommendation",
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True, nullable=False
    )


def _user() -> Mapped[uuid.UUID | None]:
    return mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))


def _project(table: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["project_id", "organization_id"],
        ["projects.id", "projects.organization_id"],
        ondelete="CASCADE",
        name=f"fk_{table}_project_id_projects",
    )


def _money() -> Mapped[Decimal]:
    return mapped_column(Numeric(18, 2))


class Rc4Row(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __abstract__ = True


class FpnaPlan(Rc4Row):
    """One annual budget plan (a version). Revisions are new rows that point at the one they replace."""

    __tablename__ = "fpna_plans"
    __table_args__ = (
        _project("fpna_plans"),
        UniqueConstraint("id", "project_id", "organization_id", name="uq_fpna_plans_scope"),
        CheckConstraint(_in("status", STATES), name="status"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint("extract(day FROM fiscal_start) = 1", name="fiscal_start"),
        CheckConstraint("policy IN ('approval', 'lapse', 'reserve', 'carry_next')", name="policy"),
        # One active plan per fiscal year of a project: activating a revision supersedes the old one.
        Index(
            "uq_fpna_plans_active",
            "project_id",
            "fiscal_start",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index("ix_fpna_plans_project", "project_id", "fiscal_start", "created_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    root_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    previous_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    revision: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    status: Mapped[str] = mapped_column(String(12), server_default="draft", default="draft")
    name: Mapped[str] = mapped_column(String(200))
    fiscal_start: Mapped[date] = mapped_column(Date)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    currency: Mapped[str] = mapped_column(String(3), server_default="INR")
    policy: Mapped[str] = mapped_column(String(12))
    total: Mapped[Decimal] = _money()
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    revision_reason: Mapped[str | None] = mapped_column(String(1000))
    digest: Mapped[str | None] = mapped_column(String(64))
    created_by: Mapped[uuid.UUID | None] = _user()
    submitted_by: Mapped[uuid.UUID | None] = _user()


class FpnaPlanLine(Rc4Row):
    __tablename__ = "fpna_plan_lines"
    __table_args__ = (
        ForeignKeyConstraint(
            ["plan_id", "project_id", "organization_id"],
            ["fpna_plans.id", "fpna_plans.project_id", "fpna_plans.organization_id"],
            ondelete="CASCADE",
            name="fk_fpna_plan_lines_plan_id_fpna_plans",
        ),
        UniqueConstraint("plan_id", "key", name="uq_fpna_plan_lines_key"),
        CheckConstraint(_in("method", METHODS), name="method"),
        Index(
            "ix_fpna_plan_lines_dims",
            "project_id",
            "department_id",
            "cost_center_id",
            "category_id",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    key: Mapped[uuid.UUID] = mapped_column(Uuid)
    position: Mapped[int] = mapped_column(Integer)
    department_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    cost_center_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    category_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    annual: Mapped[Decimal] = _money()
    method: Mapped[str] = mapped_column(String(16))
    basis: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class FpnaPlanMonth(Rc4Row):
    """The annual baseline split into months. Never changed after approval: movements are legs."""

    __tablename__ = "fpna_plan_months"
    __table_args__ = (
        ForeignKeyConstraint(
            ["plan_id", "project_id", "organization_id"],
            ["fpna_plans.id", "fpna_plans.project_id", "fpna_plans.organization_id"],
            ondelete="CASCADE",
            name="fk_fpna_plan_months_plan_id_fpna_plans",
        ),
        ForeignKeyConstraint(
            ["line_id"], ["fpna_plan_lines.id"], ondelete="CASCADE", name="fk_fpna_plan_months_line"
        ),
        UniqueConstraint("line_id", "month", name="uq_fpna_plan_months_line_month"),
        CheckConstraint("extract(day FROM month) = 1", name="month"),
        CheckConstraint("baseline >= 0", name="baseline"),
        Index("ix_fpna_plan_months_plan", "plan_id", "month"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    line_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    month: Mapped[date] = mapped_column(Date)
    baseline: Mapped[Decimal] = _money()
    weight: Mapped[Decimal | None] = mapped_column(Numeric(10, 8))


class FpnaAdjustment(Rc4Row):
    __tablename__ = "fpna_adjustments"
    __table_args__ = (
        _project("fpna_adjustments"),
        UniqueConstraint("id", "project_id", "organization_id", name="uq_fpna_adjustments_scope"),
        CheckConstraint(_in("status", STATES), name="status"),
        CheckConstraint(_in("kind", MOVE_KINDS), name="kind"),
        # An insight becomes at most one request (not counting cancelled or rejected ones).
        Index(
            "uq_fpna_adjustments_insight",
            "insight_id",
            unique=True,
            postgresql_where=text(
                "insight_id IS NOT NULL AND status NOT IN ('cancelled', 'rejected')"
            ),
        ),
        Index("ix_fpna_adjustments_project", "project_id", "status", "created_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    status: Mapped[str] = mapped_column(String(12), server_default="draft", default="draft")
    kind: Mapped[str] = mapped_column(String(12))
    reason: Mapped[str] = mapped_column(String(1000))
    reserve_delta: Mapped[Decimal] = _money()
    authority_delta: Mapped[Decimal] = _money()
    insight_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    digest: Mapped[str | None] = mapped_column(String(64))
    effective_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID | None] = _user()
    submitted_by: Mapped[uuid.UUID | None] = _user()
    # What the movement is for, which the stored kind cannot say (a surrender and a lapse are both a ``lapse``
    # movement; a pool release is a ``supplement``): see ``authority.label_of``.
    action_label: Mapped[str | None] = mapped_column(String(14))


class FpnaAdjustmentLeg(Rc4Row):
    """One signed movement on one line and month. Applied only when the adjustment is approved."""

    __tablename__ = "fpna_adjustment_legs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["adjustment_id", "project_id", "organization_id"],
            [
                "fpna_adjustments.id",
                "fpna_adjustments.project_id",
                "fpna_adjustments.organization_id",
            ],
            ondelete="CASCADE",
            name="fk_fpna_adjustment_legs_adjustment",
        ),
        ForeignKeyConstraint(
            ["plan_id", "project_id", "organization_id"],
            ["fpna_plans.id", "fpna_plans.project_id", "fpna_plans.organization_id"],
            name="fk_fpna_adjustment_legs_plan",
        ),
        UniqueConstraint("adjustment_id", "position", name="uq_fpna_adjustment_legs_position"),
        Index("ix_fpna_adjustment_legs_plan", "plan_id", "line_key", "month"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    adjustment_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    position: Mapped[int] = mapped_column(Integer)
    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    line_key: Mapped[uuid.UUID] = mapped_column(Uuid)
    month: Mapped[date] = mapped_column(Date)
    delta: Mapped[Decimal] = _money()
    expected_version: Mapped[int] = mapped_column(Integer)


class FpnaSourceMapping(Rc4Row):
    """Which department, cost centre and category a kind of source record belongs to."""

    __tablename__ = "fpna_source_mappings"
    __table_args__ = (
        _project("fpna_source_mappings"),
        UniqueConstraint(
            "project_id",
            "module",
            "key_id",
            name="uq_fpna_source_mappings_key",
            postgresql_nulls_not_distinct=True,
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    module: Mapped[str] = mapped_column(String(30))
    key_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    department_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    cost_center_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    category_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    updated_by: Mapped[uuid.UUID | None] = _user()


class FpnaRevenuePlan(Rc4Row):
    __tablename__ = "fpna_revenue_plans"
    __table_args__ = (
        _project("fpna_revenue_plans"),
        CheckConstraint(_in("status", STATES), name="status"),
        Index(
            "uq_fpna_revenue_active",
            "project_id",
            "fiscal_start",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index("ix_fpna_revenue_project", "project_id", "created_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    status: Mapped[str] = mapped_column(String(12), server_default="draft", default="draft")
    name: Mapped[str] = mapped_column(String(200))
    fiscal_start: Mapped[date] = mapped_column(Date)
    months: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    reason: Mapped[str] = mapped_column(String(1000))
    source: Mapped[dict[str, Any]] = mapped_column(JSONB)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID | None] = _user()
    submitted_by: Mapped[uuid.UUID | None] = _user()


class FpnaLender(Rc4Row):
    """A bank or institution that lends to the company. There is no lender master elsewhere."""

    __tablename__ = "fpna_lenders"
    __table_args__ = (UniqueConstraint("organization_id", "name", name="uq_fpna_lenders_name"),)

    organization_id: Mapped[uuid.UUID] = _org()
    name: Mapped[str] = mapped_column(String(200))
    active: Mapped[bool] = mapped_column(Boolean, server_default="true", default=True)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    updated_by: Mapped[uuid.UUID | None] = _user()


class FpnaFacility(Rc4Row):
    """Company debt. Separate from customer loans: a sanction is permission to borrow, not cash."""

    __tablename__ = "fpna_facilities"
    __table_args__ = (
        _project("fpna_facilities"),
        UniqueConstraint("id", "project_id", "organization_id", name="uq_fpna_facilities_scope"),
        UniqueConstraint("project_id", "reference", name="uq_fpna_facilities_reference"),
        CheckConstraint(_in("status", STATES), name="status"),
        CheckConstraint(
            "sanctioned > 0 AND term_months >= 1 AND moratorium_months >= 0", name="terms"
        ),
        CheckConstraint("moratorium_months < term_months", name="moratorium"),
        CheckConstraint("method IN ('emi', 'equal_principal', 'bullet', 'custom')", name="method"),
        CheckConstraint("interest_treatment IN ('pay', 'capitalize')", name="interest_treatment"),
        Index("ix_fpna_facilities_project", "project_id", "created_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    status: Mapped[str] = mapped_column(String(12), server_default="draft", default="draft")
    lender_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    reference: Mapped[str] = mapped_column(String(120))
    purpose: Mapped[str] = mapped_column(String(300))
    sanctioned: Mapped[Decimal] = _money()
    annual_rate: Mapped[Decimal] = mapped_column(Numeric(9, 6))
    term_months: Mapped[int] = mapped_column(Integer)
    first_due: Mapped[date] = mapped_column(Date)
    method: Mapped[str] = mapped_column(String(16))
    moratorium_months: Mapped[int] = mapped_column(Integer)
    interest_treatment: Mapped[str] = mapped_column(String(12))
    fees: Mapped[Decimal] = _money()
    schedule: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    schedule_version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    schedule_history: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb"), default=list
    )
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID | None] = _user()
    submitted_by: Mapped[uuid.UUID | None] = _user()


class FpnaDebtEvent(Rc4Row):
    __tablename__ = "fpna_debt_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["facility_id", "project_id", "organization_id"],
            ["fpna_facilities.id", "fpna_facilities.project_id", "fpna_facilities.organization_id"],
            ondelete="CASCADE",
            name="fk_fpna_debt_events_facility",
        ),
        UniqueConstraint("id", "project_id", "organization_id", name="uq_fpna_debt_events_scope"),
        CheckConstraint(_in("status", STATES), name="status"),
        CheckConstraint(
            "kind IN ('draw', 'repayment', 'prepayment', 'fee', 'reversal')", name="kind"
        ),
        CheckConstraint("principal >= 0 AND interest >= 0 AND fees >= 0", name="amounts"),
        # One reversal per event.
        Index(
            "uq_fpna_debt_events_reversal",
            "reverses_id",
            unique=True,
            postgresql_where=text(
                "reverses_id IS NOT NULL AND status NOT IN ('cancelled', 'rejected')"
            ),
        ),
        Index("ix_fpna_debt_events_facility", "facility_id", "event_on", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    facility_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    status: Mapped[str] = mapped_column(String(12), server_default="draft", default="draft")
    kind: Mapped[str] = mapped_column(String(12))
    event_on: Mapped[date] = mapped_column(Date)
    principal: Mapped[Decimal] = _money()
    interest: Mapped[Decimal] = _money()
    fees: Mapped[Decimal] = _money()
    reference: Mapped[str] = mapped_column(String(200))
    evidence_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    reverses_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reason: Mapped[str] = mapped_column(String(1000))
    cash_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID | None] = _user()
    submitted_by: Mapped[uuid.UUID | None] = _user()


class FpnaCash(Rc4Row):
    """The cash projection: one row per obligation, rebuilt from the records that own the money.
    The id is derived from the source, so a rebuild updates a row and never duplicates it."""

    __tablename__ = "fpna_cash"
    __table_args__ = (
        _project("fpna_cash"),
        UniqueConstraint("project_id", "obligation_key", name="uq_fpna_cash_obligation"),
        CheckConstraint("direction IN ('in', 'out')", name="direction"),
        CheckConstraint("class IN ('operating', 'investing', 'financing')", name="class"),
        CheckConstraint(
            "stage IN ('planned', 'committed', 'invoiced', 'recorded', 'cleared', 'reversed')",
            name="stage",
        ),
        Index("ix_fpna_cash_project", "project_id", "direction", "due_on", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    obligation_key: Mapped[str] = mapped_column(String(300))
    source: Mapped[dict[str, Any]] = mapped_column(JSONB)
    direction: Mapped[str] = mapped_column(String(3))
    class_: Mapped[str] = mapped_column("class", String(12))
    stage: Mapped[str] = mapped_column(String(10))
    amount: Mapped[Decimal] = _money()
    remaining: Mapped[Decimal] = _money()
    due_on: Mapped[date | None] = mapped_column(Date)
    cleared_on: Mapped[date | None] = mapped_column(Date)
    forecast_on: Mapped[date | None] = mapped_column(Date)
    planned_on: Mapped[date | None] = mapped_column(
        Date
    )  # the original planned date, never rewritten
    # Where planned_on came from: plan | contract | legacy (backfilled by a migration from a date that may
    # since have moved: reported as unavailable, never as the original) | unavailable (none was recorded).
    planned_on_basis: Mapped[str | None] = mapped_column(String(12))
    dimensions: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    bank_ref: Mapped[str | None] = mapped_column(String(100))
    digest: Mapped[str] = mapped_column(String(64))
    # What bank-cleared matches have already covered (set only by an approved match).
    matched: Mapped[Decimal] = mapped_column(Numeric(18, 2), server_default="0", default=Decimal(0))


class FpnaMatch(Rc4Row):
    __tablename__ = "fpna_matches"
    __table_args__ = (
        _project("fpna_matches"),
        UniqueConstraint("id", "project_id", "organization_id", name="uq_fpna_matches_scope"),
        CheckConstraint(_in("status", STATES), name="status"),
        Index(
            "uq_fpna_matches_reversal",
            "reversal_of",
            unique=True,
            postgresql_where=text(
                "reversal_of IS NOT NULL AND status NOT IN ('cancelled', 'rejected')"
            ),
        ),
        Index("ix_fpna_matches_project", "project_id", "created_at", "id"),
        Index("ix_fpna_matches_bank", "bank_row_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    status: Mapped[str] = mapped_column(String(12), server_default="draft", default="draft")
    bank_row_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    bank_version: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(1000))
    reversal_of: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    owner_id: Mapped[uuid.UUID | None] = (
        _user()
    )  # who may correct it (set at creation, moved by a supervisor)
    created_by: Mapped[uuid.UUID | None] = _user()
    submitted_by: Mapped[uuid.UUID | None] = _user()


class FpnaMatchPart(Rc4Row):
    __tablename__ = "fpna_match_parts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["match_id", "project_id", "organization_id"],
            ["fpna_matches.id", "fpna_matches.project_id", "fpna_matches.organization_id"],
            ondelete="CASCADE",
            name="fk_fpna_match_parts_match",
        ),
        UniqueConstraint("match_id", "cash_id", name="uq_fpna_match_parts_cash"),
        CheckConstraint("amount > 0", name="amount"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    match_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    cash_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    cash_version: Mapped[int] = mapped_column(Integer)
    amount: Mapped[Decimal] = _money()


class FpnaScenario(Rc4Row):
    __tablename__ = "fpna_scenarios"
    __table_args__ = (
        _project("fpna_scenarios"),
        CheckConstraint(_in("status", STATES), name="status"),
        Index("ix_fpna_scenarios_project", "project_id", "created_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    status: Mapped[str] = mapped_column(String(12), server_default="active", default="active")
    data: Mapped[dict[str, Any]] = mapped_column(JSONB)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID | None] = _user()


class FpnaJob(Rc4Row):
    __tablename__ = "fpna_jobs"
    __table_args__ = (
        _project("fpna_jobs"),
        CheckConstraint("state IN ('queued', 'running', 'succeeded', 'failed')", name="state"),
        Index(
            "uq_fpna_jobs_open",
            "project_id",
            "coalesce_key",
            unique=True,
            postgresql_where=text("state IN ('queued', 'running')"),
        ),
        Index("ix_fpna_jobs_state", "state", "next_attempt_at", "created_at"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    state: Mapped[str] = mapped_column(String(10), server_default="queued", default="queued")
    params: Mapped[dict[str, Any]] = mapped_column(JSONB)
    coalesce_key: Mapped[str] = mapped_column(String(64))
    result_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    error: Mapped[str | None] = mapped_column(String(500))
    attempts: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    requested_by: Mapped[uuid.UUID | None] = _user()
    trigger: Mapped[str] = mapped_column(String(14), server_default="manual", default="manual")
    parent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class FpnaForecast(Rc4Row):
    """An immutable forecast snapshot with the versions of everything it read."""

    __tablename__ = "fpna_forecasts"
    __table_args__ = (
        _project("fpna_forecasts"),
        UniqueConstraint("id", "project_id", "organization_id", name="uq_fpna_forecasts_scope"),
        Index("ix_fpna_forecasts_project", "project_id", "generated_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    run: Mapped[dict[str, Any]] = mapped_column(JSONB)
    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    coverage: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    complete: Mapped[bool] = mapped_column(Boolean)
    periods: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    first_breach: Mapped[date | None] = mapped_column(Date)
    peak_gap: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    unscheduled: Mapped[Decimal] = _money()
    out_of_horizon: Mapped[Decimal] = _money()
    scope_projects: Mapped[list[str]] = mapped_column(JSONB)
    source_versions: Mapped[dict[str, Any]] = mapped_column(JSONB)
    fingerprint: Mapped[str] = mapped_column(String(64))
    job_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    scenario_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class FpnaForecastEntry(Rc4Row):
    __tablename__ = "fpna_forecast_entries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["forecast_id", "project_id", "organization_id"],
            ["fpna_forecasts.id", "fpna_forecasts.project_id", "fpna_forecasts.organization_id"],
            ondelete="CASCADE",
            name="fk_fpna_forecast_entries_forecast",
        ),
        Index("ix_fpna_forecast_entries", "forecast_id", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    forecast_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)


class FpnaInsight(Rc4Row):
    __tablename__ = "fpna_insights"
    __table_args__ = (
        _project("fpna_insights"),
        CheckConstraint(
            "kind IN ('underspend', 'overrun', 'collection_risk', 'shortage', 'channel_cost', 'debt_dependency')",
            name="kind",
        ),
        CheckConstraint("status IN ('new', 'reviewed', 'dismissed', 'converted')", name="status"),
        UniqueConstraint("project_id", "dedupe_key", name="uq_fpna_insights_key"),
        Index("ix_fpna_insights_project", "project_id", "generated_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    dedupe_key: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(10), server_default="new", default="new")
    title: Mapped[str] = mapped_column(String(300))
    rationale: Mapped[str] = mapped_column(Text)
    evidence: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))
    limitations: Mapped[list[str]] = mapped_column(JSONB)
    generated_by: Mapped[str] = mapped_column(String(8), server_default="rules")
    model_version: Mapped[str] = mapped_column(String(80))
    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    suggested: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    linked_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reviewed_by: Mapped[uuid.UUID | None] = _user()


class FpnaException(Rc4Row):
    __tablename__ = "fpna_exceptions"
    __table_args__ = (
        _project("fpna_exceptions"),
        CheckConstraint("state IN ('open', 'assigned', 'resolved')", name="state"),
        CheckConstraint("kind IN ('bank', 'budget', 'forecast')", name="kind"),
        UniqueConstraint("project_id", "dedupe_key", name="uq_fpna_exceptions_key"),
        Index("ix_fpna_exceptions_project", "project_id", "state", "month", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    dedupe_key: Mapped[str] = mapped_column(String(300))
    month: Mapped[date] = mapped_column(Date)
    state: Mapped[str] = mapped_column(String(10), server_default="open", default="open")
    owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    source: Mapped[dict[str, Any]] = mapped_column(JSONB)
    kind: Mapped[str] = mapped_column(String(10))
    detail: Mapped[str] = mapped_column(String(500))
    blocking: Mapped[bool] = mapped_column(Boolean, server_default="false")
    resolution: Mapped[str | None] = mapped_column(String(1000))


class FpnaClosure(Rc4Row):
    __tablename__ = "fpna_closures"
    __table_args__ = (
        _project("fpna_closures"),
        UniqueConstraint("project_id", "month", name="uq_fpna_closures_month"),
        UniqueConstraint("id", "project_id", "organization_id", name="uq_fpna_closures_scope"),
        CheckConstraint(_in("status", STATES), name="status"),
        CheckConstraint("extract(day FROM month) = 1", name="month"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    status: Mapped[str] = mapped_column(String(12), server_default="draft", default="draft")
    month: Mapped[date] = mapped_column(Date)
    reason: Mapped[str] = mapped_column(String(1000))
    blockers: Mapped[list[str]] = mapped_column(JSONB)
    checks: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reopen_pending: Mapped[bool] = mapped_column(Boolean, server_default="false")
    reopen_reason: Mapped[str | None] = mapped_column(String(1000))
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID | None] = _user()
    submitted_by: Mapped[uuid.UUID | None] = _user()


class FpnaSnapshot(Rc4Row):
    """What the books said when a month was closed. Never updated or deleted."""

    __tablename__ = "fpna_snapshots"
    __table_args__ = (
        _project("fpna_snapshots"),
        Index("ix_fpna_snapshots_closure", "closure_id", "created_at"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    closure_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    month: Mapped[date] = mapped_column(Date)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)


class FpnaPeriodLock(Rc4Row):
    __tablename__ = "fpna_period_locks"
    __table_args__ = (
        _project("fpna_period_locks"),
        UniqueConstraint("project_id", "month", name="uq_fpna_period_locks_month"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    month: Mapped[date] = mapped_column(Date)
    closure_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    locked: Mapped[bool] = mapped_column(Boolean, server_default="true")


class FpnaExportFile(Rc4Row):
    __tablename__ = "fpna_export_files"
    __table_args__ = (
        _project("fpna_export_files"),
        UniqueConstraint("document_id", name="uq_fpna_export_files_document"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    document_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    report: Mapped[str] = mapped_column(String(20))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    requested_by: Mapped[uuid.UUID | None] = _user()
    scope: Mapped[str | None] = mapped_column(String(12))
    format: Mapped[str | None] = mapped_column(String(4))
    view_grant: Mapped[str | None] = mapped_column(String(60))  # the grant the report itself needs
    # The department scope it was prepared under (0140): the sorted department ids for a limited person,
    # None for every department. ``scope_recorded`` is false on files made before it was recorded, which
    # therefore fail closed for limited readers.
    departments: Mapped[list[str] | None] = mapped_column(JSONB)
    scope_recorded: Mapped[bool] = mapped_column(Boolean, server_default="false", default=False)


class FpnaPreview(Rc4Row):
    """A short-lived preview digest: it is accepted only for the exact input it was made for."""

    __tablename__ = "fpna_previews"
    __table_args__ = (
        _project("fpna_previews"),
        UniqueConstraint("project_id", "digest", name="uq_fpna_previews_digest"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    digest: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(20))
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FpnaTransfer(Rc4Row):
    """Money moved from one project's bank account to another's inside the organization (one legal
    entity). Approved by someone else, recorded when the bank movement is confirmed, then reconciled
    leg by leg. The two cash legs are ``fpna_cash`` rows keyed ``transfer:<reference>``."""

    __tablename__ = "fpna_transfers"
    __table_args__ = (
        _project("fpna_transfers"),
        UniqueConstraint("organization_id", "reference", name="uq_fpna_transfers_reference"),
        CheckConstraint(_in("status", TRANSFER_STATES), name="status"),
        CheckConstraint("amount > 0", name="amount"),
        CheckConstraint("project_id <> destination_project_id", name="projects"),
        CheckConstraint("currency = 'INR'", name="currency"),
        ForeignKeyConstraint(
            ["destination_project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_fpna_transfers_destination_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["source_account_id", "organization_id"],
            ["bank_accounts.id", "bank_accounts.organization_id"],
            name="fk_fpna_transfers_source_account_id_bank_accounts",
        ),
        ForeignKeyConstraint(
            ["destination_account_id", "organization_id"],
            ["bank_accounts.id", "bank_accounts.organization_id"],
            name="fk_fpna_transfers_destination_account_id_bank_accounts",
        ),
        Index("ix_fpna_transfers_project", "project_id", "status", "created_at", "id"),
        Index("ix_fpna_transfers_destination", "destination_project_id", "status", "created_at"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    destination_project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_account_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    destination_account_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    status: Mapped[str] = mapped_column(String(10), server_default="draft", default="draft")
    amount: Mapped[Decimal] = _money()
    currency: Mapped[str] = mapped_column(String(3), server_default="INR", default="INR")
    transfer_date: Mapped[date] = mapped_column(Date)
    reference: Mapped[str] = mapped_column(String(100))
    reason: Mapped[str] = mapped_column(String(1000))
    evidence_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    external_reference: Mapped[str | None] = mapped_column(String(100))
    executed_on: Mapped[date | None] = mapped_column(Date)
    created_by: Mapped[uuid.UUID | None] = _user()
    submitted_by: Mapped[uuid.UUID | None] = _user()
    approved_by: Mapped[uuid.UUID | None] = _user()
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recorded_by: Mapped[uuid.UUID | None] = _user()
    recorded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reversed_by: Mapped[uuid.UUID | None] = _user()
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reversal_reason: Mapped[str | None] = mapped_column(String(1000))


class FpnaDepartmentScope(Rc4Row):
    """A person limited to some departments of the budget (optionally on one project only). A person with
    no row here is not limited; a person with the ``fpna_access:all_departments`` grant is never limited.
    The department and the person must belong to the organization; the project, when given, too."""

    __tablename__ = "fpna_department_scopes"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "department_id",
            "project_id",
            name="uq_fpna_department_scopes_grant",
            postgresql_nulls_not_distinct=True,
        ),
        ForeignKeyConstraint(
            ["department_id", "organization_id"],
            ["departments.id", "departments.organization_id"],
            ondelete="CASCADE",
            name="fk_fpna_department_scopes_department_id_departments",
        ),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_fpna_department_scopes_project_id_projects",
        ),
        Index("ix_fpna_department_scopes_user", "organization_id", "user_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    department_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    project_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID | None] = _user()


class FpnaMatchHistory(Rc4Row):
    """The history of a bank match, append-only: who prepared, corrected, handed over, sent and decided
    it, and why. A row is never changed or removed (a trigger refuses it). It is also what keeps a person
    who touched a match from deciding it."""

    __tablename__ = "fpna_match_history"
    __table_args__ = (
        _project("fpna_match_history"),
        CheckConstraint(
            "action IN ('created', 'corrected', 'assigned', 'submitted', 'withdrawn', 'approved',"
            " 'returned', 'rejected')",
            name="action",
        ),
        Index("ix_fpna_match_history_match", "match_id", "created_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    match_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    match_version: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(12))
    actor_id: Mapped[uuid.UUID | None] = _user()
    to_owner_id: Mapped[uuid.UUID | None] = _user()
    reason: Mapped[str | None] = mapped_column(String(1000))


POLICY_TYPES = (
    "budget_create", "budget_revise", "budget_movement", "carry_forward", "redistribution",
    "interdepartmental_transfer", "inter_project_transfer", "bank_reconciliation_exception",
    "loan_facility", "loan_drawdown", "prepayment", "financing_adjustment",
)  # fmt: skip


class FpnaGrantProvenance(Rc4Row):
    """Which role grants a migration wrote, so a rollback removes only those and never a grant that was
    given independently."""

    __tablename__ = "fpna_access_grant_provenance"
    __table_args__ = (
        UniqueConstraint("role_id", "permission", "origin", name="uq_fpna_grant_prov"),
    )

    role_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("module_roles.id", ondelete="CASCADE")
    )
    permission: Mapped[str] = mapped_column(String(80))
    origin: Mapped[str] = mapped_column(String(40))


class FpnaCollectionRevision(Rc4Row):
    """Every time the expected date of an outstanding collection moved, and why; the original date stays
    in ``fpna_cash.planned_on``."""

    __tablename__ = "fpna_collection_revisions"
    __table_args__ = (
        _project("fpna_collection_revisions"),
        Index("ix_fpna_collection_revisions_cash", "cash_id", "created_at", "id"),
        Index("ix_fpna_collection_revisions_project", "project_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    cash_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("fpna_cash.id", ondelete="CASCADE"))
    expected_on: Mapped[date] = mapped_column(Date)
    reason: Mapped[str] = mapped_column(String(300))


class FpnaApprovalPolicy(Rc4Row):
    """An approval limit as data: which transaction, how much, who approves, in what order. A change is a
    new version; an active version is never edited, and a request keeps the version it was sent under."""

    __tablename__ = "fpna_approval_policies"
    __table_args__ = (
        CheckConstraint(_in("status", ("draft", "active", "retired", "superseded")), name="status"),
        CheckConstraint(_in("transaction_type", POLICY_TYPES), name="transaction_type"),
        CheckConstraint("mode IN ('sequential', 'parallel')", name="mode"),
        CheckConstraint(
            "min_amount >= 0 AND (max_amount IS NULL OR max_amount > min_amount)", name="band"
        ),
        CheckConstraint("required_count >= 1", name="required_count"),
        UniqueConstraint("policy_key", "version", name="uq_fpna_approval_policies_version"),
        Index("ix_fpna_approval_policies_lookup", "organization_id", "transaction_type", "status"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    policy_key: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(12), default="draft")
    name: Mapped[str] = mapped_column(String(120))
    transaction_type: Mapped[str] = mapped_column(String(40))
    project_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    department_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    currency: Mapped[str] = mapped_column(String(3), default="INR")
    min_amount: Mapped[Decimal] = _money()
    max_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    mode: Mapped[str] = mapped_column(String(12), default="sequential")
    required_count: Mapped[int] = mapped_column(Integer, default=1)
    levels: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    escalation: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    delegation_allowed: Mapped[bool] = mapped_column(Boolean, default=False)
    effective_from: Mapped[date] = mapped_column(Date)
    expires_on: Mapped[date | None] = mapped_column(Date)
    reason: Mapped[str] = mapped_column(String(1000))
    created_by: Mapped[uuid.UUID | None] = _user()
    edited_by: Mapped[uuid.UUID | None] = _user()
    activated_by: Mapped[uuid.UUID | None] = _user()


class FpnaPolicyBinding(Rc4Row):
    """The policy version a request was sent under, and the approvals it has collected so far."""

    __tablename__ = "fpna_policy_bindings"
    __table_args__ = (
        _project("fpna_policy_bindings"),
        Index("ix_fpna_policy_bindings_project", "project_id"),
        UniqueConstraint(
            "source_type", "source_id", "source_version", name="uq_fpna_policy_bindings_source"
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_type: Mapped[str] = mapped_column(String(30))
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_version: Mapped[int] = mapped_column(Integer)
    policy_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("fpna_approval_policies.id", ondelete="RESTRICT")
    )
    policy_version: Mapped[int] = mapped_column(Integer)
    amount: Mapped[Decimal] = _money()
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    approvals: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    escalated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FpnaAccessRequest(Rc4Row):
    """A request to give a person a department on every project; decided by someone else."""

    __tablename__ = "fpna_access_requests"
    __table_args__ = (
        CheckConstraint(
            _in("status", ("pending", "approved", "rejected", "cancelled")), name="status"
        ),
        Index("ix_fpna_access_requests_org", "organization_id", "status", "created_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    version: Mapped[int] = mapped_column(Integer, default=1)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"))
    department_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    project_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(10), default="pending")
    reason: Mapped[str] = mapped_column(String(1000))
    requested_by: Mapped[uuid.UUID | None] = _user()
    decided_by: Mapped[uuid.UUID | None] = _user()
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_reason: Mapped[str | None] = mapped_column(String(1000))


class FpnaBudgetPolicy(Rc4Row):
    """What may be done with unused budget: which actions, caps, expiry, categories and periods."""

    __tablename__ = "fpna_budget_policies"
    __table_args__ = (
        CheckConstraint(_in("status", ("draft", "active", "retired")), name="status"),
        Index("ix_fpna_budget_policies_org", "organization_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(10), default="draft")
    name: Mapped[str] = mapped_column(String(120))
    project_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    department_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    eligible_category_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    actions_allowed: Mapped[list[str]] = mapped_column(JSONB, default=list)
    carry_cap_percent: Mapped[Decimal | None] = mapped_column(Numeric(7, 4))
    carry_cap_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    expiry_months: Mapped[int | None] = mapped_column(Integer)
    same_year_only: Mapped[bool] = mapped_column(Boolean, default=True)
    max_months_ahead: Mapped[int | None] = mapped_column(Integer)
    effective_from: Mapped[date] = mapped_column(Date)
    expires_on: Mapped[date | None] = mapped_column(Date)
    reason: Mapped[str] = mapped_column(String(1000))
    created_by: Mapped[uuid.UUID | None] = _user()
    edited_by: Mapped[uuid.UUID | None] = _user()


class FpnaBudgetRecommendation(Rc4Row):
    """Something worth a person's attention about a budget, with the figures behind it. It never moves
    money; converting it makes a draft request."""

    __tablename__ = "fpna_budget_recommendations"
    __table_args__ = (
        _project("fpna_budget_recommendations"),
        CheckConstraint(
            _in("status", ("open", "converted", "dismissed", "expired")), name="status"
        ),
        UniqueConstraint("dedupe_key", name="uq_fpna_budget_recommendations_dedupe"),
        Index("ix_fpna_budget_recommendations_project", "project_id", "status", "created_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, default=1)
    kind: Mapped[str] = mapped_column(String(20))
    plan_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    department_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    month: Mapped[date] = mapped_column(Date)
    amount: Mapped[Decimal] = _money()
    suggested_action: Mapped[str] = mapped_column(String(20))
    explanation: Mapped[str] = mapped_column(String(1000))
    evidence: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    assigned_role: Mapped[str] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(10), default="open")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    linked_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    dedupe_key: Mapped[str] = mapped_column(String(160))


class FpnaAutomationRun(Rc4Row):
    """One run of one automation rule for one period: what it created and what it skipped as a duplicate."""

    __tablename__ = "fpna_automation_runs"
    __table_args__ = (
        _project("fpna_automation_runs"),
        CheckConstraint(_in("status", ("succeeded", "failed", "skipped")), name="status"),
        UniqueConstraint(
            "organization_id", "project_id", "rule", "period", name="uq_fpna_automation_period"
        ),
        Index("ix_fpna_automation_runs_org", "organization_id", "created_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    rule: Mapped[str] = mapped_column(String(30))
    period: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(10), default="succeeded")
    created_count: Mapped[int] = mapped_column(Integer, default=0)
    duplicates_skipped: Mapped[int] = mapped_column(Integer, default=0)
    attempts: Mapped[int] = mapped_column(Integer, default=1)
    error: Mapped[str | None] = mapped_column(String(500))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class FpnaCarryBalance(Rc4Row):
    """Budget authority carried into a month under a policy that gives it a validity period.

    ``original_amount`` is what the approved carry moved; what is left of it is worked out from the month's
    use (consumed and committed cost and pending reservations use the carried amount first). ``expires_on`` is
    the **last day it may be used** (the validity period includes the destination month). When it passes the
    unused eligible part is frozen (``frozen_amount``): it cannot be moved again, only surrendered or lapsed.
    A carry out of a month that holds an active balance inherits its expiry, so chaining never extends it."""

    __tablename__ = "fpna_carry_balances"
    __table_args__ = (
        _project("fpna_carry_balances"),
        CheckConstraint(_in("status", ("active", "expired", "closed")), name="status"),
        CheckConstraint("original_amount > 0 AND frozen_amount >= 0", name="amounts"),
        UniqueConstraint(
            "adjustment_id", "destination_month", "line_key", name="uq_fpna_carry_balances_leg"
        ),
        Index("ix_fpna_carry_balances_project", "project_id", "status", "expires_on", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    root_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    line_key: Mapped[uuid.UUID] = mapped_column(Uuid)
    department_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    adjustment_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_balance_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    source_month: Mapped[date] = mapped_column(Date)
    destination_month: Mapped[date] = mapped_column(Date)
    original_amount: Mapped[Decimal] = _money()
    expires_on: Mapped[date] = mapped_column(Date)
    original_expires_on: Mapped[date | None] = mapped_column(
        Date
    )  # kept when an extension moves expires_on
    status: Mapped[str] = mapped_column(String(10), default="active")
    frozen_amount: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), default=Decimal(0), server_default="0"
    )
    policy_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    policy_version: Mapped[int | None] = mapped_column(Integer)
    warned_on: Mapped[date | None] = mapped_column(Date)


class FpnaCarryEvent(Rc4Row):
    """What happened to a carried balance, append-only (a trigger refuses any change or removal)."""

    __tablename__ = "fpna_carry_events"
    __table_args__ = (
        _project("fpna_carry_events"),
        CheckConstraint(
            _in("event", ("created", "warned", "expired", "released", "closed", "extended")),
            name="event",
        ),
        Index("ix_fpna_carry_events_balance", "balance_id", "created_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    balance_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("fpna_carry_balances.id", ondelete="CASCADE")
    )
    event: Mapped[str] = mapped_column(String(10))
    amount: Mapped[Decimal] = _money()
    detail: Mapped[str | None] = mapped_column(String(300))
    business_date: Mapped[date] = mapped_column(Date)


class FpnaAuthorityLedger(Rc4Row):
    """Every decision about unused authority, append-only (a trigger refuses any change or removal).

    ``pool_effect`` is what the entry did to the project's central budget pool: a surrender adds what it took
    out of the budget, a pool release takes out what it put back; the rest are 0. The pool balance is the sum,
    so the annual identity ``authority change + pool credits - pool releases = external supplements - lapses``
    holds by construction and no bank or cash row is ever involved."""

    __tablename__ = "fpna_authority_ledger"
    __table_args__ = (
        _project("fpna_authority_ledger"),
        CheckConstraint(
            _in(
                "entry",
                (
                    "retain",
                    "reserve",
                    "surrender",
                    "lapse",
                    "pool_release",
                    "carry_forward",
                    "redistribute",
                ),
            ),
            name="entry",
        ),
        CheckConstraint("amount >= 0", name="amount"),
        Index("ix_fpna_authority_ledger_project", "project_id", "created_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    entry: Mapped[str] = mapped_column(String(14))
    amount: Mapped[Decimal] = _money()
    pool_effect: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), default=Decimal(0), server_default="0"
    )
    adjustment_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    plan_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    line_key: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    month: Mapped[date | None] = mapped_column(Date)
    department_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reason: Mapped[str] = mapped_column(String(1000))
    business_date: Mapped[date] = mapped_column(Date)
    created_by: Mapped[uuid.UUID | None] = _user()


class FpnaCarryExtension(Rc4Row):
    """A request to move the expiry of a carried balance later. It needs a reason and a second person's
    approval; the balance keeps its original expiry beside the revised one. Only an unexpired balance can be
    extended: expired authority is never revived."""

    __tablename__ = "fpna_carry_extensions"
    __table_args__ = (
        _project("fpna_carry_extensions"),
        CheckConstraint(_in("status", ("pending", "approved", "rejected")), name="status"),
        Index(
            "uq_fpna_carry_extensions_pending",
            "balance_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    balance_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("fpna_carry_balances.id", ondelete="CASCADE")
    )
    status: Mapped[str] = mapped_column(String(10), default="pending", server_default="pending")
    from_expires_on: Mapped[date] = mapped_column(Date)
    to_expires_on: Mapped[date] = mapped_column(Date)
    reason: Mapped[str] = mapped_column(String(300))
    requested_by: Mapped[uuid.UUID | None] = _user()
    decided_by: Mapped[uuid.UUID | None] = _user()
    decision_reason: Mapped[str | None] = mapped_column(String(300))
    decided_on: Mapped[date | None] = mapped_column(Date)
