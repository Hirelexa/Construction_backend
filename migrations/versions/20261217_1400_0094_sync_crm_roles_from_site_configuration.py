"""make roles created or edited in Site configuration work in the CRM

The Roles & permissions page saves the organization role. The CRM sidebar and the Module access
screen read copies of it: a CRM module role and a project role in every project, of the same name.
The backend now creates those copies when a role is created and keeps them in step when it is
edited (``AdminService.create_role`` and ``_sync_crm_module_role``), but roles made or changed
before that, or while an older backend was running, have no copy or a stale one. Such a role holds
a permission in Site configuration and the person still does not see the screen, and a role with
no copy cannot be given to anyone in Module access.

This repairs them once, in this order:
1. creates the missing CRM module role and project roles for every custom role that holds a CRM
   permission (organizations with the CRM module active only);
2. copies the CRM permissions of each organization role to the same-named CRM module role and
   project roles.

It only adds: access is never removed, and what someone set on the Module access screen is kept.
Administrator is skipped (its copy always has everything), as are the HRMS and organization
administration keys and roles that hold no CRM permission, such as Member. It can be run again
without changing anything, and there is nothing to undo on the way down, because the rows it added
cannot be told apart from ones granted by hand.

Revision ID: 0094
Revises: 0093
Create Date: 2026-12-17 14:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0094"
down_revision: str | None = "0093"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = (
    "organization_modules",
    "projects",
    "role_permissions",
    "roles",
    "module_role_permissions",
    "module_roles",
    "project_role_permissions",
    "project_roles",
)

# "Custom role that holds a CRM permission" (everything except HRMS and organization administration)
# is spelled out in both statements below, so the SQL stays a literal.
CREATE_MODULE_ROLES = (
    "INSERT INTO module_roles (organization_id, module_id, name, description) "
    "SELECT r.organization_id, 'crm', r.name, r.description FROM roles r "
    "JOIN organization_modules om ON om.organization_id = r.organization_id "
    "AND om.module_id = 'crm' AND om.status = 'active' "
    "WHERE r.is_system IS NOT TRUE AND r.name <> 'Administrator' "
    "AND EXISTS (SELECT 1 FROM role_permissions rp WHERE rp.role_id = r.id "
    "AND rp.permission NOT LIKE 'hrms:%' "
    "AND rp.permission NOT IN ('users:invite', 'users:manage', 'roles:manage', 'audit:view')) "
    "AND NOT EXISTS (SELECT 1 FROM module_roles mr "
    "WHERE mr.organization_id = r.organization_id AND mr.module_id = 'crm' AND mr.name = r.name)"
)

CREATE_PROJECT_ROLES = (
    "INSERT INTO project_roles (organization_id, project_id, name, description) "
    "SELECT r.organization_id, p.id, r.name, r.description FROM roles r "
    "JOIN organization_modules om ON om.organization_id = r.organization_id "
    "AND om.module_id = 'crm' AND om.status = 'active' "
    "JOIN projects p ON p.organization_id = r.organization_id "
    "WHERE r.is_system IS NOT TRUE AND r.name <> 'Administrator' "
    "AND EXISTS (SELECT 1 FROM role_permissions rp WHERE rp.role_id = r.id "
    "AND rp.permission NOT LIKE 'hrms:%' "
    "AND rp.permission NOT IN ('users:invite', 'users:manage', 'roles:manage', 'audit:view')) "
    "AND NOT EXISTS (SELECT 1 FROM project_roles pr "
    "WHERE pr.project_id = p.id AND pr.name = r.name)"
)

COPY_TO_MODULE_ROLES = (
    "INSERT INTO module_role_permissions (role_id, permission) "
    "SELECT DISTINCT mr.id, rp.permission FROM module_roles mr "
    "JOIN roles r ON r.organization_id = mr.organization_id AND r.name = mr.name "
    "JOIN role_permissions rp ON rp.role_id = r.id "
    "WHERE mr.module_id = 'crm' AND r.is_system IS NOT TRUE "
    "AND rp.permission NOT LIKE 'hrms:%' "
    "AND rp.permission NOT IN ('users:invite', 'users:manage', 'roles:manage', 'audit:view') "
    "ON CONFLICT DO NOTHING"
)

COPY_TO_PROJECT_ROLES = (
    "INSERT INTO project_role_permissions (role_id, permission) "
    "SELECT DISTINCT pr.id, rp.permission FROM project_roles pr "
    "JOIN roles r ON r.organization_id = pr.organization_id AND r.name = pr.name "
    "JOIN role_permissions rp ON rp.role_id = r.id "
    "WHERE r.is_system IS NOT TRUE "
    "AND rp.permission NOT LIKE 'hrms:%' "
    "AND rp.permission NOT IN ('users:invite', 'users:manage', 'roles:manage', 'audit:view') "
    "ON CONFLICT DO NOTHING"
)


def _rls(force: bool) -> None:
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} {'' if force else 'NO '}FORCE ROW LEVEL SECURITY")


def upgrade() -> None:
    _rls(False)
    op.execute("SET LOCAL row_security = off")
    op.execute(CREATE_MODULE_ROLES)
    op.execute(CREATE_PROJECT_ROLES)
    op.execute(COPY_TO_MODULE_ROLES)
    op.execute(COPY_TO_PROJECT_ROLES)
    _rls(True)


def downgrade() -> None:
    """Nothing to undo: see the note at the top."""
