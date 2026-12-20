"""Approval workflows: what is approved, by which roles, in which order, and every request and
decision. Every table carries ``organization_id`` and ``project_id`` and links to its project by a
composite foreign key; links to a workflow or to a team role are composite too, so a row can never
point into another organization. Row level security backs the service's filters. A decision is
never changed or removed: ``approval_actions`` only ever gets new rows.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.modules.workflows import choices as c


def _in(column: str, choice: type[StrEnum]) -> str:
    return f"{column} IN ({c.values(choice)})"


def _project_fk(table: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["project_id", "organization_id"],
        ["projects.id", "projects.organization_id"],
        name=f"fk_{table}_project_id_projects",
        ondelete="CASCADE",
    )


def _role_fk(table: str, column: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        [column, "organization_id"],
        ["team_roles.id", "team_roles.organization_id"],
        name=f"fk_{table}_{column}_team_roles",
    )


class _Row(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __abstract__ = True

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)


class ApprovalWorkflow(_Row):
    """How one kind of request is approved in a project (at most one workflow per kind)."""

    __tablename__ = "approval_workflows"
    __table_args__ = (
        _project_fk("approval_workflows"),
        _role_fk("approval_workflows", "escalation_role_id"),
        UniqueConstraint("project_id", "number", name="uq_approval_workflows_project_id_number"),
        UniqueConstraint(
            "project_id", "subject_type", name="uq_approval_workflows_project_subject_type"
        ),
        UniqueConstraint("id", "organization_id", name="uq_approval_workflows_id_organization_id"),
        CheckConstraint(_in("subject_type", c.SubjectType), name="subject_type"),
        CheckConstraint(_in("status", c.WorkflowStatus), name="status"),
        CheckConstraint("sla_hours BETWEEN 1 AND 720", name="sla_hours"),
    )

    number: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(120))
    subject_type: Mapped[str] = mapped_column(String(30))
    source_module: Mapped[str | None] = mapped_column(String(60))
    trigger_event: Mapped[str | None] = mapped_column(String(160))
    sla_hours: Mapped[int] = mapped_column(Integer, server_default="48")
    return_for_correction: Mapped[bool] = mapped_column(Boolean, server_default="true")
    required_attachments: Mapped[str | None] = mapped_column(String(300))
    conditions: Mapped[str | None] = mapped_column(Text)
    escalation_role_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(20))


class ApprovalLevel(_Row):
    """One step of a workflow: the role that approves it, and who steps in when it is overdue."""

    __tablename__ = "approval_levels"
    __table_args__ = (
        _project_fk("approval_levels"),
        ForeignKeyConstraint(
            ["workflow_id", "organization_id"],
            ["approval_workflows.id", "approval_workflows.organization_id"],
            name="fk_approval_levels_workflow_id_approval_workflows",
            ondelete="CASCADE",
        ),
        _role_fk("approval_levels", "approver_role_id"),
        _role_fk("approval_levels", "alternate_role_id"),
        ForeignKeyConstraint(
            ["alternate_employee_id", "organization_id"],
            ["employees.id", "employees.organization_id"],
            name="fk_approval_levels_alternate_employee_id_employees",
        ),
        UniqueConstraint("workflow_id", "level_order", name="uq_approval_levels_workflow_order"),
        CheckConstraint("level_order BETWEEN 1 AND 20", name="level_order"),
        CheckConstraint(
            "escalation_hours IS NULL OR escalation_hours BETWEEN 1 AND 720",
            name="escalation_hours",
        ),
        CheckConstraint(
            "alternate_role_id IS NULL OR alternate_role_id <> approver_role_id", name="alternate"
        ),
        CheckConstraint(
            "alternate_role_id IS NULL OR alternate_employee_id IS NULL", name="alternate_one"
        ),
    )

    workflow_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    level_order: Mapped[int] = mapped_column(SmallInteger)
    name: Mapped[str] = mapped_column(String(80))
    approver_role_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    alternate_role_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    alternate_employee_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    condition: Mapped[str | None] = mapped_column(String(200))
    escalation_hours: Mapped[int | None] = mapped_column(Integer)
    comment_required: Mapped[bool] = mapped_column(Boolean, server_default="false")


class ApprovalRequest(_Row):
    """Something put forward for approval, and where it stands."""

    __tablename__ = "approval_requests"
    __table_args__ = (
        _project_fk("approval_requests"),
        ForeignKeyConstraint(
            ["workflow_id", "organization_id"],
            ["approval_workflows.id", "approval_workflows.organization_id"],
            name="fk_approval_requests_workflow_id_approval_workflows",
        ),
        UniqueConstraint("project_id", "number", name="uq_approval_requests_project_id_number"),
        UniqueConstraint("id", "organization_id", name="uq_approval_requests_id_organization_id"),
        CheckConstraint(_in("subject_type", c.SubjectType), name="subject_type"),
        CheckConstraint(_in("status", c.RequestStatus), name="status"),
    )

    number: Mapped[int] = mapped_column(Integer)
    workflow_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    subject_type: Mapped[str] = mapped_column(String(30))
    reference: Mapped[str] = mapped_column(String(160))
    note: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20))
    current_level: Mapped[int | None] = mapped_column(SmallInteger)
    submitted_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    submitted_by_name: Mapped[str] = mapped_column(String(120))
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    escalated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ApprovalAction(UUIDPrimaryKeyMixin, Base):
    """One step in a request's history. Append only: there is no way to change or remove one."""

    __tablename__ = "approval_actions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["request_id", "organization_id"],
            ["approval_requests.id", "approval_requests.organization_id"],
            name="fk_approval_actions_request_id_approval_requests",
            ondelete="CASCADE",
        ),
        CheckConstraint(_in("kind", c.ActionKind), name="kind"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    request_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    kind: Mapped[str] = mapped_column(String(20))
    level_order: Mapped[int | None] = mapped_column(SmallInteger)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    actor_name: Mapped[str] = mapped_column(String(120))
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
