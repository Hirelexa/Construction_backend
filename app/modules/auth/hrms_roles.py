"""The default HRMS module roles (docs/HRMS_PORTAL_STORIES.md section 3.3).

These are module roles, kept separate from the organization roles in ``permissions.DEFAULT_ROLES``.
The ``key`` is a stable code that survives renaming the role. The permission lists are literals on
purpose: migration 0058 copies them, so a later change here does not rewrite history.

The Site Manager, Contractor and Employee roles deliberately do not hold
``hrms:view``, which lists every employee's personal data. Their screens use the new verbs.
"""

from dataclasses import dataclass

_EXISTING = frozenset(
    f"hrms:{a}"
    for a in (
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
)


def _p(*actions: str) -> frozenset[str]:
    return frozenset(f"hrms:{a}" for a in actions)


@dataclass(frozen=True)
class HrmsRole:
    key: str
    name: str
    description: str
    permissions: frozenset[str]


HRMS_DEFAULT_ROLES: tuple[HrmsRole, ...] = (
    HrmsRole(
        key="hr_manager",
        name="HR Manager",
        description="Runs people, contract labour, verification, wages and billing checks.",
        permissions=_EXISTING
        | _p(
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
            "progress_record",
            "access_manage",
            "team_leave_approve",
            "timesheet_own",
            "timesheet_approve",
            "safety_site",
            "appraisal_own",
            "manpower_request",
            "manpower_plan",
            "clearance_manage",
        ),
    ),
    HrmsRole(
        key="site_manager",
        name="Site Manager",
        description=(
            "Records daily labour attendance, submits muster rolls, approves site team leave "
            "and timesheets, manages site safety, keeps workers safety-cleared, "
            "and requests own leave."
        ),
        permissions=_p(
            "worker_initiate",
            "allocation_manage",
            "attendance_record",
            "attendance_bulk",
            "leave_own",
            "team_leave_approve",
            "timesheet_approve",
            "safety_site",
            "overtime_approve",
            "correction_initiate",
            "muster_generate",
            "muster_view",
            "invoice_verify_manpower",
            "manpower_request",
            "progress_record",
            "handover_manage",
            "clearance_manage",
        ),
    ),
    HrmsRole(
        key="contractor",
        name="Contractor",
        description="A labour contractor: own workers, muster rolls, invoices and payments.",
        permissions=_p(
            "worker_submit",
            "correction_dispute",
            "muster_view",
            "wage_view",
            "invoice_submit",
            "payment_track",
        ),
    ),
    HrmsRole(
        key="employee",
        name="Employee",
        description="Employee self service.",
        permissions=_p("attendance_view_own", "leave_own", "timesheet_own", "appraisal_own"),
    ),
)

HRMS_ROLE_KEYS: tuple[str, ...] = tuple(r.key for r in HRMS_DEFAULT_ROLES)
