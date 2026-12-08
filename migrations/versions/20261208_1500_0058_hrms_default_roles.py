"""seed the default HRMS module roles

Revision ID: 0058
Revises: 0057
Create Date: 2026-12-08 15:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0058"
down_revision: str | None = "0057"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ROLES: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    (
        "hr_manager",
        "HR Manager",
        "Manages HRMS workforce, attendance, muster, wages, and contractor records.",
        (
            "hrms:view",
            "hrms:manage",
            "hrms:recruit",
            "hrms:attendance",
            "hrms:biometrics",
            "hrms:labour",
            "hrms:safety",
            "hrms:shifts",
            "hrms:leave",
            "hrms:payroll",
            "hrms:worker_verify",
            "hrms:allocation_manage",
            "hrms:attendance_audit",
            "hrms:overtime_verify",
            "hrms:correction_approve",
            "hrms:muster_view",
            "hrms:muster_verify",
            "hrms:muster_lock",
            "hrms:wage_view",
            "hrms:wage_rate_view",
            "hrms:wage_manage",
            "hrms:invoice_verify_records",
            "hrms:payment_track",
            "hrms:payment_coordinate",
            "hrms:sensitive_view",
            "hrms:sensitive_reveal",
        ),
    ),
    (
        "payroll_officer",
        "Payroll Officer",
        "Manages wage calculations, payroll records, and payment coordination.",
        (
            "hrms:view",
            "hrms:labour",
            "hrms:payroll",
            "hrms:muster_view",
            "hrms:wage_view",
            "hrms:wage_rate_view",
            "hrms:wage_manage",
            "hrms:invoice_verify_records",
            "hrms:payment_coordinate",
            "hrms:sensitive_view",
            "hrms:sensitive_reveal",
        ),
    ),
    (
        "site_manager",
        "Site Manager",
        "Records site attendance and submits muster rolls for assigned sites.",
        (
            "hrms:worker_initiate",
            "hrms:allocation_manage",
            "hrms:attendance_record",
            "hrms:attendance_bulk",
            "hrms:overtime_approve",
            "hrms:correction_initiate",
            "hrms:muster_generate",
            "hrms:muster_view",
            "hrms:invoice_verify_manpower",
        ),
    ),
    (
        "site_supervisor",
        "Site Supervisor",
        "Records attendance and raises corrections within delegated site scope.",
        (
            "hrms:attendance_record",
            "hrms:attendance_bulk",
            "hrms:correction_initiate",
            "hrms:muster_view",
        ),
    ),
    (
        "contractor",
        "Contractor",
        "Submits worker details, invoices, and disputes for their own workforce.",
        (
            "hrms:worker_submit",
            "hrms:correction_dispute",
            "hrms:muster_view",
            "hrms:wage_view",
            "hrms:invoice_submit",
            "hrms:payment_track",
        ),
    ),
    (
        "employee",
        "Employee",
        "Views own attendance and uses employee self-service.",
        ("hrms:attendance_view_own",),
    ),
)


def upgrade() -> None:
    connection = op.get_bind()
    for table in ("organization_modules", "module_roles", "module_role_permissions"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")

    for key, name, description, permissions in ROLES:
        connection.execute(
            sa.text("""
                INSERT INTO module_roles
                    (id, organization_id, module_id, name, description, key, is_default)
                SELECT gen_random_uuid(), organization_id, 'hrms', :name, :description, :key, true
                FROM organization_modules
                WHERE module_id = 'hrms' AND status = 'active'
                ON CONFLICT DO NOTHING
            """),
            {"key": key, "name": name, "description": description},
        )
        connection.execute(
            sa.text("""
                INSERT INTO module_role_permissions (role_id, permission)
                SELECT roles.id, p.permission
                FROM module_roles roles
                CROSS JOIN (SELECT :permission AS permission) p
                WHERE roles.module_id = 'hrms' AND roles.key = :key
                  AND roles.organization_id IN (
                      SELECT organization_id FROM organization_modules
                      WHERE module_id = 'hrms' AND status = 'active'
                  )
                ON CONFLICT DO NOTHING
            """),
            [{"key": key, "permission": permission} for permission in permissions],
        )

    for table in ("module_role_permissions", "module_roles", "organization_modules"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    for table in ("module_memberships", "module_roles", "module_role_permissions"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")

    connection = op.get_bind()
    assigned = connection.scalar(
        sa.text("""
            SELECT EXISTS (
                SELECT 1
                FROM module_memberships memberships
                JOIN module_roles roles ON roles.id = memberships.role_id
                WHERE roles.module_id = 'hrms' AND roles.key IN :keys
            )
        """).bindparams(sa.bindparam("keys", expanding=True)),
        {"keys": [role[0] for role in ROLES]},
    )
    if assigned:
        raise RuntimeError("Cannot downgrade 0058 while an HRMS default role is assigned.")

    connection.execute(
        sa.text("""
            DELETE FROM module_role_permissions
            WHERE role_id IN (
                SELECT id FROM module_roles
                WHERE module_id = 'hrms' AND key IN :keys
            )
        """).bindparams(sa.bindparam("keys", expanding=True)),
        {"keys": [role[0] for role in ROLES]},
    )
    connection.execute(
        sa.text("DELETE FROM module_roles WHERE module_id = 'hrms' AND key IN :keys").bindparams(
            sa.bindparam("keys", expanding=True)
        ),
        {"keys": [role[0] for role in ROLES]},
    )

    for table in ("module_role_permissions", "module_roles", "module_memberships"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
