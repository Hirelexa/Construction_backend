"""Daily physical progress logs and site shift handovers."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

HANDOVER_STATUSES = ("submitted", "acknowledged")
NIL_UUID = "00000000-0000-0000-0000-000000000000"


def _sql_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)


def _child_fk(
    table: str, column: str, parent: str, *, ondelete: str = "CASCADE", name: str | None = None
) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        [column, "organization_id"],
        [f"{parent}.id", f"{parent}.organization_id"],
        ondelete=ondelete,
        name=name or f"fk_{table}_{column}_{parent}",
    )


class DailyProgressLog(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Physical work progress recorded against a construction activity on a work site."""

    __tablename__ = "daily_progress_logs"
    __table_args__ = (
        CheckConstraint("planned_qty >= 0", name="planned_qty"),
        CheckConstraint("completed_qty >= 0", name="completed_qty"),
        CheckConstraint("labour_hours_snapshot >= 0", name="labour_hours"),
        UniqueConstraint("id", "organization_id", name="uq_daily_progress_logs_id_org"),
        _child_fk("daily_progress_logs", "project_id", "projects"),
        _child_fk("daily_progress_logs", "work_site_id", "work_sites", ondelete="RESTRICT"),
        _child_fk("daily_progress_logs", "location_id", "site_locations", ondelete="RESTRICT"),
        _child_fk(
            "daily_progress_logs",
            "activity_id",
            "construction_activities",
            ondelete="RESTRICT",
            name="fk_daily_progress_logs_activity",
        ),
        Index("ix_daily_progress_logs_org_date", "organization_id", "work_date"),
        Index("ix_daily_progress_logs_project_activity", "project_id", "activity_id", "work_date"),
        Index(
            "uq_daily_progress_logs_entry",
            "organization_id",
            "work_site_id",
            "activity_id",
            text(f"coalesce(location_id, '{NIL_UUID}'::uuid)"),
            "work_date",
            unique=True,
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    work_site_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    location_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    activity_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    work_date: Mapped[date] = mapped_column(Date)
    planned_qty: Mapped[Decimal] = mapped_column(
        Numeric(12, 3), default=Decimal("0.000"), server_default=text("0")
    )
    completed_qty: Mapped[Decimal] = mapped_column(
        Numeric(12, 3), default=Decimal("0.000"), server_default=text("0")
    )
    uom: Mapped[str] = mapped_column(String(20), default="unit", server_default="unit")
    labour_hours_snapshot: Mapped[Decimal] = mapped_column(
        Numeric(9, 2), default=Decimal("0.00"), server_default=text("0")
    )
    delay_reason: Mapped[str | None] = mapped_column(String(300))
    notes: Mapped[str | None] = mapped_column(String(500))
    photo_keys: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    recorded_by: Mapped[uuid.UUID] = mapped_column(Uuid)


class SiteHandover(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """End-of-shift site handover submitted by outgoing supervisor and acknowledged by incoming."""

    __tablename__ = "site_handovers"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(HANDOVER_STATUSES)})", name="status"),
        CheckConstraint(
            "incoming_account_id IS NULL OR incoming_account_id <> outgoing_account_id",
            name="different_supervisors",
        ),
        UniqueConstraint("id", "organization_id", name="uq_site_handovers_id_org"),
        _child_fk("site_handovers", "project_id", "projects"),
        _child_fk("site_handovers", "work_site_id", "work_sites", ondelete="RESTRICT"),
        _child_fk("site_handovers", "shift_id", "hrms_shifts", ondelete="RESTRICT"),
        Index("ix_site_handovers_org_date", "organization_id", "handover_date"),
        Index("ix_site_handovers_site_status", "work_site_id", "status"),
        Index(
            "uq_site_handovers_site_shift_date",
            "organization_id",
            "work_site_id",
            "shift_id",
            "handover_date",
            unique=True,
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    work_site_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    shift_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    handover_date: Mapped[date] = mapped_column(Date)
    outgoing_account_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    incoming_account_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    active_activities_summary: Mapped[str] = mapped_column(Text)
    manpower_summary: Mapped[str | None] = mapped_column(Text)
    open_issues: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="submitted", server_default="submitted")
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    acknowledgement_note: Mapped[str | None] = mapped_column(String(300))
