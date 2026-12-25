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
# New in the backend first (docs/PARTNERS_REQUIREMENTS.md section 7); the frontend has them now.
PARTNER_KEYS = {
    "partners:view",
    "partners:manage",
    "partners:approve",
    "partners:commission_approve",
    "partners:commission_pay",
    "partners:reveal_bank",
    "partners:portal",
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
# Contract labour, daily attendance and billing verbs (docs/HRMS_SCHEMA_AND_STORIES.md section 6).
HRMS_LABOUR_KEYS = {
    f"hrms:{a}"
    for a in (
        "worker_initiate",
        "worker_submit",
        "worker_verify",
        "allocation_manage",
        "attendance_record",
        "attendance_bulk",
        "attendance_audit",
        "attendance_view_own",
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
        "access_manage",
        "leave_own",
        "manpower_request",
        "manpower_plan",
        "clearance_manage",
    )
}
# The CRM RBAC modules and verbs (migrations 0077-0081). Not in the frontend's MODULES yet.
CRM_RBAC_KEYS = {
    "presales:view",
    "presales:edit",
    "presales:qualify",
    "presales:schedule_visit",
    "presales:assign",
    "postsales:view",
    "postsales:edit",
    "postsales:verify_kyc",
    "postsales:handover",
    "postsales:snags",
    "postsales:snags_resolve",
    "milestones:view",
    "milestones:manage",
    "milestones:submit",
    "milestones:approve",
    "commhub:view",
    "commhub:call",
    "commhub:ai_call",
    "commhub:send",
    "commhub:manage_templates",
    "commhub:manage_automations",
    "reports:view",
    "reports:export",
    "finance:inflows",
    "inventory:pricing",
    "owners:snags",
    "owners:handover",
}
# HRMS self-service, timesheet, site safety and handover verbs. Not in the frontend's MODULES yet.
HRMS_EXTRA_KEYS = {
    f"hrms:{a}"
    for a in (
        "team_leave_approve",
        "timesheet_own",
        "timesheet_approve",
        "safety_site",
        "appraisal_own",
        "progress_record",
        "handover_manage",
    )
}


# Sales, collections and cash flow planning (docs/sales-planning/). The frontend's site configuration
# must mirror these before the role editor can show them.
SP_CF_KEYS = {
    f"{module}:{action}"
    for module, actions in {
        "sales_planning": ("view", "create", "edit", "action", "submit", "approve", "activate"),
        "marketing_planning": ("view", "create", "edit", "action", "submit", "approve"),
        "billing_rules": ("view", "create", "edit"),
        "billing": ("action", "submit", "approve", "issue"),
        "payment_evidence": ("view", "create", "action", "verify", "confirm"),
        "collections": ("view", "create", "action", "assign"),
        "loans": ("view", "create", "action", "request"),
        "refunds": ("view", "create", "action", "approve"),
        "forecast": ("view", "create", "edit", "calculate"),
        "certification": ("view", "certify", "revoke", "adjust"),
        "planning": (
            "view",
            "import",
            "export",
            "review",
            "audit",
            "resolve",
            "configure",
            "upload",
            "download",
        ),
    }.items()
    for action in actions
}

# Financial planning, budgets, treasury and forecasting (RC4).
FPNA_KEYS = {
    f"{module}:{action}"
    for module, actions in {
        "fpna_access": ("view", "organization", "all_departments", "impact"),
        "fpna_dashboard": ("view",),
        "fpna_budget": ("view", "edit", "submit", "act"),
        "fpna_transfer": ("view", "create", "submit", "act"),
        "fpna_revenue": ("view", "edit", "act"),
        "fpna_cash": ("view",),
        "fpna_debt": ("view", "create", "record", "act"),
        "fpna_bank": ("view", "match", "submit", "assign", "act"),
        "fpna_reconcile": ("view", "resolve"),
        "fpna_forecast": ("view", "create", "run"),
        "fpna_insight": ("view", "run", "review"),
        "fpna_close": ("view", "prepare", "act", "reopen"),
        "fpna_approval": ("view",),
        "fpna_audit": ("view",),
        "fpna_report": ("export",),
        "fpna_setup": ("view", "manage"),
        "fpna_policy": ("view", "manage"),
        "fpna_automation": ("view", "run", "manage"),
        "fpna_fundtransfer": ("view", "create", "act", "record", "reverse"),
    }.items()
    for action in actions
}


def role(name: str) -> frozenset[str]:
    return next(r.permissions for r in DEFAULT_ROLES if r.name == name)


def test_module_permissions_match_the_frontend_catalogue() -> None:
    assert MODULE_PERMISSIONS == (
        FRONTEND_KEYS
        | PARTNER_KEYS
        | HRMS_KEYS
        | HRMS_LABOUR_KEYS
        | CRM_RBAC_KEYS
        | HRMS_EXTRA_KEYS
        | SP_CF_KEYS
        | FPNA_KEYS
    )
    assert len(MODULE_PERMISSIONS) == 119 + len(SP_CF_KEYS) + len(FPNA_KEYS)


def test_checkers_are_not_the_accounts_makers() -> None:
    accounts = role("Accounts")
    assert {"billing:submit", "billing:issue", "payment_evidence:verify"} <= accounts
    assert not accounts & {"billing:approve", "refunds:approve", "sales_planning:approve"}
    assert role("Project manager") >= SP_CF_KEYS | FPNA_KEYS
    assert not accounts & {
        "fpna_budget:act",
        "fpna_transfer:act",
        "fpna_close:act",
        "fpna_close:reopen",
    }
    assert not role("Sales executive") & SP_CF_KEYS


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
        "Member",
        "Viewer",
        "Marketing",
        "Pre-Sales",
        "Sales",
        "Post-Sales CRM",
        "Finance",
        "Construction",
        "Channel Partner",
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
    # A Viewer only looks at the numbers: the dashboard and reports, and nothing that changes data.
    assert role("Viewer") == {"dashboard:view", "reports:view"}
    assert {p for p in role("Finance") if p.startswith("finance:")} == finance
    assert "marketing:campaign" in role("Marketing")
    assert "presales:qualify" in role("Pre-Sales")
    assert "postsales:verify_kyc" in role("Post-Sales CRM")
    construction = role("Construction")
    assert "milestones:submit" in construction
    assert "milestones:approve" not in construction
    assert not {p for p in role("Channel Partner") if p.startswith(("finance:", "owners:"))}


def test_nobody_but_the_administrator_gets_admin_permissions_by_default() -> None:
    for default in DEFAULT_ROLES:
        if not default.is_system:
            assert not default.permissions & ADMIN_PERMISSIONS, default.name
    assert role("Channel Partner") == {"partners:portal"}
