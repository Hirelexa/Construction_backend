"""Readiness & Activation: what a person set for a gate (who answers for it, whether it must pass,
an attestation with its evidence) and the history of the activation. Gates themselves are not
stored: they are read from the project each time. A history entry is never changed or removed.
"""

import uuid
from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.modules.readiness import choices as c


def _in(column: str, choice: type[StrEnum]) -> str:
    return f"{column} IN ({c.values(choice)})"


def _project_fk(table: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["project_id", "organization_id"],
        ["projects.id", "projects.organization_id"],
        name=f"fk_{table}_project_id_projects",
        ondelete="CASCADE",
    )


class GateState(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """What was set for one gate of one project. A gate with no row has the defaults."""

    __tablename__ = "readiness_gate_states"
    __table_args__ = (
        _project_fk("readiness_gate_states"),
        UniqueConstraint("project_id", "gate_key", name="uq_readiness_gate_states_project_gate"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    gate_key: Mapped[str] = mapped_column(String(30))
    # A gate someone added (a manual one): it has its own title, the built-in ones do not.
    custom: Mapped[bool] = mapped_column(Boolean, server_default="false")
    title: Mapped[str | None] = mapped_column(String(160))
    verifier: Mapped[str | None] = mapped_column(String(120))
    mandatory: Mapped[bool] = mapped_column(Boolean, server_default="true")
    responsible: Mapped[str | None] = mapped_column(String(120))
    due_date: Mapped[date | None] = mapped_column(Date)
    evidence: Mapped[str | None] = mapped_column(String(300))
    notes: Mapped[str | None] = mapped_column(Text)
    attested: Mapped[bool] = mapped_column(Boolean, server_default="false")
    attested_by_name: Mapped[str | None] = mapped_column(String(120))
    attested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ActivationEvent(UUIDPrimaryKeyMixin, Base):
    """One entry of the activation history. Append only."""

    __tablename__ = "activation_events"
    __table_args__ = (
        _project_fk("activation_events"),
        CheckConstraint(_in("kind", c.EventKind), name="kind"),
        CheckConstraint(f"status IS NULL OR {_in('status', c.EventStatus)}", name="status"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(String(20))
    summary: Mapped[str] = mapped_column(String(300))
    decision: Mapped[str | None] = mapped_column(String(120))
    status: Mapped[str | None] = mapped_column(String(20))
    notes: Mapped[str | None] = mapped_column(Text)
    evidence: Mapped[str | None] = mapped_column(String(300))
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    actor_name: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
