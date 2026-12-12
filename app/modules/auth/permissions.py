"""The permission catalogue and the default roles every organization starts with.

The catalogue is code, not data (docs/AUTH_REQUIREMENTS.md section 6): an unknown key is rejected,
so a typo can never silently grant nothing or everything. The 24 module keys mirror the frontend's
site configuration (``module.action`` there, ``module:action`` here). The partners keys are new
(docs/PARTNERS_REQUIREMENTS.md section 7): the frontend has no Partners screens yet. The last four
are the administration permissions, held only by Administrator unless an admin grants them.
"""

from dataclasses import dataclass

# module -> actions. Keep in step with the frontend's MODULES in src/modules/admin/config.ts.
_MODULE_ACTIONS: dict[str, tuple[str, ...]] = {
    "dashboard": ("view",),
    "marketing": ("view", "spend", "campaign", "connect"),
    "sales": (
        "view",
        "view_all",
        "edit",
        "convert",
        "book",
        "delete",
        "assign",
        "import",
        "export",
        "sources",
        "manage_bookings",
    ),
    "inventory": ("view", "open", "hold", "book", "manage"),
    "finance": (
        "view",
        "invoice",
        "payments",
        "expenses",
        "manage",
        "reconcile",
        "close_period",
    ),
    "owners": (
        "view",
        "view_extended",
        "edit",
        "verify_kyc",
        "reveal_pan",
        "contracts",
        "manage_templates",
        "notify",
    ),
    "partners": (
        "view",
        "manage",
        "approve",
        "commission_approve",
        "commission_pay",
        "reveal_bank",
    ),
    "hrms": (
        "view",
        "manage",
        "recruit",
        "attendance",
        "biometrics",
        "labour",
        "safety",
        "shifts",
        "leave",
        "team_leave_approve",
        "timesheet_own",
        "timesheet_approve",
        "safety_site",
        "appraisal_own",
        "payroll",
        # Contract labour, daily attendance and billing (docs/HRMS_SCHEMA_AND_STORIES.md section 6).
        "worker_initiate",
        "worker_submit",
        "worker_verify",
        "allocation_manage",
        # Manpower planning, requisitions and worker transfers (spec 5.6, SITE-006/007).
        "manpower_request",
        "manpower_plan",
        "attendance_record",
        "attendance_bulk",
        "attendance_audit",
        "attendance_view_own",
        "leave_own",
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
        "progress_record",
        "handover_manage",
        # Safety clearances, QR gate passes and zone safety checklists (spec 5.7, 5.14).
        "clearance_manage",
        # The module head: invites people into HRMS and gives them HRMS roles.
        "access_manage",
    ),
}
# Paying partners and seeing their bank details stay with the Administrator unless granted.
_PARTNER_FINANCE = frozenset(
    {"partners:commission_approve", "partners:commission_pay", "partners:reveal_bank"}
)
_ADMIN_PERMISSIONS = ("users:invite", "users:manage", "roles:manage", "audit:view")

MODULE_PERMISSIONS: frozenset[str] = frozenset(
    f"{module}:{action}" for module, actions in _MODULE_ACTIONS.items() for action in actions
)
ADMIN_PERMISSIONS: frozenset[str] = frozenset(_ADMIN_PERMISSIONS)
ALL_PERMISSIONS: frozenset[str] = MODULE_PERMISSIONS | ADMIN_PERMISSIONS

ADMINISTRATOR = "Administrator"
MEMBER = "Member"


def is_valid_permission(key: str) -> bool:
    return key in ALL_PERMISSIONS


def unknown_permissions(keys: set[str] | frozenset[str]) -> set[str]:
    return set(keys) - ALL_PERMISSIONS


@dataclass(frozen=True)
class DefaultRole:
    name: str
    description: str
    permissions: frozenset[str]
    is_system: bool = False


def _views(keys: frozenset[str]) -> frozenset[str]:
    return frozenset(k for k in keys if k.endswith(":view"))


DEFAULT_ROLES: tuple[DefaultRole, ...] = (
    DefaultRole(
        name=ADMINISTRATOR,
        description="Full access. Manages roles and site configuration.",
        # Always resolves to every permission in code (including ones added later), so it has no
        # rows in role_permissions.
        permissions=frozenset(),
        is_system=True,
    ),
    DefaultRole(
        name="Project manager",
        description="Runs a project end to end, without bank reconciliation.",
        permissions=MODULE_PERMISSIONS
        - {"finance:reconcile", "finance:close_period", "sales:delete"}
        - _PARTNER_FINANCE,
    ),
    DefaultRole(
        name="Sales executive",
        description="Works leads and bookings. Cannot see extended owner data.",
        # Without view_all, a sales executive sees only the leads they own or created.
        permissions=frozenset(
            {"sales:view", "sales:edit", "sales:convert", "sales:book"}
            | {
                "dashboard:view",
                "inventory:view",
                "inventory:hold",
                "inventory:book",
                "owners:view",
                "owners:edit",
            }
        ),
    ),
    DefaultRole(
        name="Accounts",
        description="Invoices, payments and reconciliation.",
        permissions=frozenset(k for k in MODULE_PERMISSIONS if k.startswith("finance:"))
        | {"dashboard:view", "owners:view"},
    ),
    DefaultRole(
        name=MEMBER,
        description=(
            "No organization-wide access. For people invited into a single module such as HRMS: "
            "they see only what their module role allows."
        ),
        permissions=frozenset(),
    ),
    DefaultRole(
        name="Viewer",
        description="Read-only access to every module.",
        permissions=_views(MODULE_PERMISSIONS),
    ),
)
