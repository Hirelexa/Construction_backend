"""HRMS module head, a no-access organization role, and HRMS shows only HRMS roles

Revision ID: 0064
Revises: 0063
Create Date: 2026-12-08 16:00:00.000000

Data only. For every organization:

* the HR Manager and the Administrator HRMS roles get ``hrms:access_manage`` (the module head can
  invite people into HRMS and give them HRMS roles); the Administrator HRMS role is brought up to
  every HRMS permission;
* the generic CRM copies in HRMS (Accounts, Sales executive, Project manager, Viewer) are removed
  when nobody holds them; people holding the HRMS "Project manager" move to HR Manager, which
  holds every permission that role had (decision D3); a generic role someone still holds stays;
* the organization role ``Member`` (no permissions) is added, for people invited into one module.

The permission lists are literals on purpose. Running it again changes nothing.
"""

# ruff: noqa: S608  (SQL text: constants only; nothing here comes from a request)

from collections.abc import Sequence

from alembic import op

revision: str = "0064"
down_revision: str | None = "0063"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

HRMS_ACTIONS = (
    "view",
    "manage",
    "recruit",
    "attendance",
    "biometrics",
    "labour",
    "safety",
    "shifts",
    "leave",
    "payroll",
    "worker_initiate",
    "worker_submit",
    "worker_verify",
    "allocation_manage",
    "attendance_record",
    "attendance_bulk",
    "attendance_audit",
    "attendance_view_own",
    "overtime_approve",
    "overtime_verify",
    "correction_initiate",
    "correction_dispute",
    "correction_approve",
    "muster_generate",
    "muster_view",
    "muster_verify",
    "muster_lock",
    "wage_view",
    "wage_rate_view",
    "wage_manage",
    "invoice_submit",
    "invoice_verify_manpower",
    "invoice_verify_records",
    "payment_track",
    "payment_coordinate",
    "sensitive_view",
    "sensitive_reveal",
    "access_manage",
)
GENERIC = "('Accounts', 'Sales executive', 'Project manager', 'Viewer')"
MEMBER_DESCRIPTION = (
    "No organization-wide access. For people invited into a single module such as HRMS: "
    "they see only what their module role allows."
)


def upgrade() -> None:
    # Row level security must not hide organizations or roles from this data step.
    for table in (
        "organizations",
        "roles",
        "users",
        "invitations",
        "module_roles",
        "module_role_permissions",
        "module_memberships",
    ):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute(
        "INSERT INTO module_role_permissions (role_id, permission) "
        "SELECT r.id, 'hrms:access_manage' FROM module_roles r "
        "WHERE r.module_id = 'hrms' AND r.key = 'hr_manager' ON CONFLICT DO NOTHING"
    )
    values = ", ".join(f"('hrms:{a}')" for a in HRMS_ACTIONS)
    op.execute(
        "INSERT INTO module_role_permissions (role_id, permission) "
        f"SELECT r.id, p.permission FROM module_roles r CROSS JOIN (VALUES {values}) "
        "AS p(permission) WHERE r.module_id = 'hrms' AND r.key IS NULL "
        "AND r.name = 'Administrator' ON CONFLICT DO NOTHING"
    )
    op.execute(
        "UPDATE module_memberships m SET role_id = hr.id "
        "FROM module_roles pm, module_roles hr "
        "WHERE m.role_id = pm.id AND pm.module_id = 'hrms' AND pm.key IS NULL "
        "AND pm.name = 'Project manager' AND hr.organization_id = pm.organization_id "
        "AND hr.module_id = 'hrms' AND hr.key = 'hr_manager'"
    )
    op.execute(
        "UPDATE invitations i SET module_role_id = hr.id "
        "FROM module_roles pm, module_roles hr "
        "WHERE i.module_role_id = pm.id AND pm.module_id = 'hrms' AND pm.key IS NULL "
        "AND pm.name = 'Project manager' AND hr.organization_id = pm.organization_id "
        "AND hr.module_id = 'hrms' AND hr.key = 'hr_manager'"
    )
    # A used or revoked invitation only remembers which role it offered; open ones keep their role.
    op.execute(
        "UPDATE invitations i SET module_role_id = NULL FROM module_roles r "
        "WHERE i.module_role_id = r.id AND r.module_id = 'hrms' AND r.key IS NULL "
        f"AND r.name IN {GENERIC} AND (i.accepted_at IS NOT NULL OR i.revoked_at IS NOT NULL)"
    )
    op.execute(
        "DELETE FROM module_roles r WHERE r.module_id = 'hrms' AND r.key IS NULL "
        f"AND r.name IN {GENERIC} AND NOT EXISTS ("
        "  SELECT 1 FROM module_memberships m WHERE m.role_id = r.id) AND NOT EXISTS ("
        "  SELECT 1 FROM invitations i WHERE i.module_role_id = r.id)"
    )
    op.execute(
        "INSERT INTO roles (organization_id, name, description, is_system) "
        f"SELECT o.id, 'Member', '{MEMBER_DESCRIPTION}', false FROM organizations o "
        "WHERE NOT EXISTS ("
        "  SELECT 1 FROM roles r WHERE r.organization_id = o.id AND r.name = 'Member')"
    )
    for table in (
        "organizations",
        "roles",
        "users",
        "invitations",
        "module_roles",
        "module_role_permissions",
        "module_memberships",
    ):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    """Removes the head permission and the Member role (when nobody holds it). The generic roles
    that were removed are not brought back."""
    for table in ("module_role_permissions", "module_roles", "roles", "users"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute("DELETE FROM module_role_permissions WHERE permission = 'hrms:access_manage'")
    op.execute(
        "DELETE FROM roles r WHERE r.name = 'Member' AND NOT EXISTS ("
        "  SELECT 1 FROM users u WHERE u.role_id = r.id)"
    )
    for table in ("module_role_permissions", "module_roles", "roles", "users"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
