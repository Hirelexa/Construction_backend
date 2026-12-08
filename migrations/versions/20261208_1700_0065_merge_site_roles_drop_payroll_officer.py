"""one Site Manager role, and no built-in Payroll Officer

Revision ID: 0065
Revises: 0064
Create Date: 2026-12-08 17:00:00.000000

Data only. HR Manager now handles payroll alone, and the Site Supervisor is folded into the Site
Manager (its permissions are a subset of the Site Manager's), so for every organization:

* people and open invitations on Site Supervisor move to Site Manager, then Site Supervisor goes;
* Payroll Officer is deleted when nobody holds it. If someone still does, it stays as a custom role
  (``key`` cleared, not built in) with the same permissions, so nobody gains or loses access; the
  HR Manager can delete it once the people are moved.

Running it again changes nothing.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0065"
down_revision: str | None = "0064"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SITE_MANAGER_DESCRIPTION = "Records daily labour attendance, adds workers, submits muster rolls."


def upgrade() -> None:
    # Row level security must not hide roles or memberships from this data step.
    for table in ("module_memberships", "invitations", "module_roles"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    for table, column in (("module_memberships", "role_id"), ("invitations", "module_role_id")):
        op.execute(
            f"UPDATE {table} t SET {column} = sm.id "  # noqa: S608  (constants only)
            "FROM module_roles sup, module_roles sm "
            f"WHERE t.{column} = sup.id AND sup.module_id = 'hrms' AND sup.key = 'site_supervisor' "
            "AND sm.organization_id = sup.organization_id AND sm.module_id = 'hrms' "
            "AND sm.key = 'site_manager'"
        )
    op.execute(
        "UPDATE module_roles SET description = "  # noqa: S608
        f"'{SITE_MANAGER_DESCRIPTION}' WHERE module_id = 'hrms' AND key = 'site_manager'"
    )
    # Used or revoked invitations only remember which role they offered.
    op.execute(
        "UPDATE invitations i SET module_role_id = NULL FROM module_roles r "
        "WHERE i.module_role_id = r.id AND r.module_id = 'hrms' "
        "AND r.key IN ('site_supervisor', 'payroll_officer') "
        "AND (i.accepted_at IS NOT NULL OR i.revoked_at IS NOT NULL)"
    )
    op.execute(
        "DELETE FROM module_roles r WHERE r.module_id = 'hrms' AND r.key = 'site_supervisor' "
        "AND NOT EXISTS (SELECT 1 FROM module_memberships m WHERE m.role_id = r.id) "
        "AND NOT EXISTS (SELECT 1 FROM invitations i WHERE i.module_role_id = r.id)"
    )
    op.execute(
        "DELETE FROM module_roles r WHERE r.module_id = 'hrms' AND r.key = 'payroll_officer' "
        "AND NOT EXISTS (SELECT 1 FROM module_memberships m WHERE m.role_id = r.id) "
        "AND NOT EXISTS (SELECT 1 FROM invitations i WHERE i.module_role_id = r.id)"
    )
    op.execute(
        "UPDATE module_roles SET key = NULL, is_default = false "
        "WHERE module_id = 'hrms' AND key = 'payroll_officer'"
    )
    for table in ("module_memberships", "invitations", "module_roles"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    """Nothing to undo: the removed roles and the moves are not brought back."""
