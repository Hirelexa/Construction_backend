"""default HRMS roles for every organization that has HRMS

Revision ID: 0058
Revises: 0057
Create Date: 2026-12-08 13:30:00

Data only. Adds the six default HRMS module roles (``key`` set, ``is_default`` true) and their
permissions to every organization where ``hrms`` is active. It does not touch any
``module_memberships`` row: moving people to the new roles is a reviewed step (decision D3). The
permission lists are literals on purpose; they match ``app/modules/auth/hrms_roles.py`` today and
do not change if that file changes later. Running it again adds nothing.
"""

# ruff: noqa: S608  (SQL text: constants only; nothing here comes from a request)

from collections.abc import Sequence

from alembic import op

revision: str = "0058"
down_revision: str | None = "0057"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EXISTING = (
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
)
ROLES: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    (
        "hr_manager",
        "HR Manager",
        "Runs people, contract labour, verification, wages and billing checks.",
        (
            *EXISTING,
            "worker_verify",
            "allocation_manage",
            "attendance_audit",
            "overtime_verify",
            "correction_approve",
            "muster_view",
            "muster_verify",
            "muster_lock",
            "wage_view",
            "wage_rate_view",
            "wage_manage",
            "invoice_verify_records",
            "payment_track",
            "payment_coordinate",
            "sensitive_view",
            "sensitive_reveal",
        ),
    ),
    (
        "payroll_officer",
        "Payroll Officer",
        "Payroll, wages and contractor payments.",
        (
            "view",
            "payroll",
            "labour",
            "muster_view",
            "wage_view",
            "wage_rate_view",
            "wage_manage",
            "invoice_verify_records",
            "payment_coordinate",
            "sensitive_view",
            "sensitive_reveal",
        ),
    ),
    (
        "site_manager",
        "Site Manager",
        "Records daily labour attendance and submits muster rolls for assigned sites.",
        (
            "worker_initiate",
            "allocation_manage",
            "attendance_record",
            "attendance_bulk",
            "overtime_approve",
            "correction_initiate",
            "muster_generate",
            "muster_view",
            "invoice_verify_manpower",
        ),
    ),
    (
        "site_supervisor",
        "Site Supervisor",
        "Records attendance for a site delegated by a Site Manager.",
        ("attendance_record", "attendance_bulk", "correction_initiate", "muster_view"),
    ),
    (
        "contractor",
        "Contractor",
        "A labour contractor: own workers, muster rolls, invoices and payments.",
        (
            "worker_submit",
            "correction_dispute",
            "muster_view",
            "wage_view",
            "invoice_submit",
            "payment_track",
        ),
    ),
    (
        "employee",
        "Employee",
        "Employee self service.",
        ("attendance_view_own",),
    ),
)


def _q(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def upgrade() -> None:
    # Data seeding must bypass forced tenant policies on both source and destination tables.
    for table in ("organization_modules", "module_roles", "module_role_permissions"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    for key, name, description, actions in ROLES:
        op.execute(
            "INSERT INTO module_roles "
            "(organization_id, module_id, name, description, key, is_default) "
            f"SELECT m.organization_id, 'hrms', {_q(name)}, {_q(description)}, {_q(key)}, true "
            "FROM organization_modules m "
            "WHERE m.module_id = 'hrms' AND m.status = 'active' AND NOT EXISTS ("
            "  SELECT 1 FROM module_roles r WHERE r.organization_id = m.organization_id "
            f"  AND r.module_id = 'hrms' AND (r.key = {_q(key)} OR r.name = {_q(name)}))"
        )
        values = ", ".join(f"({_q('hrms:' + a)})" for a in actions)
        op.execute(
            "INSERT INTO module_role_permissions (role_id, permission) "
            f"SELECT r.id, p.permission FROM module_roles r CROSS JOIN (VALUES {values}) "
            f"AS p(permission) WHERE r.module_id = 'hrms' AND r.key = {_q(key)} "
            "ON CONFLICT DO NOTHING"
        )
    for table in ("organization_modules", "module_roles", "module_role_permissions"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    """Removes the default roles; memberships on them fall back to no role (ON DELETE SET NULL)."""
    op.execute("ALTER TABLE module_roles NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    keys = ", ".join(_q(k) for k, *_ in ROLES)
    op.execute(
        f"DELETE FROM module_roles WHERE module_id = 'hrms' AND is_default AND key IN ({keys})"
    )
    op.execute("ALTER TABLE module_roles FORCE ROW LEVEL SECURITY")
