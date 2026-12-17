"""narrow the Viewer role to the dashboard and reports

Viewer used to hold every read permission, so a person who only needed to look at the numbers also
saw leads, owners' details, finance, partners and HR. It is now the dashboard and reports only
(``app/modules/auth/permissions.py``); an organization that wants a Viewer to see more adds it on
the Roles & permissions page.

This brings the Viewer roles organizations already have in line: the organization role, the CRM
module role and the project roles named Viewer lose the read permissions the old default gave them
(everything but the dashboard and reports) and get the dashboard and reports if they lacked them.
Anything else on the role (a permission an admin added) is kept, and roles with other names are
not touched, so a custom role built from Viewer keeps what it has. There is nothing to undo on the
way down, because the old permissions cannot be told apart from ones an admin chose.

Revision ID: 0095
Revises: 0094
Create Date: 2026-12-17 15:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0095"
down_revision: str | None = "0094"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KEEP = ("dashboard:view", "reports:view")

# The read permissions of the old default Viewer, less the two it keeps. A snapshot on purpose:
# a migration must not change meaning when the catalogue does.
DROP = (
    "commhub:view",
    "finance:view",
    "hrms:view",
    "inventory:view",
    "marketing:view",
    "milestones:view",
    "owners:view",
    "partners:view",
    "postsales:view",
    "presales:view",
    "sales:view",
)

TABLES = (
    "roles",
    "role_permissions",
    "module_roles",
    "module_role_permissions",
    "project_roles",
    "project_role_permissions",
)

REMOVE = (
    sa.text(
        "DELETE FROM role_permissions p USING roles r WHERE p.role_id = r.id "
        "AND r.name = 'Viewer' AND r.is_system IS NOT TRUE AND p.permission = :permission"
    ),
    sa.text(
        "DELETE FROM module_role_permissions p USING module_roles r WHERE p.role_id = r.id "
        "AND r.name = 'Viewer' AND r.module_id = 'crm' AND p.permission = :permission"
    ),
    sa.text(
        "DELETE FROM project_role_permissions p USING project_roles r WHERE p.role_id = r.id "
        "AND r.name = 'Viewer' AND p.permission = :permission"
    ),
)

ADD = (
    sa.text(
        "INSERT INTO role_permissions (role_id, permission) "
        "SELECT r.id, :permission FROM roles r "
        "WHERE r.name = 'Viewer' AND r.is_system IS NOT TRUE ON CONFLICT DO NOTHING"
    ),
    sa.text(
        "INSERT INTO module_role_permissions (role_id, permission) "
        "SELECT r.id, :permission FROM module_roles r "
        "WHERE r.name = 'Viewer' AND r.module_id = 'crm' ON CONFLICT DO NOTHING"
    ),
    sa.text(
        "INSERT INTO project_role_permissions (role_id, permission) "
        "SELECT r.id, :permission FROM project_roles r "
        "WHERE r.name = 'Viewer' ON CONFLICT DO NOTHING"
    ),
)


def _rls(force: bool) -> None:
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} {'' if force else 'NO '}FORCE ROW LEVEL SECURITY")


def upgrade() -> None:
    _rls(False)
    op.execute("SET LOCAL row_security = off")
    bind = op.get_bind()
    for permission in DROP:
        for statement in REMOVE:
            bind.execute(statement, {"permission": permission})
    for permission in KEEP:
        for statement in ADD:
            bind.execute(statement, {"permission": permission})
    _rls(True)


def downgrade() -> None:
    """Nothing to undo: see the note at the top."""
