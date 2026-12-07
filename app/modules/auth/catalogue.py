"""Modules and the pre-defined roles inside each one.

Each organization has modules enabled (``organization_modules``). Inside an enabled module each user
holds at most one role (``module_memberships.role_key``). The pre-defined roles below are code, not
data: locked, the same for every company, and improved for all of them when they change here. An
organization admin may also make custom roles for a module (``custom_roles``), held under the key
``custom:<id>``; this file only knows how to read such a key, the rows live in the database.

What a user may do = the permissions of their role in every module enabled for the organization,
plus the administration permissions when they are an organization admin.
"""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass

from app.modules.auth.permissions import ADMIN_PERMISSIONS, MODULE_PERMISSIONS


@dataclass(frozen=True)
class ModuleDef:
    id: str
    label: str
    # Permission prefixes (the part before ":") that belong to this module.
    areas: tuple[str, ...]


@dataclass(frozen=True)
class RoleDef:
    key: str
    label: str
    description: str
    permissions: frozenset[str]


MODULES: tuple[ModuleDef, ...] = (
    ModuleDef(
        id="crm",
        label="CRM",
        areas=("dashboard", "marketing", "sales", "inventory", "finance", "owners", "partners"),
    ),
    ModuleDef(id="hrms", label="HRMS", areas=("hrms",)),
)
MODULE_IDS: tuple[str, ...] = tuple(m.id for m in MODULES)
_MODULE_BY_AREA = {area: m.id for m in MODULES for area in m.areas}


def module_of(permission: str) -> str | None:
    """The module a permission key belongs to; None for administration keys."""
    return _MODULE_BY_AREA.get(permission.split(":", 1)[0])


def module_permissions(module_id: str) -> list[str]:
    """Every permission key of the module, sorted: what a custom role may be made of."""
    return sorted(p for p in MODULE_PERMISSIONS if module_of(p) == module_id)


CUSTOM_PREFIX = "custom:"


def custom_role_key(role_id: uuid.UUID) -> str:
    return f"{CUSTOM_PREFIX}{role_id}"


def custom_role_id(role_key: str) -> uuid.UUID | None:
    """The custom role's id in a ``custom:<id>`` key; None for a pre-defined (or malformed) key."""
    if not role_key.startswith(CUSTOM_PREFIX):
        return None
    try:
        return uuid.UUID(role_key.removeprefix(CUSTOM_PREFIX))
    except ValueError:
        return None


def _area(*areas: str) -> frozenset[str]:
    return frozenset(p for p in MODULE_PERMISSIONS if p.split(":", 1)[0] in areas)


def _keys(*keys: str) -> frozenset[str]:
    return frozenset(keys)


_CRM = _area(*MODULES[0].areas)
_HRMS = _area("hrms")
_CRM_VIEWS = frozenset(p for p in _CRM if p.endswith(":view"))

