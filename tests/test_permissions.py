from app.modules.auth.modules import HRMS_DEFAULT_ROLES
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
    "hrms:worker_initiate",
    "hrms:worker_submit",
    "hrms:worker_verify",
    "hrms:allocation_manage",
    "hrms:attendance_record",
    "hrms:attendance_bulk",
    "hrms:attendance_audit",
    "hrms:attendance_view_own",
    "hrms:overtime_approve",
    "hrms:overtime_verify",
    "hrms:correction_initiate",
    "hrms:correction_dispute",
    "hrms:correction_approve",
    "hrms:muster_generate",
    "hrms:muster_view",
    "hrms:muster_verify",
    "hrms:muster_lock",
    "hrms:wage_view",
    "hrms:wage_rate_view",
    "hrms:wage_manage",
    "hrms:invoice_submit",
    "hrms:invoice_verify_manpower",
    "hrms:invoice_verify_records",
    "hrms:payment_track",
    "hrms:payment_coordinate",
    "hrms:sensitive_view",
    "hrms:sensitive_reveal",
}


def role(name: str) -> frozenset[str]:
    return next(r.permissions for r in DEFAULT_ROLES if r.name == name)


def test_module_permissions_match_the_frontend_catalogue() -> None:
    assert MODULE_PERMISSIONS == FRONTEND_KEYS | PARTNER_KEYS | HRMS_KEYS
    assert len(MODULE_PERMISSIONS) == 79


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


def test_hrms_role_catalogue_and_sensitive_permissions() -> None:
    roles = {role.key: role.permissions for role in HRMS_DEFAULT_ROLES}
    assert set(roles) == {
        "hr_manager",
        "payroll_officer",
        "site_manager",
        "site_supervisor",
        "contractor",
        "employee",
    }
    assert all(not unknown_permissions(permissions) for permissions in roles.values())

    assert "hrms:wage_rate_view" in roles["hr_manager"]
    assert "hrms:wage_rate_view" in roles["payroll_officer"]
    assert all(
        "hrms:wage_rate_view" not in roles[key]
        for key in ("site_manager", "site_supervisor", "contractor", "employee")
    )
    assert all(
        "hrms:view" not in roles[key]
        for key in ("site_manager", "site_supervisor", "contractor", "employee")
    )
    existing_hrms = {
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
    }
    assert roles["hr_manager"] == existing_hrms | {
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
    assert roles["payroll_officer"] == {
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
    assert roles["site_manager"] == {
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
    assert roles["site_supervisor"] == {
        "hrms:attendance_record",
        "hrms:attendance_bulk",
        "hrms:correction_initiate",
        "hrms:muster_view",
    }
    assert roles["contractor"] == {
        "hrms:worker_submit",
        "hrms:correction_dispute",
        "hrms:muster_view",
        "hrms:wage_view",
        "hrms:invoice_submit",
        "hrms:payment_track",
    }
    assert roles["employee"] == {"hrms:attendance_view_own"}
