"""project team

team_roles (the roles a project needs filled), team_members (an employee holding a role, the HRMS
keeps the employee record) and team_responsibilities (the responsibility matrix, each cell a role).
Every table links to its project by a composite foreign key, every link between them is composite
too so a row can never point into another organization, and row level security isolates by
organization, like the other project tables.

Revision ID: 0107
Revises: 0106
Create Date: 2026-12-19 15:00:00.000000
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0107"
down_revision: str | None = "0106"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("team_roles", "team_members", "team_responsibilities")


def _base(table: str, *, numbered: bool) -> list[Any]:
    columns: list[Any] = []
    if numbered:
        columns.append(sa.Column("number", sa.Integer(), nullable=False))
    columns += [
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f(f"fk_{table}_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name=f"fk_{table}_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{table}")),
    ]
    return columns


def upgrade() -> None:
    op.create_table(
        "team_roles",
        sa.Column("name", sa.String(length=60), nullable=False),
        sa.Column("department", sa.String(length=60), nullable=True),
        sa.Column("required", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("description", sa.String(length=300), nullable=True),
        *_base("team_roles", numbered=False),
        sa.UniqueConstraint("project_id", "name", name="uq_team_roles_project_id_name"),
        sa.UniqueConstraint("id", "organization_id", name="uq_team_roles_id_organization_id"),
    )

    op.create_table(
        "team_members",
        sa.Column("role_id", sa.Uuid(), nullable=False),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("allocation_percent", sa.Numeric(precision=5, scale=2), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=True),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("reports_to_id", sa.Uuid(), nullable=True),
        sa.Column("access_scope", sa.String(length=120), nullable=True),
        sa.Column("responsibilities", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        *_base("team_members", numbered=True),
        sa.CheckConstraint(
            "allocation_percent > 0 AND allocation_percent <= 100",
            name=op.f("ck_team_members_allocation"),
        ),
        sa.CheckConstraint(
            "end_date IS NULL OR start_date IS NULL OR end_date >= start_date",
            name=op.f("ck_team_members_dates"),
        ),
        sa.CheckConstraint(
            "reports_to_id IS NULL OR reports_to_id <> id", name=op.f("ck_team_members_reports_to")
        ),
        sa.CheckConstraint("status IN ('active', 'inactive')", name=op.f("ck_team_members_status")),
        sa.ForeignKeyConstraint(
            ["role_id", "organization_id"],
            ["team_roles.id", "team_roles.organization_id"],
            name="fk_team_members_role_id_team_roles",
        ),
        sa.ForeignKeyConstraint(
            ["employee_id", "organization_id"],
            ["employees.id", "employees.organization_id"],
            name="fk_team_members_employee_id_employees",
        ),
        sa.ForeignKeyConstraint(
            ["reports_to_id", "organization_id"],
            ["team_members.id", "team_members.organization_id"],
            name="fk_team_members_reports_to_id_team_members",
        ),
        sa.UniqueConstraint("project_id", "number", name="uq_team_members_project_id_number"),
        sa.UniqueConstraint(
            "project_id", "employee_id", "role_id", name="uq_team_members_project_employee_role"
        ),
        sa.UniqueConstraint("id", "organization_id", name="uq_team_members_id_organization_id"),
    )

    op.create_table(
        "team_responsibilities",
        sa.Column("process", sa.String(length=160), nullable=False),
        sa.Column("area", sa.String(length=120), nullable=True),
        sa.Column("responsible_id", sa.Uuid(), nullable=False),
        sa.Column("accountable_id", sa.Uuid(), nullable=False),
        sa.Column("consulted_id", sa.Uuid(), nullable=True),
        sa.Column("informed_id", sa.Uuid(), nullable=True),
        sa.Column("delegation_rules", sa.Text(), nullable=True),
        *_base("team_responsibilities", numbered=True),
        *(
            sa.ForeignKeyConstraint(
                [column, "organization_id"],
                ["team_roles.id", "team_roles.organization_id"],
                name=f"fk_team_responsibilities_{column}_team_roles",
            )
            for column in ("responsible_id", "accountable_id", "consulted_id", "informed_id")
        ),
        sa.UniqueConstraint(
            "project_id", "number", name="uq_team_responsibilities_project_id_number"
        ),
        sa.UniqueConstraint(
            "project_id", "process", name="uq_team_responsibilities_project_process"
        ),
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
        op.drop_table(table)
