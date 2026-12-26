"""The permission catalogue and the default roles every organization starts with.

The catalogue is code, not data (docs/AUTH_REQUIREMENTS.md section 6): an unknown key is rejected,
so a typo can never silently grant nothing or everything. The 24 module keys mirror the frontend's
site configuration (``module.action`` there, ``module:action`` here). The partners keys are new
(docs/PARTNERS_REQUIREMENTS.md section 7): the frontend has no Partners screens yet. The last four
are the administration permissions, held only by Administrator unless an admin grants them.
"""

from dataclasses import dataclass, replace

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
    "inventory": ("view", "open", "hold", "book", "manage", "pricing"),
    "finance": (
        "view",
        "invoice",
        "payments",
        "expenses",
        "manage",
        "reconcile",
        "close_period",
        "inflows",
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
        "snags",
        "handover",
    ),
    "presales": ("view", "edit", "qualify", "schedule_visit", "assign"),
    "postsales": ("view", "edit", "verify_kyc", "handover", "snags", "snags_resolve"),
    "milestones": ("view", "manage", "submit", "approve"),
    "commhub": ("view", "call", "ai_call", "send", "manage_templates", "manage_automations"),
    "reports": ("view", "export"),
    "partners": (
        "view",
        "manage",
        "approve",
        "commission_approve",
        "commission_pay",
        "reveal_bank",
        # The partner's own portal (``/partner-portal``): their leads, bookings and commission,
        # nothing of anyone else's. It is held by the Channel Partner role alone.
        "portal",
    ),
    # Sales, collections and cash flow planning (Bonsai SP-CF v1, docs/sales-planning/). Writes
    # are split by decision so maker and checker can be different people.
    "sales_planning": ("view", "create", "edit", "action", "submit", "approve", "activate"),
    "marketing_planning": ("view", "create", "edit", "action", "submit", "approve"),
    "billing_rules": ("view", "create", "edit"),
    "billing": ("action", "submit", "approve", "issue"),
    "payment_evidence": ("view", "create", "action", "verify", "confirm"),
    "collections": ("view", "create", "action", "assign"),
    "loans": ("view", "create", "action", "request"),
    "refunds": ("view", "create", "action", "approve"),
    "forecast": ("view", "create", "edit", "calculate"),
    # Construction certificates that release billing, and the proposals that correct what a revised
    # or revoked certificate had released (supplement 1 to the RC2 contract).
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
    # Financial planning, budgets, treasury and forecasting (RC4). Preparing and deciding
    # are separate grants; the workflow still checks the assigned level and refuses self-approval.
    # ``impact``: the read-only access-impact review of the department migration (D-11).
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
    # RC4.1: lenders, the sources that map to budget lines and their availability.
    "fpna_setup": ("view", "manage"),
    # RC4.3.2: approval limits and unused-budget policies as data.
    "fpna_policy": ("view", "manage"),
    # RC4 final.2: automation, separate from financial insight access. ``view`` reads the runs,
    # ``run`` starts them, ``manage`` configures automation (and includes both). None of them reads
    # insights.
    "fpna_automation": ("view", "run", "manage"),
    # RC4.2: money moved between two projects of the organization (approved, recorded, reconciled).
    "fpna_fundtransfer": ("view", "create", "act", "record", "reverse"),
    # Procurement and accounts payable (RC5): the keys the shared RC5 contract names, one module per
    # domain. Submitting, deciding, posting and releasing are separate keys (maker-checker).
    "procurement_access": ("view",),
    "procurement_adjust": ("view", "edit", "submit", "act", "post"),
    "procurement_ap": ("view",),
    "procurement_approval": ("view",),
    "procurement_audit": ("view",),
    "procurement_beneficiary": ("view", "submit", "act", "suspend", "create", "verify"),
    "procurement_catalogue": ("view", "edit", "submit", "act", "activate", "suspend"),
    "procurement_dashboard": ("view",),
    "procurement_exception": ("view", "act"),
    "procurement_file": ("view", "upload"),
    "procurement_invoice": ("view", "edit", "submit", "act", "post", "dispute", "resolve"),
    "procurement_order": ("view", "edit", "submit", "act", "issue", "close"),
    "procurement_payment": ("view", "edit", "submit", "act", "schedule", "control"),
    "procurement_quality": ("view", "edit", "submit", "act", "post"),
    "procurement_quote": ("view", "edit", "submit", "act"),
    "procurement_receive": ("view", "edit", "submit", "act", "post"),
    "procurement_report": ("export",),
    "procurement_request": ("view", "edit", "submit", "act", "close"),
    "procurement_settle": ("view", "edit", "submit", "act", "post"),
    "procurement_setup": ("view", "edit", "submit", "act", "activate", "suspend", "manage"),
    "procurement_sourcing": ("view", "edit", "submit", "act", "issue", "close"),
    "procurement_stock": ("view", "edit", "submit", "act", "post"),
    "procurement_vendor": ("view", "edit", "submit", "act", "activate", "suspend"),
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
# Staff roles never carry the partner's own-portal permission: it reads as one partner.
_PARTNER_PORTAL = frozenset({"partners:portal"})
# What the Accounts role does in collections and cash flow: it prepares, a checker approves.
_ACCOUNTS_PLANNING = frozenset(
    {
        "certification:view",
        "billing_rules:view",
        "billing:action",
        "billing:submit",
        "billing:issue",
        "payment_evidence:view",
        "payment_evidence:create",
        "payment_evidence:action",
        "payment_evidence:verify",
        "collections:view",
        "collections:create",
        "collections:action",
        "loans:view",
        "loans:create",
        "loans:action",
        "loans:request",
        "refunds:view",
        "refunds:create",
        "refunds:action",
        "forecast:view",
        "forecast:calculate",
        "planning:view",
        "planning:import",
        "planning:export",
        "planning:upload",
        "planning:download",
    }
)
# What the Accounts role may prepare in financial planning; it decides nothing there.
_ACCOUNTS_FPNA = frozenset(
    {
        "fpna_access:view",
        "fpna_dashboard:view",
        "fpna_budget:view",
        "fpna_budget:edit",
        "fpna_budget:submit",
        "fpna_transfer:view",
        "fpna_transfer:create",
        "fpna_transfer:submit",
        "fpna_revenue:view",
        "fpna_revenue:edit",
        "fpna_cash:view",
        "fpna_debt:view",
        "fpna_debt:create",
        "fpna_debt:record",
        "fpna_bank:view",
        "fpna_bank:match",
        "fpna_bank:submit",
        "fpna_reconcile:view",
        "fpna_forecast:view",
        "fpna_forecast:create",
        "fpna_forecast:run",
        "fpna_insight:view",
        "fpna_close:view",
        "fpna_close:prepare",
        "fpna_approval:view",
        "fpna_fundtransfer:view",
        "fpna_fundtransfer:create",
        "fpna_fundtransfer:record",
    }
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


_ROLES: tuple[DefaultRole, ...] = (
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
        - _PARTNER_FINANCE
        - _PARTNER_PORTAL,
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
        | {"dashboard:view", "owners:view"}
        | _ACCOUNTS_PLANNING
        | _ACCOUNTS_FPNA,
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
        description="Read-only: the project dashboard and reports, nothing else.",
        # Deliberately narrow: more is granted per organization on the Roles page.
        permissions=frozenset({"dashboard:view", "reports:view"}),
    ),
    DefaultRole(
        name="Marketing",
        description="Campaigns, marketing channels, asset repository and reports.",
        permissions=frozenset(
            {
                "dashboard:view",
                "marketing:view",
                "marketing:spend",
                "marketing:campaign",
                "marketing:connect",
                "commhub:view",
                "commhub:send",
                "commhub:manage_templates",
                "reports:view",
                "reports:export",
            }
        ),
    ),
    DefaultRole(
        name="Pre-Sales",
        description="Telecalling, lead qualification, follow-ups and site visit scheduling.",
        permissions=frozenset(
            {
                "dashboard:view",
                "presales:view",
                "presales:edit",
                "presales:qualify",
                "presales:schedule_visit",
                "sales:view",
                "sales:edit",
                "commhub:view",
                "commhub:call",
                "commhub:ai_call",
                "commhub:send",
                "reports:view",
            }
        ),
    ),
    DefaultRole(
        name="Sales",
        description="Opportunities, negotiations, cost sheets and booking requests.",
        permissions=frozenset(
            {
                "dashboard:view",
                "presales:view",
                "sales:view",
                "sales:edit",
                "sales:convert",
                "sales:book",
                "inventory:view",
                "inventory:hold",
                "inventory:book",
                "commhub:view",
                "commhub:call",
                "commhub:send",
                "reports:view",
            }
        ),
    ),
    DefaultRole(
        name="Post-Sales CRM",
        description="Bookings, KYC verification, agreements, handover and snags.",
        permissions=frozenset(
            {
                "dashboard:view",
                "inventory:view",
                "owners:view",
                "owners:view_extended",
                "owners:edit",
                "owners:verify_kyc",
                "owners:contracts",
                "owners:notify",
                "owners:snags",
                "owners:handover",
                "postsales:view",
                "postsales:edit",
                "postsales:verify_kyc",
                "postsales:handover",
                "postsales:snags",
                "milestones:view",
                "commhub:view",
                "commhub:send",
                "reports:view",
            }
        ),
    ),
    DefaultRole(
        name="Finance",
        description="Demands, invoices, receipts, reconciliation and inflow projections.",
        permissions=frozenset(k for k in MODULE_PERMISSIONS if k.startswith("finance:"))
        | {
            "dashboard:view",
            "owners:view",
            "postsales:view",
            "milestones:view",
            "reports:view",
            "reports:export",
        },
    ),
    DefaultRole(
        name="Construction",
        description="Tower/unit milestone progress submission and snag rectification.",
        permissions=frozenset(
            {
                "dashboard:view",
                "inventory:view",
                "milestones:view",
                "milestones:submit",
                "postsales:view",
                "postsales:snags",
                "postsales:snags_resolve",
            }
        ),
    ),
    DefaultRole(
        name="Channel Partner",
        description="The partner's own portal: their leads, bookings and commission only.",
        # Not partners:view or sales:view: those read every partner and every lead.
        permissions=frozenset({"partners:portal"}),
    ),
)


# Money that is not one department's: whoever holds any of these works across departments, so a role
# with one is given the explicit all-departments grant. A role that holds only budget, movement,
# dashboard, cash-line, insight, approval or audit keys gets none: its people see a department only
# when an administrator assigns it (no assignment means no departmental access, never everything).
CROSS_DEPARTMENT_MODULES = frozenset(
    {
        "fpna_forecast", "fpna_bank", "fpna_debt", "fpna_revenue", "fpna_close",
        "fpna_fundtransfer", "fpna_report", "fpna_reconcile", "fpna_setup",
    }
)  # fmt: skip


def has_cross_department_powers(permissions: frozenset[str]) -> bool:
    return "fpna_access:organization" in permissions or any(
        p.split(":")[0] in CROSS_DEPARTMENT_MODULES for p in permissions
    )


def _with_department_access(role: DefaultRole) -> DefaultRole:
    if role.permissions and has_cross_department_powers(role.permissions):
        return replace(role, permissions=role.permissions | {"fpna_access:all_departments"})
    return role


DEFAULT_ROLES: tuple[DefaultRole, ...] = tuple(_with_department_access(r) for r in _ROLES)
