from app.modules.auth.catalogue import LEGACY_ROLE_MAP, ROLES, get_role, module_of, resolve
from app.modules.auth.permissions import (
    ADMIN_PERMISSIONS,
    ADMINISTRATOR,
    ALL_PERMISSIONS,
    DEFAULT_ROLES,
    MODULE_PERMISSIONS,
    is_valid_permission,
    unknown_permissions,
)

# The permission keys the frontend's site configuration defines (src/modules/admin/config.ts).
# If this list and the catalogue drift apart, the admin screens and the API disagree.
FRONTEND_KEYS = {
    "dashboard:view",
    "marketing:view",
    "marketing:spend",
    "marketing:campaign",
    "marketing:connect",
    "sales:view",
    "sales:view_all",
    "sales:edit",
    "sales:convert",
    "sales:book",
    "sales:delete",
    "sales:assign",
    "sales:import",
    "sales:export",
    "sales:sources",
    "sales:manage_bookings",
    "inventory:view",
    "inventory:open",
    "inventory:hold",
    "inventory:book",
    "inventory:manage",
    "finance:view",
    "finance:invoice",
    "finance:payments",
    "finance:expenses",
    "finance:manage",
    "finance:reconcile",
    "finance:close_period",
    "owners:view",
    "owners:view_extended",
    "owners:edit",
    "owners:verify_kyc",
    "owners:reveal_pan",
    "owners:contracts",
    "owners:manage_templates",
    "owners:notify",
    "hrms:view",
    "hrms:manage",
    "hrms:recruit",
    "hrms:attendance",
    "hrms:biometrics",
}
# New in the backend first (docs/PARTNERS_REQUIREMENTS.md section 7); no frontend screens yet.
PARTNER_KEYS = {
    "partners:view",
    "partners:manage",
    "partners:approve",
    "partners:commission_approve",
    "partners:commission_pay",
    "partners:reveal_bank",
}
HRMS_KEYS = {
    "hrms:view",
    "hrms:labour",
    "hrms:safety",
    "hrms:shifts",
    "hrms:leave",
    "hrms:payroll",
    "hrms:payroll_approve",
    "hrms:performance",
    "hrms:team",
}


def test_module_permissions_match_the_frontend_catalogue() -> None:
    assert MODULE_PERMISSIONS == FRONTEND_KEYS | PARTNER_KEYS | HRMS_KEYS
    assert len(MODULE_PERMISSIONS) == 55


def test_admin_permissions_are_separate_from_module_permissions() -> None:
    assert {"users:invite", "users:manage", "roles:manage", "audit:view"} == ADMIN_PERMISSIONS
    assert not ADMIN_PERMISSIONS & MODULE_PERMISSIONS
    assert ALL_PERMISSIONS == MODULE_PERMISSIONS | ADMIN_PERMISSIONS


def test_unknown_keys_are_rejected_not_ignored() -> None:
    assert is_valid_permission("finance:payments")
    assert not is_valid_permission("finance:record")  # replaced by finance:payments
    assert not is_valid_permission("finance:payments_made")
    assert not is_valid_permission(
        "finance.payments"
    )  # the frontend's dotted form is not the API's
    assert unknown_permissions({"sales:view", "sales:typo", "root:all"}) == {
        "sales:typo",
        "root:all",
    }


def test_every_default_role_only_uses_catalogue_keys() -> None:
    for default in DEFAULT_ROLES:
        assert not unknown_permissions(default.permissions), default.name


def test_administrator_is_the_locked_system_role_with_no_stored_permissions() -> None:
    admin = next(r for r in DEFAULT_ROLES if r.name == ADMINISTRATOR)
    assert admin.is_system
    assert admin.permissions == frozenset()  # resolved to everything in code
    assert [r.name for r in DEFAULT_ROLES if r.is_system] == [ADMINISTRATOR]


def test_organization_roles_are_administrator_and_member_only() -> None:
    assert [r.name for r in DEFAULT_ROLES] == ["Administrator", "Member"]
    assert all(not r.permissions for r in DEFAULT_ROLES)


