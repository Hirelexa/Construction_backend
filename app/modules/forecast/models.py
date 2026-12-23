"""Cash flow forecasts: scenarios, jobs, published runs and the source-linked entries behind them.

A run is a snapshot: the as-of date and the state of every source when it was computed, so it can
be read back and compared. A newer run replaces the current one only by publishing atomically; a
slower, older job can never overwrite it. A scenario never writes to facts.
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
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

SCENARIO_KINDS = ("baseline", "operational", "conservative", "base", "optimistic", "custom")
JOB_STATES = ("queued", "running", "succeeded", "failed")
GRAINS = ("day", "week", "month", "quarter", "year")


def _sql(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True, nullable=False
    )


def _user() -> Mapped[uuid.UUID | None]:
    return mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))


def _project_fk(table: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["project_id", "organization_id"],
        ["projects.id", "projects.organization_id"],
        ondelete="CASCADE",
        name=f"fk_{table}_project_id_projects",
    )


class ForecastScenario(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "forecast_scenarios"
    __table_args__ = (
        _project_fk("forecast_scenarios"),
        ForeignKeyConstraint(
            ["sales_plan_id", "project_id", "organization_id"],
            ["sales_plans.id", "sales_plans.project_id", "sales_plans.organization_id"],
            name="fk_forecast_scenarios_sales_plan_id_sales_plans",
        ),
        UniqueConstraint("id", "organization_id", name="uq_forecast_scenarios_id_org"),
        UniqueConstraint(
            "id", "project_id", "organization_id", name="uq_forecast_scenarios_id_project"
        ),
        CheckConstraint(f"kind IN ({_sql(SCENARIO_KINDS)})", name="kind"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint(
            "price_multiplier > 0 AND cost_multiplier > 0 AND units_per_month >= 0"
            " AND cancellation BETWEEN 0 AND 100 AND conversion BETWEEN 0 AND 100"
            " AND cpl >= 0 AND financing >= 0",
            name="assumptions",
        ),
        Index("ix_forecast_scenarios_project", "project_id", "created_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    name: Mapped[str] = mapped_column(String(160))
    kind: Mapped[str] = mapped_column(String(15))
    sales_plan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    price_multiplier: Mapped[Decimal] = mapped_column(Numeric(14, 8))
    units_per_month: Mapped[int] = mapped_column(Integer)
    cancellation: Mapped[Decimal] = mapped_column(Numeric(11, 8))
    cpl: Mapped[Decimal] = mapped_column(Numeric(16, 2))
    conversion: Mapped[Decimal] = mapped_column(Numeric(11, 8))
    collection_lag_days: Mapped[int] = mapped_column(Integer)
    loan_lag_days: Mapped[int] = mapped_column(Integer)
    milestone_delay_days: Mapped[int] = mapped_column(Integer)
    cost_multiplier: Mapped[Decimal] = mapped_column(Numeric(14, 8))
    payable_shift_days: Mapped[int] = mapped_column(Integer)
    financing: Mapped[Decimal] = mapped_column(Numeric(16, 2))
    currency: Mapped[str] = mapped_column(String(3))
    created_by: Mapped[uuid.UUID | None] = _user()


class ForecastJob(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A requested recalculation. Requests with the same inputs share one queued job."""

    __tablename__ = "forecast_jobs"
    __table_args__ = (
        _project_fk("forecast_jobs"),
        CheckConstraint(f"status IN ({_sql(JOB_STATES)})", name="status"),
        CheckConstraint("progress BETWEEN 0 AND 100", name="progress"),
        Index("ix_forecast_jobs_project", "project_id", "created_at", "id"),
        # Several people asking for the same forecast while one waits get the one job.
        Index(
            "uq_forecast_jobs_coalesce",
            "project_id",
            "coalesce_key",
            unique=True,
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    coalesce_key: Mapped[str] = mapped_column(String(64))
    scenario_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    scenario_version: Mapped[int] = mapped_column(Integer)
    params: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(10), server_default="queued", default="queued")
    progress: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)
    result_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    requested_by: Mapped[uuid.UUID | None] = _user()
    # why it was asked for (manual, automatic, recalculation) and the snapshot it follows from
    trigger: Mapped[str] = mapped_column(String(14), server_default="manual", default="manual")
    parent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    sequence: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    # Retry handling: a failed job waits until ``next_attempt_at`` and is given up after the limit;
    # ``locked_at`` shows a worker has it (a worker that died leaves it stale and it is recovered).
    attempts: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CashflowForecast(UUIDPrimaryKeyMixin, Base):
    """One computed forecast: periods, totals and what each source looked like when it was made."""

    __tablename__ = "cashflow_forecasts"
    __table_args__ = (
        _project_fk("cashflow_forecasts"),
        ForeignKeyConstraint(
            ["scenario_id", "project_id", "organization_id"],
            [
                "forecast_scenarios.id",
                "forecast_scenarios.project_id",
                "forecast_scenarios.organization_id",
            ],
            name="fk_cashflow_forecasts_scenario_id_forecast_scenarios",
        ),
        UniqueConstraint("id", "organization_id", name="uq_cashflow_forecasts_id_org"),
        UniqueConstraint(
            "id", "project_id", "organization_id", name="uq_cashflow_forecasts_id_project"
        ),
        CheckConstraint(f"grain IN ({_sql(GRAINS)})", name="grain"),
        CheckConstraint("date_from < date_to", name="range"),
        Index("ix_cashflow_forecasts_project", "project_id", "computed_at", "id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    scenario_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    scenario_version: Mapped[int] = mapped_column(Integer)
    as_of: Mapped[date] = mapped_column(Date)
    date_from: Mapped[date] = mapped_column(Date)
    date_to: Mapped[date] = mapped_column(Date)
    grain: Mapped[str] = mapped_column(String(10))
    currency: Mapped[str] = mapped_column(String(3))
    reserve: Mapped[Decimal] = mapped_column(Numeric(16, 2))
    opening_source_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    sales_plan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    job_sequence: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    source_status: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    periods: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    totals: Mapped[dict[str, Any]] = mapped_column(JSONB)
    exceptions: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    summary: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_by: Mapped[uuid.UUID | None] = _user()


class ForecastEntry(UUIDPrimaryKeyMixin, Base):
    """A planned or actual movement of cash, linked to the record it comes from. ``obligation_id``
    is the one economic obligation: an invoice, its letter and its milestone are one entry."""

    __tablename__ = "forecast_entries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["forecast_id", "project_id", "organization_id"],
            [
                "cashflow_forecasts.id",
                "cashflow_forecasts.project_id",
                "cashflow_forecasts.organization_id",
            ],
            ondelete="CASCADE",
            name="fk_forecast_entries_forecast_id_cashflow_forecasts",
        ),
        CheckConstraint("direction IN ('in', 'out')", name="direction"),
        CheckConstraint(
            "category IS NULL OR category IN ('planned', 'committed', 'certified', 'approved',"
            " 'scheduled', 'actual', 'overdue')",
            name="category",
        ),
        CheckConstraint(
            "basis IN ('actual', 'expected', 'unscheduled', 'outside_range')", name="basis"
        ),
        CheckConstraint("amount >= 0 AND remaining >= 0", name="amounts"),
        Index("ix_forecast_entries_forecast", "forecast_id", "expected_on", "id"),
        Index("ix_forecast_entries_source", "forecast_id", "source_type", "source_id"),
        UniqueConstraint(
            "forecast_id", "obligation_id", "stage", "basis", name="uq_forecast_entries_line"
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    forecast_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    obligation_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_type: Mapped[str] = mapped_column(String(60))
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_version: Mapped[int] = mapped_column(Integer, server_default="1")
    stage: Mapped[str] = mapped_column(String(20))
    direction: Mapped[str] = mapped_column(String(3))
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    currency: Mapped[str] = mapped_column(String(3))
    contract_due_on: Mapped[date | None] = mapped_column(Date)
    expected_on: Mapped[date | None] = mapped_column(Date)
    actual_on: Mapped[date | None] = mapped_column(Date)
    remaining: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    category: Mapped[str | None] = mapped_column(String(12))
    booking_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    tower_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    replaces_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    explanation: Mapped[str] = mapped_column(String(2000))
    basis: Mapped[str] = mapped_column(String(15))
    cohort: Mapped[date | None] = mapped_column(Date)


class ForecastSettings(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """What the forecast cannot read from another module: how long after a contractor bill's period
    it is paid (none recorded means unpaid bills stay undated) and the share of cash held back."""

    __tablename__ = "forecast_settings"
    __table_args__ = (
        _project_fk("forecast_settings"),
        UniqueConstraint("project_id", name="uq_forecast_settings_project_id"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint(
            "contractor_payment_days IS NULL OR contractor_payment_days BETWEEN 0 AND 365",
            name="contractor_payment_days",
        ),
        CheckConstraint(
            "restricted_cash_percent BETWEEN 0 AND 100", name="restricted_cash_percent"
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    contractor_payment_days: Mapped[int | None] = mapped_column(Integer)
    restricted_cash_percent: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), server_default="0", default=Decimal(0)
    )
    updated_by: Mapped[uuid.UUID | None] = _user()


class ForecastVersion(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """How one forecast snapshot was made, kept beside it and never changed: the calculation
    engine's version, the cutoff, the scenario, a fingerprint and the versions of the records it
    read, the assumptions, why it was made and the snapshot it follows from. A snapshot with no
    row here was made before versions were kept; it is reported as unknown, never guessed."""

    __tablename__ = "forecast_versions"
    __table_args__ = (
        _project_fk("forecast_versions"),
        CheckConstraint("kind IN ('planning', 'collections')", name="kind"),
        CheckConstraint("trigger IN ('manual', 'automatic', 'recalculation')", name="trigger"),
        UniqueConstraint("kind", "forecast_id", name="uq_forecast_versions_snapshot"),
        Index("ix_forecast_versions_parent", "parent_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(String(12))
    forecast_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    engine_version: Mapped[str] = mapped_column(String(40))
    calculated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    as_of: Mapped[date] = mapped_column(Date)
    pinned: Mapped[bool] = mapped_column(Boolean)
    scenario_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    source_fingerprint: Mapped[str] = mapped_column(String(64))
    source_versions: Mapped[dict[str, Any]] = mapped_column(JSONB)
    assumptions: Mapped[dict[str, Any]] = mapped_column(JSONB)
    trigger: Mapped[str] = mapped_column(String(14))
    parent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
