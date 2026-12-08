"""an employee, and a position, may belong to several projects

Revision ID: 0055
Revises: 0054
Create Date: 2026-12-05 14:00:00

``employees.project_id`` and ``positions.project_id`` held one project. They become two link
tables, ``employee_projects`` and ``position_projects``. Like every HRMS table they carry
``organization_id``, link to their parents with composite foreign keys, and have row level
security. Existing assignments are copied over before the old columns are dropped.
"""

# ruff: noqa: S608  (SQL text: constants only; nothing here comes from a request)

from collections.abc import Sequence

from alembic import op

revision: str = "0055"
down_revision: str | None = "0054"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (link table, parent table, parent column, the old column's constraint on the parent)
LINKS = (
    ("employee_projects", "employees", "employee_id", "fk_employees_project_id_projects"),
    ("position_projects", "positions", "position_id", "fk_positions_project_id_projects"),
)


def upgrade() -> None:
    for table, parent, column, _ in LINKS:
        op.execute(f"""
            CREATE TABLE IF NOT EXISTS {table} (
              organization_id uuid NOT NULL,
              {column} uuid NOT NULL,
              project_id uuid NOT NULL,
              created_at timestamptz NOT NULL DEFAULT now(),
              CONSTRAINT pk_{table} PRIMARY KEY ({column}, project_id),
              CONSTRAINT fk_{table}_organization_id_organizations
                FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
              CONSTRAINT fk_{table}_{column}_{parent}
                FOREIGN KEY ({column}, organization_id) REFERENCES {parent} (id, organization_id)
                ON DELETE CASCADE,
              CONSTRAINT fk_{table}_project_id_projects
                FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            )""")
        op.execute(
            f"CREATE INDEX IF NOT EXISTS ix_{table}_organization_id ON {table} (organization_id)"
        )
        op.execute(f"CREATE INDEX IF NOT EXISTS ix_{table}_project_id ON {table} (project_id)")

    # Migrations run as the table owner. Temporarily let that owner bypass FORCE RLS for the
    # cross-tenant backfill, then restore FORCE before the migration commits.
    for _, parent, _, _ in LINKS:
        op.execute(f"ALTER TABLE {parent} NO FORCE ROW LEVEL SECURITY")

    for table, parent, column, _ in LINKS:
        op.execute(
            f"INSERT INTO {table} (organization_id, {column}, project_id) "
            f"SELECT organization_id, id, project_id FROM {parent} WHERE project_id IS NOT NULL "
            "ON CONFLICT DO NOTHING"
        )

    for _, parent, _, _ in LINKS:
        op.execute(f"ALTER TABLE {parent} FORCE ROW LEVEL SECURITY")

    for table, parent, _, old_fk in LINKS:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"DO $$ BEGIN "
            f"CREATE POLICY {table}_tenant ON {table} "
            "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id()); "
            "EXCEPTION WHEN duplicate_object THEN NULL; END $$"
        )
        op.execute(f"ALTER TABLE {parent} DROP CONSTRAINT IF EXISTS {old_fk}")
        op.execute(f"ALTER TABLE {parent} DROP COLUMN IF EXISTS project_id")


def downgrade() -> None:
    """Each employee and position keeps its first project (by name); the others are lost."""
    for _, parent, _, _ in LINKS:
        op.execute(f"ALTER TABLE {parent} NO FORCE ROW LEVEL SECURITY")

    for table, parent, column, old_fk in LINKS:
        op.execute(f"ALTER TABLE {parent} ADD COLUMN project_id uuid")
        op.execute(
            f"UPDATE {parent} x SET project_id = ("
            f"SELECT l.project_id FROM {table} l JOIN projects p "
            "ON p.id = l.project_id AND p.organization_id = l.organization_id "
            f"WHERE l.{column} = x.id AND l.organization_id = x.organization_id "
            "ORDER BY lower(p.name), p.id LIMIT 1)"
        )
        op.execute(
            f"ALTER TABLE {parent} ADD CONSTRAINT {old_fk} "
            "FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)"
        )

    for _, parent, _, _ in LINKS:
        op.execute(f"ALTER TABLE {parent} FORCE ROW LEVEL SECURITY")

    for table, _, _, _ in LINKS:
        op.execute(f"DROP POLICY {table}_tenant ON {table}")
        op.execute(f"DROP TABLE {table}")
