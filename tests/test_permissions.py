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
}


def role(name: str) -> frozenset[str]:
    return next(r.permissions for r in DEFAULT_ROLES if r.name == name)


def test_module_permissions_match_the_frontend_catalogue() -> None:
    assert MODULE_PERMISSIONS == FRONTEND_KEYS | PARTNER_KEYS | HRMS_KEYS
    assert len(MODULE_PERMISSIONS) == 52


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


def test_default_roles_match_the_frontend_seed() -> None:
    assert [r.name for r in DEFAULT_ROLES] == [
        "Administrator",
        "Project manager",
        "Sales executive",
        "Accounts",
        "Viewer",
    ]
    pm = role("Project manager")
    assert pm == MODULE_PERMISSIONS - {
        "finance:reconcile",
        "finance:close_period",
        "sales:delete",
        "partners:commission_approve",
        "partners:commission_pay",
        "partners:reveal_bank",
    }
    sales = role("Sales executive")
    assert "sales:edit" in sales
    assert "sales:delete" not in sales
    assert {"dashboard:view", "inventory:view", "inventory:hold", "inventory:book"} <= sales
    assert {"owners:view", "owners:edit"} <= sales
    assert "owners:view_extended" not in sales
    assert not {p for p in sales if p.startswith(("finance:", "partners:"))}
    finance = {p for p in MODULE_PERMISSIONS if p.startswith("finance:")}
    assert {p for p in role("Accounts") if p.startswith("finance:")} == finance
    assert role("Viewer") == {p for p in MODULE_PERMISSIONS if p.endswith(":view")}


def test_nobody_but_the_administrator_gets_admin_permissions_by_default() -> None:
    for default in DEFAULT_ROLES:
        if not default.is_system:
            assert not default.permissions & ADMIN_PERMISSIONS, default.name
