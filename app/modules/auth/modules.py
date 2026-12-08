"""Default module roles and their permissions.

The role catalog is code so the permission sets stay reviewable and migrations can seed them
without changing existing memberships.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class ModuleRoleDef:
    key: str
    name: str
    description: str
    permissions: frozenset[str]


HRMS_DEFAULT_ROLES: tuple[ModuleRoleDef, ...] = (
    ModuleRoleDef(
        key="hr_manager",
        name="HR Manager",
        description="Manages HRMS workforce, attendance, muster, wages, and contractor records.",
        permissions=frozenset(
            {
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
            }
        ),
    ),
    ModuleRoleDef(
        key="payroll_officer",
        name="Payroll Officer",
        description="Manages wage calculations, payroll records, and payment coordination.",
        permissions=frozenset(
            {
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
            }
        ),
    ),
    ModuleRoleDef(
        key="site_manager",
        name="Site Manager",
        description="Records site attendance and submits muster rolls for assigned sites.",
        permissions=frozenset(
            {
                "hrms:worker_initiate",
                "hrms:allocation_manage",
                "hrms:attendance_record",
                "hrms:attendance_bulk",
                "hrms:overtime_approve",
                "hrms:correction_initiate",
                "hrms:muster_generate",
                "hrms:muster_view",
                "hrms:invoice_verify_manpower",
            }
        ),
    ),
    ModuleRoleDef(
        key="site_supervisor",
        name="Site Supervisor",
        description="Records attendance and raises corrections within delegated site scope.",
        permissions=frozenset(
            {
                "hrms:attendance_record",
                "hrms:attendance_bulk",
                "hrms:correction_initiate",
                "hrms:muster_view",
            }
        ),
    ),
    ModuleRoleDef(
        key="contractor",
        name="Contractor",
        description="Submits worker details, invoices, and disputes for their own workforce.",
        permissions=frozenset(
            {
                "hrms:worker_submit",
                "hrms:correction_dispute",
                "hrms:muster_view",
                "hrms:wage_view",
                "hrms:invoice_submit",
                "hrms:payment_track",
            }
        ),
    ),
    ModuleRoleDef(
        key="employee",
        name="Employee",
        description="Views own attendance and uses employee self-service.",
        permissions=frozenset({"hrms:attendance_view_own"}),
    ),
)
