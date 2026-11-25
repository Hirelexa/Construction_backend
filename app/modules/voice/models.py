"""Tenant-scoped records for Sarvam outbound calls."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

CALL_STATUSES = ("queued", "ringing", "completed", "failed", "unknown")
CALL_OUTCOMES = ("connected", "no_answer", "busy", "failed")
LEAD_DISPOSITIONS = (
    "hot_lead",
    "warm_lead",
    "cold_lead",
    "not_interested",
    "callback_requested",
    "wrong_person",
    "dnc",
)


class VoiceCall(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "voice_calls"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'ringing', 'completed', 'failed', 'unknown')", name="status"
        ),
        CheckConstraint(
            "outcome IS NULL OR outcome IN ('connected', 'no_answer', 'busy', 'failed')",
            name="outcome",
        ),
        CheckConstraint(
            "disposition IS NULL OR disposition IN "
            "('hot_lead', 'warm_lead', 'cold_lead', 'not_interested', "
            "'callback_requested', 'wrong_person', 'dnc')",
            name="disposition",
        ),
        CheckConstraint("duration_seconds IS NULL OR duration_seconds >= 0", name="duration"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_voice_calls_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["lead_id", "project_id", "organization_id"],
            ["leads.id", "leads.project_id", "leads.organization_id"],
            ondelete="CASCADE",
            name="fk_voice_calls_lead_id_leads",
        ),
        ForeignKeyConstraint(
            ["initiated_by"],
            ["users.id"],
            ondelete="SET NULL",
            name="fk_voice_calls_initiated_by_users",
        ),
        Index(
            "uq_voice_calls_idempotency",
            "organization_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index(
            "uq_voice_calls_provider_attempt",
            "organization_id",
            "provider_attempt_id",
            unique=True,
            postgresql_where=text("provider_attempt_id IS NOT NULL"),
        ),
        Index(
            "uq_voice_calls_active_lead",
            "project_id",
            "lead_id",
            unique=True,
            postgresql_where=text("status IN ('queued', 'ringing', 'unknown')"),
        ),
        Index("ix_voice_calls_lead_created", "project_id", "lead_id", text("created_at DESC")),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    initiated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(12), server_default="queued", default="queued")
    outcome: Mapped[str | None] = mapped_column(String(12))
    disposition: Mapped[str | None] = mapped_column(String(24))
    provider_attempt_id: Mapped[str | None] = mapped_column(String(200))
    provider_interaction_id: Mapped[str | None] = mapped_column(String(200))
    webhook_hash: Mapped[str | None] = mapped_column(String(64))
    idempotency_key: Mapped[str | None] = mapped_column(String(100))
    request_hash: Mapped[str | None] = mapped_column(String(64))
    consent_confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    duration_seconds: Mapped[int | None] = mapped_column(Integer)
    summary: Mapped[str | None] = mapped_column(String(2000))
    transcript: Mapped[str | None] = mapped_column(Text)
    qualification: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )
    callback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    site_visit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_reason: Mapped[str | None] = mapped_column(String(300))
    webhook_processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
