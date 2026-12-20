"""approval workflows

approval_workflows (how one kind of request is approved), approval_levels (the steps, each a role
of the project team), approval_requests (what was put forward and where it stands) and
approval_actions (the append-only history of every decision). Every table links to its project by
a composite foreign key, links between them and to team roles are composite too so a row can never
point into another organization, and row level security isolates by organization.

Revision ID: 0108
Revises: 0107
Create Date: 2026-12-19 16:00:00.000000
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0108"
down_revision: str | None = "0107"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("approval_workflows", "approval_levels", "approval_requests", "approval_actions")
SUBJECTS = (
    "'project_activation', 'legal_clearance', 'area_baseline', 'design_freeze', 'budget_approval'"
)


def _stamps(*, updated: bool = True) -> list[Any]:
    columns: list[Any] = [
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        )
    ]
    if updated:
        columns.append(
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("now()"),
                nullable=False,
            )
        )
    return columns


def _scope(table: str, *, project: bool = True) -> list[Any]:
    columns: list[Any] = [
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f(f"fk_{table}_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{table}")),
    ]
    if project:
        columns += [
            sa.Column("project_id", sa.Uuid(), nullable=False),
            sa.ForeignKeyConstraint(
                ["project_id", "organization_id"],
                ["projects.id", "projects.organization_id"],
                name=f"fk_{table}_project_id_projects",
                ondelete="CASCADE",
            ),
        ]
    return columns


def _role(table: str, column: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [column, "organization_id"],
        ["team_roles.id", "team_roles.organization_id"],
        name=f"fk_{table}_{column}_team_roles",
    )


def upgrade() -> None:
    op.create_table(
        "approval_workflows",
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("subject_type", sa.String(length=30), nullable=False),
        sa.Column("source_module", sa.String(length=60), nullable=True),
        sa.Column("trigger_event", sa.String(length=160), nullable=True),
        sa.Column("sla_hours", sa.Integer(), server_default="48", nullable=False),
        sa.Column("return_for_correction", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("required_attachments", sa.String(length=300), nullable=True),
        sa.Column("conditions", sa.Text(), nullable=True),
        sa.Column("escalation_role_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        *_scope("approval_workflows"),
        *_stamps(),
        _role("approval_workflows", "escalation_role_id"),
        sa.CheckConstraint(
            f"subject_type IN ({SUBJECTS})", name=op.f("ck_approval_workflows_subject_type")
        ),
        sa.CheckConstraint(
            "status IN ('draft', 'active')", name=op.f("ck_approval_workflows_status")
        ),
        sa.CheckConstraint(
            "sla_hours BETWEEN 1 AND 720", name=op.f("ck_approval_workflows_sla_hours")
        ),
        sa.UniqueConstraint("project_id", "number", name="uq_approval_workflows_project_id_number"),
        sa.UniqueConstraint(
            "project_id", "subject_type", name="uq_approval_workflows_project_subject_type"
        ),
        sa.UniqueConstraint(
            "id", "organization_id", name="uq_approval_workflows_id_organization_id"
        ),
    )

    op.create_table(
        "approval_levels",
        sa.Column("workflow_id", sa.Uuid(), nullable=False),
        sa.Column("level_order", sa.SmallInteger(), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("approver_role_id", sa.Uuid(), nullable=False),
        sa.Column("alternate_role_id", sa.Uuid(), nullable=True),
        sa.Column("condition", sa.String(length=200), nullable=True),
        sa.Column("escalation_hours", sa.Integer(), nullable=True),
        sa.Column("comment_required", sa.Boolean(), server_default="false", nullable=False),
        *_scope("approval_levels"),
        *_stamps(),
        sa.ForeignKeyConstraint(
            ["workflow_id", "organization_id"],
            ["approval_workflows.id", "approval_workflows.organization_id"],
            name="fk_approval_levels_workflow_id_approval_workflows",
            ondelete="CASCADE",
        ),
        _role("approval_levels", "approver_role_id"),
        _role("approval_levels", "alternate_role_id"),
        sa.CheckConstraint(
            "level_order BETWEEN 1 AND 20", name=op.f("ck_approval_levels_level_order")
        ),
        sa.CheckConstraint(
            "escalation_hours IS NULL OR escalation_hours BETWEEN 1 AND 720",
            name=op.f("ck_approval_levels_escalation_hours"),
        ),
        sa.CheckConstraint(
            "alternate_role_id IS NULL OR alternate_role_id <> approver_role_id",
            name=op.f("ck_approval_levels_alternate"),
        ),
        sa.UniqueConstraint("workflow_id", "level_order", name="uq_approval_levels_workflow_order"),
    )

    op.create_table(
        "approval_requests",
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("workflow_id", sa.Uuid(), nullable=False),
        sa.Column("subject_type", sa.String(length=30), nullable=False),
        sa.Column("reference", sa.String(length=160), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("current_level", sa.SmallInteger(), nullable=True),
        sa.Column("submitted_by", sa.Uuid(), nullable=True),
        sa.Column("submitted_by_name", sa.String(length=120), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("escalated_at", sa.DateTime(timezone=True), nullable=True),
        *_scope("approval_requests"),
        *_stamps(),
        sa.ForeignKeyConstraint(
            ["workflow_id", "organization_id"],
            ["approval_workflows.id", "approval_workflows.organization_id"],
            name="fk_approval_requests_workflow_id_approval_workflows",
        ),
        sa.ForeignKeyConstraint(
            ["submitted_by"],
            ["users.id"],
            name=op.f("fk_approval_requests_submitted_by_users"),
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            f"subject_type IN ({SUBJECTS})", name=op.f("ck_approval_requests_subject_type")
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'returned', 'rejected', 'cancelled')",
            name=op.f("ck_approval_requests_status"),
        ),
        sa.UniqueConstraint("project_id", "number", name="uq_approval_requests_project_id_number"),
        sa.UniqueConstraint(
            "id", "organization_id", name="uq_approval_requests_id_organization_id"
        ),
    )

    op.create_table(
        "approval_actions",
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("level_order", sa.SmallInteger(), nullable=True),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column("actor_name", sa.String(length=120), nullable=False),
        sa.Column("comment", sa.Text(), nullable=True),
        *_scope("approval_actions", project=False),
        *_stamps(updated=False),
        sa.ForeignKeyConstraint(
            ["request_id", "organization_id"],
            ["approval_requests.id", "approval_requests.organization_id"],
            name="fk_approval_actions_request_id_approval_requests",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name=op.f("fk_approval_actions_actor_id_users"),
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "kind IN ('submitted', 'approved', 'returned', 'rejected', 'resubmitted', "
            "'cancelled', 'escalated')",
            name=op.f("ck_approval_actions_kind"),
        ),
    )
    op.create_index(
        op.f("ix_approval_actions_request_id"), "approval_actions", ["request_id"], unique=False
    )

    for table in TABLES:
        op.create_index(
            op.f(f"ix_{table}_organization_id"), table, ["organization_id"], unique=False
        )
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} "
            "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
        )


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP POLICY IF EXISTS {table}_tenant ON {table}")
        op.drop_index(op.f(f"ix_{table}_organization_id"), table_name=table)
    op.drop_index(op.f("ix_approval_actions_request_id"), table_name="approval_actions")
    for table in reversed(TABLES):
        op.drop_table(table)
