"""Automation tables: "when this happens to a lead (and it matches these conditions), do that".

``automations`` holds the rule; ``automation_runs`` records each lead it handled, once per trigger
event (unique automation, lead and trigger key), so running the runner again never acts twice. Both
carry ``organization_id`` with row level security, and every parent link is a composite foreign key
that includes the project. No personal data is stored here: runs point at the lead by id.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import CITEXT, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

TRIGGER_TYPES = (
    "lead_created",
    "no_response",
    "call_attempts",
    "status_changed",
    "score_reached",
    "joined_segment",
    "site_visit_scheduled",
    "site_visit_upcoming",
    "site_visit_completed",
    "site_visit_missed",
    "booking_confirmed",
    "ai_call_completed",
)
RUN_STATUSES = ("done", "partial", "failed", "skipped", "baseline")
OUTBOX_STATUSES = ("pending", "processing", "processed", "failed")


def _sql(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=True, nullable=False
    )


class Automation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One rule of a project. Created switched off; ``activated_at`` is when it was last switched
    on (event triggers only see what happened after it). ``round_robin_next`` is where the next
    round robin assignment starts."""

    __tablename__ = "automations"
    __table_args__ = (
        CheckConstraint("char_length(name) BETWEEN 1 AND 80", name="name"),
        CheckConstraint("char_length(description) <= 500", name="description"),
        CheckConstraint(f"trigger_type IN ({_sql(TRIGGER_TYPES)})", name="trigger_type"),
        CheckConstraint(
            "jsonb_typeof(trigger_config) = 'object' "
            "AND octet_length(trigger_config::text) <= 2048",
            name="trigger_config",
        ),
        CheckConstraint(
            "conditions IS NULL OR (jsonb_typeof(conditions) = 'object' "
            "AND octet_length(conditions::text) <= 8192)",
            name="conditions",
        ),
        CheckConstraint(
            "jsonb_typeof(actions) = 'array' AND jsonb_array_length(actions) BETWEEN 1 AND 5 "
            "AND octet_length(actions::text) <= 8192",
            name="actions",
        ),
        CheckConstraint("NOT active OR activated_at IS NOT NULL", name="activated"),
        CheckConstraint("round_robin_next >= 0", name="round_robin_next"),
        UniqueConstraint("project_id", "name", name="uq_automations_project_id_name"),
        UniqueConstraint("id", "project_id", "organization_id", name="uq_automations_id_project"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_automations_project_id_projects",
        ),
        Index("ix_automations_active", "id", postgresql_where=text("active")),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(CITEXT)
    description: Mapped[str] = mapped_column(String(500), server_default="", default="")
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    trigger_type: Mapped[str] = mapped_column(String(30))
    trigger_config: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )
    # Segment rules (docs/LISTS_AND_SEGMENTS.md): "only leads who also match". None: everyone.
    conditions: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    actions: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    include_existing: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), default=False
    )
    round_robin_next: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)


class AutomationRun(UUIDPrimaryKeyMixin, Base):
    """One lead handled for one trigger event. ``baseline``: the lead already matched a state
    trigger when the automation was switched on, so it is left alone. ``outcome`` is one entry per
    action: ``{action, result (ok, skipped, failed), reason}``."""

    __tablename__ = "automation_runs"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql(RUN_STATUSES)})", name="status"),
        CheckConstraint(
            "jsonb_typeof(outcome) = 'array' AND octet_length(outcome::text) <= 8192",
            name="outcome",
        ),
        UniqueConstraint(
            "automation_id",
            "lead_id",
            "trigger_key",
            name="uq_automation_runs_automation_lead_key",
        ),
        ForeignKeyConstraint(
            ["automation_id", "project_id", "organization_id"],
            ["automations.id", "automations.project_id", "automations.organization_id"],
            ondelete="CASCADE",
            name="fk_automation_runs_automation_id_automations",
        ),
        ForeignKeyConstraint(
            ["lead_id", "project_id", "organization_id"],
            ["leads.id", "leads.project_id", "leads.organization_id"],
            ondelete="CASCADE",
            name="fk_automation_runs_lead_id_leads",
        ),
        # The history (newest first) and the 7-day count, without the baseline rows.
        Index(
            "ix_automation_runs_history",
            "automation_id",
            text("ran_at DESC"),
            text("id DESC"),
            postgresql_where=text("status <> 'baseline'"),
        ),
        Index("ix_automation_runs_lead_id", "lead_id"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    automation_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    trigger_key: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(10))
    outcome: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb"), default=list
    )
    error: Mapped[str | None] = mapped_column(String(300))
    ran_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CRMDomainEventOutbox(UUIDPrimaryKeyMixin, Base):
    """Transactional domain event outbox (T4) decoupling core CRM mutations from downstream
    Communication Hub, Finance demand, and Notification handlers."""

    __tablename__ = "crm_domain_events_outbox"
    __table_args__ = (
        CheckConstraint("char_length(event_type) BETWEEN 1 AND 64", name="event_type"),
        CheckConstraint("char_length(entity_type) BETWEEN 1 AND 40", name="entity_type"),
        CheckConstraint(f"status IN ({_sql(OUTBOX_STATUSES)})", name="status"),
        CheckConstraint("attempts >= 0", name="attempts"),
        CheckConstraint(
            "jsonb_typeof(payload) = 'object' AND octet_length(payload::text) <= 16384",
            name="payload",
        ),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_crm_domain_events_outbox_project_id_projects",
        ),
        Index(
            "ix_crm_domain_events_outbox_due",
            "status",
            "next_attempt_at",
            postgresql_where=text("status IN ('pending', 'failed')"),
        ),
        Index(
            "ix_crm_domain_events_outbox_project",
            "project_id",
            text("created_at DESC"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    event_type: Mapped[str] = mapped_column(String(64))
    entity_type: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )
    status: Mapped[str] = mapped_column(String(16), server_default="pending", default="pending")
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)
    last_error: Mapped[str | None] = mapped_column(String(500))
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
