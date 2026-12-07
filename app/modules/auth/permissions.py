"""The permission catalogue and the default roles every organization starts with.

The catalogue is code, not data (docs/AUTH_REQUIREMENTS.md section 6): an unknown key is rejected,
so a typo can never silently grant nothing or everything. The 24 module keys mirror the frontend's
site configuration (``module.action`` there, ``module:action`` here). The partners keys are new
(docs/PARTNERS_REQUIREMENTS.md section 7): the frontend has no Partners screens yet. The last four
are the administration permissions, held by organization admins.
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
        "payroll",
        # Approving a pay run and marking it paid; preparing it is "payroll".
        "payroll_approve",
        # Writing appraisals (manager review, completion); separate from salaries.
        "performance",
        # Access limited to the people who report to the caller (employees.manager_id). Someone
        # with "view" acts company-wide; someone with only "team" acts on their own team.
        "team",
    ),
}
_ADMIN_PERMISSIONS = ("users:invite", "users:manage", "roles:manage", "audit:view")

MODULE_PERMISSIONS: frozenset[str] = frozenset(
    f"{module}:{action}" for module, actions in _MODULE_ACTIONS.items() for action in actions
)
ADMIN_PERMISSIONS: frozenset[str] = frozenset(_ADMIN_PERMISSIONS)
ALL_PERMISSIONS: frozenset[str] = MODULE_PERMISSIONS | ADMIN_PERMISSIONS

ADMINISTRATOR = "Administrator"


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


MEMBER = "Member"

# Organization roles only say whether someone administers the organization. What they can do in
# a module comes from their pre-defined module role (app/modules/auth/catalogue.py).
DEFAULT_ROLES: tuple[DefaultRole, ...] = (
    DefaultRole(
        name=ADMINISTRATOR,
        description="Organization admin: invites users, assigns module roles, sees the audit log.",
        permissions=frozenset(),
        is_system=True,
    ),
    DefaultRole(
        name=MEMBER,
        description="Uses the modules their module roles allow.",
        permissions=frozenset(),
    ),
)
