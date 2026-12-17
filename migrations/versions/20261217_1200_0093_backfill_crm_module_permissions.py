"""backfill the CRM permissions added after organizations were created

CRM module roles are stored per organization, copied from the catalogue when the module is set
up, so permissions added to the catalogue later (presales, postsales, milestones, commhub and
reports, from the CRM E1 foundation) never reached organizations that already existed. Their
Administrators then lost the Pre-Sales, Post-Sales CRM, Milestones, Communication Hub and Reports
sidebar sections once the frontend stopped falling back to other permissions.

Administrator gets every CRM permission (it is the full-access role). The other default roles get
only the keys their default in ``app/modules/auth/permissions.py`` grants in those five modules.
Custom roles and permissions an admin already changed are left alone (``ON CONFLICT DO NOTHING``).

Revision ID: 0093
Revises: 0092
Create Date: 2026-12-17 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0093"
down_revision: str | None = "0092"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# A snapshot of the catalogue at the time of writing, on purpose: a migration must not change
# meaning when the catalogue changes later.
GRANTS: dict[str, tuple[str, ...]] = {
    "Administrator": (
        "commhub:ai_call",
        "commhub:call",
        "commhub:manage_automations",
        "commhub:manage_templates",
        "commhub:send",
        "commhub:view",
        "dashboard:view",
        "finance:close_period",
        "finance:expenses",
        "finance:inflows",
        "finance:invoice",
        "finance:manage",
        "finance:payments",
        "finance:reconcile",
        "finance:view",
        "inventory:book",
        "inventory:hold",
        "inventory:manage",
        "inventory:open",
        "inventory:pricing",
        "inventory:view",
        "marketing:campaign",
        "marketing:connect",
        "marketing:spend",
        "marketing:view",
        "milestones:approve",
        "milestones:manage",
        "milestones:submit",
        "milestones:view",
        "owners:contracts",
        "owners:edit",
        "owners:handover",
        "owners:manage_templates",
        "owners:notify",
        "owners:reveal_pan",
        "owners:snags",
        "owners:verify_kyc",
        "owners:view",
        "owners:view_extended",
        "partners:approve",
        "partners:commission_approve",
        "partners:commission_pay",
        "partners:manage",
        "partners:reveal_bank",
        "partners:view",
        "postsales:edit",
        "postsales:handover",
        "postsales:snags",
        "postsales:snags_resolve",
        "postsales:verify_kyc",
        "postsales:view",
        "presales:assign",
        "presales:edit",
        "presales:qualify",
        "presales:schedule_visit",
        "presales:view",
        "reports:export",
        "reports:view",
        "sales:assign",
        "sales:book",
        "sales:convert",
        "sales:delete",
        "sales:edit",
        "sales:export",
        "sales:import",
        "sales:manage_bookings",
        "sales:sources",
        "sales:view",
        "sales:view_all",
    ),
    "Project manager": (
        "commhub:ai_call",
        "commhub:call",
        "commhub:manage_automations",
        "commhub:manage_templates",
        "commhub:send",
        "commhub:view",
        "milestones:approve",
        "milestones:manage",
        "milestones:submit",
        "milestones:view",
        "postsales:edit",
        "postsales:handover",
        "postsales:snags",
        "postsales:snags_resolve",
        "postsales:verify_kyc",
        "postsales:view",
        "presales:assign",
        "presales:edit",
        "presales:qualify",
        "presales:schedule_visit",
        "presales:view",
        "reports:export",
        "reports:view",
    ),
    "Viewer": (
        "commhub:view",
        "milestones:view",
        "postsales:view",
        "presales:view",
        "reports:view",
    ),
    "Marketing": (
        "commhub:manage_templates",
        "commhub:send",
        "commhub:view",
        "reports:export",
        "reports:view",
    ),
    "Pre-Sales": (
        "commhub:ai_call",
        "commhub:call",
        "commhub:send",
        "commhub:view",
        "presales:edit",
        "presales:qualify",
        "presales:schedule_visit",
        "presales:view",
        "reports:view",
    ),
    "Sales": (
        "commhub:call",
        "commhub:send",
        "commhub:view",
        "presales:view",
        "reports:view",
    ),
    "Post-Sales CRM": (
        "commhub:send",
        "commhub:view",
        "milestones:view",
        "postsales:edit",
        "postsales:handover",
        "postsales:snags",
        "postsales:verify_kyc",
        "postsales:view",
        "reports:view",
    ),
    "Finance": (
        "milestones:view",
        "postsales:view",
        "reports:export",
        "reports:view",
    ),
    "Construction": (
        "milestones:submit",
        "milestones:view",
        "postsales:snags",
        "postsales:snags_resolve",
        "postsales:view",
    ),
}

NEW_MODULES = ("presales", "postsales", "milestones", "commhub", "reports")

GRANT = sa.text(
    "INSERT INTO module_role_permissions (role_id, permission) "
    "SELECT r.id, :permission FROM module_roles r "
    "WHERE r.module_id = 'crm' AND r.name = :role_name "
    "ON CONFLICT DO NOTHING"
)


def _rls(force: bool) -> None:
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} {'' if force else 'NO '}FORCE ROW LEVEL SECURITY")


def upgrade() -> None:
    _rls(False)
    op.execute("SET LOCAL row_security = off")
    bind = op.get_bind()
    for role_name, permissions in GRANTS.items():
        for permission in permissions:
            bind.execute(GRANT, {"role_name": role_name, "permission": permission})
    _rls(True)


def downgrade() -> None:
    _rls(False)
    op.execute("SET LOCAL row_security = off")
    # Only the keys of the five modules, and only on the default roles this migration filled.
    bind = op.get_bind()
    for role_name in GRANTS:
        for module in NEW_MODULES:
            bind.execute(
                sa.text(
                    "DELETE FROM module_role_permissions p USING module_roles r "
                    "WHERE p.role_id = r.id AND r.module_id = 'crm' AND r.name = :role_name "
                    "AND p.permission LIKE :prefix"
                ),
                {"role_name": role_name, "prefix": f"{module}:%"},
            )
    _rls(True)
