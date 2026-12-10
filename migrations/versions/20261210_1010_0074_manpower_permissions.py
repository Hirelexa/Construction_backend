"""give the HRMS roles the manpower planning and request permissions

HR Manager: hrms:manpower_plan and hrms:manpower_request. Site Manager: hrms:manpower_request.

Revision ID: 0074
Revises: 0073
Create Date: 2026-12-10 10:10:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0074"
down_revision: str | None = "0073"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GRANT = (
    "INSERT INTO module_role_permissions (role_id, permission) "
    "SELECT r.id, g.permission FROM module_roles r "
    "JOIN (VALUES ('hr_manager', 'hrms:manpower_plan'), ('hr_manager', 'hrms:manpower_request'), "
    "('site_manager', 'hrms:manpower_request')) AS g(role_key, permission) ON r.key = g.role_key "
    "WHERE r.module_id = 'hrms' "
    "ON CONFLICT DO NOTHING"
)


def _rls(force: bool) -> None:
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} {'' if force else 'NO '}FORCE ROW LEVEL SECURITY")


def upgrade() -> None:
    _rls(False)
    op.execute("SET LOCAL row_security = off")
    op.execute(GRANT)
    _rls(True)


def downgrade() -> None:
    _rls(False)
    op.execute("SET LOCAL row_security = off")
    # Custom roles may have been given the keys too; the catalogue no longer has them.
    op.execute(
        "DELETE FROM module_role_permissions "
        "WHERE permission IN ('hrms:manpower_plan', 'hrms:manpower_request')"
    )
    _rls(True)