ROLES: dict[str, tuple[RoleDef, ...]] = {
    "crm": (
        RoleDef("crm_admin", "CRM Admin", "Everything in CRM.", _CRM),
        RoleDef(
            "management",
            "Management (read-only)",
            "Directors and owners: sees every CRM screen and everyone's leads, changes nothing.",
            _CRM_VIEWS | {"sales:view_all"},
        ),
        RoleDef(
            "sales_manager",
            "Sales Manager",
            "Leads the sales team: all leads, assignment, import and export, bookings.",
            _area("sales")
            | _keys(
                "inventory:view",
                "inventory:hold",
                "inventory:book",
                "owners:view",
                "owners:edit",
                "dashboard:view",
            ),
        ),
        RoleDef(
            "sales_executive",
            "Sales Executive",
            "Works their own leads, holds and books units (with the buyers' details).",
            _keys(
                "sales:view",
                "sales:edit",
                "sales:convert",
                "sales:book",
                "inventory:view",
                "inventory:hold",
                "inventory:book",
                "owners:view",
                "owners:edit",  # a booking saves its applicants
                "dashboard:view",
            ),
        ),
        RoleDef(
            "presales",
            "Pre-sales / Telecaller",
            "First call and qualification of their own leads. Cannot book.",
            _keys("sales:view", "sales:edit"),
        ),
        RoleDef(
            "marketing_manager",
            "Marketing Manager",
            "Campaigns, channels and spend, and where leads come from.",
            _area("marketing") | _keys("sales:sources", "sales:view_all", "dashboard:view"),
        ),
        RoleDef(
            "marketing_executive",
            "Marketing Executive",
            "Runs campaigns.",
            _keys("marketing:view", "marketing:campaign"),
        ),
        RoleDef(
            "inventory_manager",
            "Inventory Manager",
            "Units, floor plans, release for sale and pricing.",
            _area("inventory") | _keys("dashboard:view"),
        ),
        RoleDef(
            "accounts_manager",
            "Accounts Manager",
            "All of finance, including reconciliation and period close.",
            _area("finance") | _keys("owners:view", "dashboard:view"),
        ),
        RoleDef(
            "accounts_executive",
            "Accounts Executive",
            "Day-to-day invoices, payments and expenses.",
            _keys(
                "finance:view",
                "finance:invoice",
                "finance:payments",
                "finance:expenses",
                "dashboard:view",
            ),
        ),
        RoleDef(
            "customer_relations",
            "Customer Relations",
            "Looks after buyers after booking: KYC, contracts, notices.",
            _keys(
                "owners:view",
                "owners:view_extended",
                "owners:edit",
                "owners:verify_kyc",
                "owners:contracts",
                "owners:notify",
                "dashboard:view",
            ),
        ),
        RoleDef(
            "partner_manager",
            "Channel Partner Manager",
            "Brokers and channel partners. Commission payouts stay with the CRM Admin.",
            _keys("partners:view", "partners:manage", "partners:approve", "sales:view"),
        ),
    ),
    "hrms": (
        RoleDef("hr_admin", "HR Admin", "Everything in HRMS.", _HRMS),
        RoleDef(
            "hr_manager",
            "HR Manager",
            "Runs HR day to day: people, hiring, leave, shifts, attendance, appraisals.",
            _keys(
                "hrms:view",
                "hrms:manage",
                "hrms:recruit",
                "hrms:leave",
                "hrms:shifts",
                "hrms:attendance",
                "hrms:performance",
            ),
        ),
        RoleDef(
            "team_lead",
            "Team Lead / Manager",
            "Their own team only: approves their reports' leave and timesheets and writes their"
            " appraisals. No salaries.",
            _keys("hrms:team", "hrms:leave", "hrms:shifts", "hrms:performance"),
        ),
        RoleDef("recruiter", "Recruiter", "Hiring.", _keys("hrms:view", "hrms:recruit")),
        RoleDef(
            "payroll_officer",
            "Payroll Officer",
            "Prepares salaries and pay runs, with the attendance they are based on. Finance"
            " approves and releases them.",
            _keys("hrms:view", "hrms:payroll", "hrms:attendance"),
        ),
        RoleDef(
            "finance",
            "Finance",
            "Approves pay runs and marks them paid; sees salaries, payslips and appraisal results"
            " for increments and bonuses. Does not prepare payroll.",
            _keys("hrms:view", "hrms:payroll_approve"),
        ),
        RoleDef(
            "site_supervisor",
            "Site Supervisor",
            "Workers at a site: attendance, biometrics, shifts, leave approval.",
            _keys("hrms:view", "hrms:attendance", "hrms:biometrics", "hrms:shifts", "hrms:leave"),
        ),
        RoleDef(
            "safety_officer",
            "Safety Officer",
            "Site safety and compliance.",
            _keys("hrms:view", "hrms:safety", "hrms:labour"),
        ),
        RoleDef(
            "labour_manager",
            "Labour Manager",
            "Contract labour and contractors.",
            _keys("hrms:view", "hrms:labour"),
        ),
        RoleDef("hr_viewer", "HR Viewer", "Read-only HRMS.", _keys("hrms:view")),
        RoleDef(
            "employee",
            "Employee (self-service)",
            "Every staff member: their own attendance, leave and record. Opens HRMS for"
            " self-service only.",
            frozenset(),
        ),
    ),
}

