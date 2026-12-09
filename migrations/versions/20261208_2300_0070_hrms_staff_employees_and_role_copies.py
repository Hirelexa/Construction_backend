"""HRMS staff are employees, and HRMS roles made as organization roles become HRMS roles

Revision ID: 0070
Revises: 0069
Create Date: 2026-12-08 23:00:00.000000

Data only. For every organization:

* Everyone who works in HRMS for the organization (an active HRMS membership on any role but the
  Contractor role; the organization's own Administrators excepted) gets an employee record, as
  they now do when they join: the unlinked, non-exited employee with their email is linked to
  their login, otherwise a new record is made with the next employee code (EMP-0001, ...).
* An organization role that holds HRMS permissions (made in Site configuration before HRMS had
  its own roles) is copied to an HRMS custom role with the same name and those HRMS permissions,
  so it shows wherever HRMS roles are offered. Nobody is given the copy: access is unchanged
  until an administrator assigns it. A name an HRMS role already has is left alone.

Running it again changes nothing. The downgrade changes nothing either: the employee records and
role copies may be in use by then.
"""

# ruff: noqa: S608  (SQL text: constants only; nothing here comes from a request)

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0070"
down_revision: str | None = "0069"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = (
    "organizations",
    "users",
    "roles",
    "role_permissions",
    "module_roles",
    "module_role_permissions",
    "module_memberships",
    "employees",
    "employee_counters",
)

# The HRMS staff of an organization who have no employee record linked to their login yet.
STAFF_WITHOUT_RECORD = """
SELECT u.organization_id AS org, u.id AS uid, u.name, lower(trim(u.email)) AS email,
       u.created_at
  FROM users u
  JOIN roles orole ON orole.id = u.role_id
  JOIN module_memberships mm ON mm.account_id = u.account_id
   AND mm.organization_id = u.organization_id AND mm.module_id = 'hrms' AND mm.status = 'active'
  JOIN module_roles mr ON mr.id = mm.role_id
 WHERE u.status = 'active'
   AND NOT orole.is_system
   AND mr.key IS DISTINCT FROM 'contractor'
   AND NOT EXISTS (
       SELECT 1 FROM employees e WHERE e.organization_id = u.organization_id AND e.user_id = u.id)
"""


def _forced(tables: Sequence[str]) -> list[str]:
    """The tables whose row level security is forced now, so exactly those are restored."""
    bind = op.get_bind()
    return [
        t
        for t in tables
        if bind.scalar(
            sa.text("SELECT relforcerowsecurity FROM pg_class WHERE oid = to_regclass(:t)"),
            {"t": t},
        )
    ]


def upgrade() -> None:
    forced = _forced(TABLES)
    for table in forced:
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")

    # 1. Link the matching employee record (same email, not exited, not linked) where there is one.
    op.execute(
        "UPDATE employees e SET user_id = s.uid, updated_at = now() "
        "FROM ("
        "  SELECT DISTINCT ON (staff.uid) staff.uid, cand.id AS employee_id "
        f"  FROM ({STAFF_WITHOUT_RECORD}) staff "
        "  JOIN employees cand ON cand.organization_id = staff.org AND cand.user_id IS NULL "
        "   AND cand.status <> 'exited' AND lower(trim(cand.email)) = staff.email "
        "  ORDER BY staff.uid, cand.created_at, cand.id"
        ") s "
        "WHERE e.id = s.employee_id AND e.user_id IS NULL"
    )

    # 2. Everyone else gets a new record, numbered on from the organization's employee counter.
    op.execute(
        "WITH todo AS ("
        "  SELECT org, uid, name, email, "
        "         row_number() OVER (PARTITION BY org ORDER BY created_at, uid) AS n, "
        "         count(*) OVER (PARTITION BY org) AS total "
        f"  FROM ({STAFF_WITHOUT_RECORD}) staff"
        "), counters AS ("
        "  INSERT INTO employee_counters (organization_id, last_number) "
        "  SELECT org, max(total) FROM todo GROUP BY org "
        "  ON CONFLICT (organization_id) DO UPDATE "
        "  SET last_number = employee_counters.last_number + EXCLUDED.last_number "
        "  RETURNING organization_id, last_number"
        "), numbered AS ("
        "  SELECT t.*, (c.last_number - t.total + t.n)::text AS num "
        "  FROM todo t JOIN counters c ON c.organization_id = t.org"
        ") "
        "INSERT INTO employees (organization_id, employee_code, user_id, full_name, email, "
        "joined_on) "
        "SELECT org, 'EMP-' || CASE WHEN length(num) < 4 THEN lpad(num, 4, '0') ELSE num END, "
        "uid, name, email, current_date FROM numbered"
    )

    # 3. Copy organization roles holding HRMS permissions to HRMS custom roles (nobody assigned).
    op.execute(
        "INSERT INTO module_roles (organization_id, module_id, name, description) "
        "SELECT r.organization_id, 'hrms', r.name, "
        "       left('Copied from the organization role of the same name.', 300) "
        "  FROM roles r "
        " WHERE NOT r.is_system "
        "   AND EXISTS (SELECT 1 FROM role_permissions p "
        "               WHERE p.role_id = r.id AND p.permission LIKE 'hrms:%') "
        "   AND EXISTS (SELECT 1 FROM module_roles h "
        "               WHERE h.organization_id = r.organization_id AND h.module_id = 'hrms') "
        "   AND NOT EXISTS (SELECT 1 FROM module_roles h "
        "                   WHERE h.organization_id = r.organization_id "
        "                     AND h.module_id = 'hrms' AND h.name = r.name)"
    )
    op.execute(
        "INSERT INTO module_role_permissions (role_id, permission) "
        "SELECT h.id, p.permission "
        "  FROM module_roles h "
        "  JOIN roles r ON r.organization_id = h.organization_id AND r.name = h.name "
        "   AND NOT r.is_system "
        "  JOIN role_permissions p ON p.role_id = r.id AND p.permission LIKE 'hrms:%' "
        " WHERE h.module_id = 'hrms' AND h.key IS NULL AND NOT h.is_default "
        "   AND h.description = 'Copied from the organization role of the same name.' "
        "ON CONFLICT DO NOTHING"
    )

    for table in forced:
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    """Nothing to undo safely: the records and role copies may be in use."""
