"""allow site managers to submit leave requests for themselves

Revision ID: 0072
Revises: 0071
Create Date: 2026-12-09 15:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0072"
down_revision: str | None = "0071"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute(
        "INSERT INTO module_role_permissions (role_id, permission) "
        "SELECT id, 'hrms:leave_own' FROM module_roles "
        "WHERE module_id = 'hrms' AND key = 'site_manager' "
        "ON CONFLICT DO NOTHING"
    )
    op.execute(
        "UPDATE module_roles SET description = "
        "'Records daily labour attendance, submits muster rolls, and requests own leave.' "
        "WHERE module_id = 'hrms' AND key = 'site_manager'"
    )
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute(
        "DELETE FROM module_role_permissions p USING module_roles r "
        "WHERE p.role_id = r.id AND r.module_id = 'hrms' AND r.key = 'site_manager' "
        "AND p.permission = 'hrms:leave_own'"
    )
    op.execute(
        "UPDATE module_roles SET description = "
        "'Records daily labour attendance, adds workers, submits muster rolls.' "
        "WHERE module_id = 'hrms' AND key = 'site_manager'"
    )
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