def test_every_module_role_uses_only_its_own_module_keys() -> None:
    for module_id, roles in ROLES.items():
        for r in roles:
            assert not unknown_permissions(r.permissions), r.key
            assert {module_of(p) for p in r.permissions} <= {module_id}, r.key
            assert not r.permissions & ADMIN_PERMISSIONS, r.key


def test_the_agreed_roles_exist() -> None:
    assert [r.key for r in ROLES["crm"]] == [
        "crm_admin",
        "management",
        "sales_manager",
        "sales_executive",
        "presales",
        "marketing_manager",
        "marketing_executive",
        "inventory_manager",
        "accounts_manager",
        "accounts_executive",
        "customer_relations",
        "partner_manager",
    ]
    assert [r.key for r in ROLES["hrms"]] == [
        "hr_admin",
        "hr_manager",
        "team_lead",
        "recruiter",
        "payroll_officer",
        "finance",
        "site_supervisor",
        "safety_officer",
        "labour_manager",
        "hr_viewer",
        "employee",
    ]


def test_admin_roles_hold_their_whole_module() -> None:
    crm = {p for p in MODULE_PERMISSIONS if module_of(p) == "crm"}
    assert role("crm", "crm_admin") == crm
    assert role("hrms", "hr_admin") == {p for p in MODULE_PERMISSIONS if p.startswith("hrms:")}
    assert role("hrms", "employee") == frozenset()


def test_key_role_boundaries() -> None:
    sales = role("crm", "sales_executive")
    assert {"sales:edit", "sales:book", "inventory:hold"} <= sales
    assert not {"sales:view_all", "sales:delete", "owners:view_extended"} & sales
    assert not {p for p in sales if p.startswith(("finance:", "partners:"))}
    assert "sales:book" not in role("crm", "presales")
    assert "sales:view_all" in role("crm", "management")
    assert all(p.endswith(":view") or p == "sales:view_all" for p in role("crm", "management"))
    assert not {"finance:reconcile", "finance:close_period"} & role("crm", "accounts_executive")
    assert "owners:reveal_pan" not in role("crm", "customer_relations")
    assert not {"partners:commission_pay", "partners:reveal_bank"} & role("crm", "partner_manager")


def test_payroll_and_team_duties_are_split() -> None:
    officer, finance = role("hrms", "payroll_officer"), role("hrms", "finance")
    assert "hrms:payroll" in officer
    assert "hrms:payroll_approve" not in officer
    assert "hrms:payroll_approve" in finance
    assert "hrms:payroll" not in finance
    lead = role("hrms", "team_lead")
    assert {"hrms:team", "hrms:leave", "hrms:shifts", "hrms:performance"} == lead
    assert "hrms:view" not in lead  # never company-wide
    assert "hrms:performance" in role("hrms", "hr_manager")


def test_resolve_counts_only_enabled_modules_and_adds_admin_keys() -> None:
    roles = {"crm": "sales_executive", "hrms": "hr_viewer"}
    both = resolve(roles, frozenset({"crm", "hrms"}), is_org_admin=False)
    assert "hrms:view" in both
    assert "sales:edit" in both
    crm_only = resolve(roles, frozenset({"crm"}), is_org_admin=False)
    assert "hrms:view" not in crm_only
    assert "sales:edit" in crm_only
    assert resolve({}, frozenset({"crm"}), is_org_admin=True) == ADMIN_PERMISSIONS
    assert resolve({"crm": "no_such_role"}, frozenset({"crm"}), is_org_admin=False) == frozenset()


def test_legacy_role_names_translate_to_existing_roles() -> None:
    for name, (_, mapping) in LEGACY_ROLE_MAP.items():
        for module_id, key in mapping.items():
            assert get_role(module_id, key) is not None, name


def role(module_id: str, key: str) -> frozenset[str]:
    found = get_role(module_id, key)
    assert found is not None
    return found.permissions
