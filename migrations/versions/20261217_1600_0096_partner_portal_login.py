"""link a partner to the login that uses the partner portal

``partners.portal_user_id`` names the person who signs in as this partner. The portal API finds
the partner from the signed-in person, never from anything the browser sends, so a partner can
only ever read their own leads, bookings and commission. One login per partner and one partner per
login (a partial unique index).

The Channel Partner role used to hold ``partners:view`` and ``sales:view``, which read every
partner and every lead. It now holds only ``partners:portal``. This moves the Channel Partner roles
organizations already have (organization role, CRM module role, project roles) the same way: the
three old default permissions go, ``partners:portal`` comes. Anything else on the role is kept.
There is nothing to undo on the way down for the roles, because the old permissions cannot be told
apart from ones an admin chose.

Revision ID: 0096
Revises: 0095
Create Date: 2026-12-17 16:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0096"
down_revision: str | None = "0095"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_DEFAULT = ("dashboard:view", "partners:view", "sales:view")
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
        "AND r.name = 'Channel Partner' AND r.is_system IS NOT TRUE AND p.permission = :permission"
    ),
    sa.text(
        "DELETE FROM module_role_permissions p USING module_roles r WHERE p.role_id = r.id "
        "AND r.name = 'Channel Partner' AND r.module_id = 'crm' AND p.permission = :permission"
    ),
    sa.text(
        "DELETE FROM project_role_permissions p USING project_roles r WHERE p.role_id = r.id "
        "AND r.name = 'Channel Partner' AND p.permission = :permission"
    ),
)

ADD = (
    sa.text(
        "INSERT INTO role_permissions (role_id, permission) SELECT r.id, 'partners:portal' "
        "FROM roles r WHERE r.name = 'Channel Partner' AND r.is_system IS NOT TRUE "
        "ON CONFLICT DO NOTHING"
    ),
    sa.text(
        "INSERT INTO module_role_permissions (role_id, permission) SELECT r.id, 'partners:portal' "
        "FROM module_roles r WHERE r.name = 'Channel Partner' AND r.module_id = 'crm' "
        "ON CONFLICT DO NOTHING"
    ),
    sa.text(
        "INSERT INTO project_role_permissions (role_id, permission) SELECT r.id, 'partners:portal' "
        "FROM project_roles r WHERE r.name = 'Channel Partner' ON CONFLICT DO NOTHING"
    ),
)


def _rls(force: bool) -> None:
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} {'' if force else 'NO '}FORCE ROW LEVEL SECURITY")


def upgrade() -> None:
    op.add_column("partners", sa.Column("portal_user_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_partners_portal_user_id_users",
        "partners",
        "users",
        ["portal_user_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "uq_partners_portal_user",
        "partners",
        ["organization_id", "portal_user_id"],
        unique=True,
        postgresql_where=sa.text("portal_user_id IS NOT NULL"),
    )

    _rls(False)
    op.execute("SET LOCAL row_security = off")
    bind = op.get_bind()
    for permission in OLD_DEFAULT:
        for statement in REMOVE:
            bind.execute(statement, {"permission": permission})
    for statement in ADD:
        bind.execute(statement)
    _rls(True)


def downgrade() -> None:
    op.drop_index("uq_partners_portal_user", table_name="partners")
    op.drop_constraint("fk_partners_portal_user_id_users", "partners", type_="foreignkey")
    op.drop_column("partners", "portal_user_id")
