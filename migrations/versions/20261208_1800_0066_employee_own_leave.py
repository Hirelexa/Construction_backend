"""the Employee role can ask for its own leave

Revision ID: 0066
Revises: 0065
Create Date: 2026-12-08 18:00:00.000000

Data only. A new HRMS permission, ``hrms:leave_own``, lets someone request leave for themselves
and see the leave types without being able to list every employee. Every built-in Employee role
gets it. Running it again changes nothing.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0066"
down_revision: str | None = "0065"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Row level security must not hide roles from this data step.
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute(
        "INSERT INTO module_role_permissions (role_id, permission) "
        "SELECT id, 'hrms:leave_own' FROM module_roles "
        "WHERE module_id = 'hrms' AND key = 'employee' "
        "ON CONFLICT DO NOTHING"
    )
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute("DELETE FROM module_role_permissions WHERE permission = 'hrms:leave_own'")
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