_ROLE_INDEX: dict[tuple[str, str], RoleDef] = {
    (module_id, role.key): role for module_id, roles in ROLES.items() for role in roles
}

# The roles a company's first admin gets in each enabled module.
ADMIN_ROLE_KEYS: dict[str, str] = {"crm": "crm_admin", "hrms": "hr_admin"}


def get_role(module_id: str, role_key: str) -> RoleDef | None:
    return _ROLE_INDEX.get((module_id, role_key))


def is_valid_role(module_id: str, role_key: str) -> bool:
    return (module_id, role_key) in _ROLE_INDEX


def role_keys_with(permission: str) -> list[tuple[str, str]]:
    """Every (module, role key) pair whose role holds ``permission``."""
    return [pair for pair, role in _ROLE_INDEX.items() if permission in role.permissions]


def resolve(
    module_roles: Mapping[str, str],
    enabled: frozenset[str],
    *,
    is_org_admin: bool,
    custom: Mapping[str, frozenset[str]] | None = None,
) -> frozenset[str]:
    """The permissions of one user: their role in each enabled module, plus admin keys.

    ``custom`` maps the ``custom:<id>`` keys the user holds to their roles' permissions; only a
    module's own keys count, whatever the row says."""
    held: set[str] = set(ADMIN_PERMISSIONS) if is_org_admin else set()
    for module_id, role_key in module_roles.items():
        if module_id not in enabled:
            continue
        role = get_role(module_id, role_key)
        if role is not None:
            held |= role.permissions
        elif custom is not None and role_key in custom:
            held |= {p for p in custom[role_key] if module_of(p) == module_id}
    return frozenset(held)


# Old organization role names, kept only so seeds, tests and the data migration can translate them.
LEGACY_ROLE_MAP: dict[str, tuple[bool, dict[str, str]]] = {
    "Administrator": (True, {"crm": "crm_admin", "hrms": "hr_admin"}),
    "Project manager": (False, {"crm": "crm_admin", "hrms": "hr_manager"}),
    "Sales executive": (False, {"crm": "sales_executive"}),
    "Accounts": (False, {"crm": "accounts_manager"}),
    "Viewer": (False, {"crm": "management", "hrms": "hr_viewer"}),
}


def _check() -> None:
    """Fail at import time on a broken catalogue, never at request time."""
    for module_id, roles in ROLES.items():
        module = next((m for m in MODULES if m.id == module_id), None)
        if module is None:
            raise ValueError(f"roles for unknown module {module_id}")
        seen: set[str] = set()
        for role in roles:
            if role.key in seen:
                raise ValueError(f"duplicate role {module_id}.{role.key}")
            seen.add(role.key)
            if bad := role.permissions - MODULE_PERMISSIONS:
                raise ValueError(f"{module_id}.{role.key}: unknown permissions {sorted(bad)}")
            if foreign := {p for p in role.permissions if module_of(p) != module_id}:
                raise ValueError(f"{module_id}.{role.key}: other module's keys {sorted(foreign)}")
    for module_id, key in ADMIN_ROLE_KEYS.items():
        if not is_valid_role(module_id, key):
            raise ValueError(f"admin role {module_id}.{key} does not exist")
    for name, (_, mapping) in LEGACY_ROLE_MAP.items():
        for module_id, key in mapping.items():
            if not is_valid_role(module_id, key):
                raise ValueError(f"legacy role {name}: {module_id}.{key} does not exist")


_check()
