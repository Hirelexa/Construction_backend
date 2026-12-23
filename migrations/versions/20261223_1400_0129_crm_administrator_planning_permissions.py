"""give existing CRM Administrators the planning and billing permissions

CRM module roles are stored per organization, copied from the catalogue when the module is set up.
Migration 0120 added the sales planning, billing rules, certificates, collections and cash flow keys
to the catalogue and left them to be granted on the Roles screen, but the Administrator role is
locked there. Administrators of organizations that already existed could therefore not open Billing
& payment rules, nor give themselves the permission. This is the same gap migration 0093 closed for
the keys before it.

Only Administrator (the full-access role) is filled. Other roles can be changed on the Roles screen.
The financial planning keys (``fpna_*``) are not granted here.

Rollback: nothing is removed. Organizations created after 0120 hold the same keys from their setup,
so a downgrade cannot tell the two apart; ``alembic downgrade 0119`` removes the keys themselves.

Revision ID: 0129
Revises: 0128
Create Date: 2026-12-23 14:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0129"
down_revision: str | None = "0128"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# A snapshot of the catalogue at the time of writing, on purpose: a migration must not change
# meaning when the catalogue changes later.
PERMISSIONS = (
    "billing:action",
    "billing:approve",
    "billing:issue",
    "billing:submit",
    "billing_rules:create",
    "billing_rules:edit",
    "billing_rules:view",
    "certification:adjust",
    "certification:certify",
    "certification:revoke",
    "certification:view",
    "collections:action",
    "collections:assign",
    "collections:create",
    "collections:view",
    "forecast:calculate",
    "forecast:create",
    "forecast:edit",
    "forecast:view",
    "loans:action",
    "loans:create",
    "loans:request",
    "loans:view",
    "marketing_planning:action",
    "marketing_planning:approve",
    "marketing_planning:create",
    "marketing_planning:edit",
    "marketing_planning:submit",
    "marketing_planning:view",
    "payment_evidence:action",
    "payment_evidence:confirm",
    "payment_evidence:create",
    "payment_evidence:verify",
    "payment_evidence:view",
    "planning:audit",
    "planning:configure",
    "planning:download",
    "planning:export",
    "planning:import",
    "planning:resolve",
    "planning:review",
    "planning:upload",
    "planning:view",
    "refunds:action",
    "refunds:approve",
    "refunds:create",
    "refunds:view",
    "sales_planning:action",
    "sales_planning:activate",
    "sales_planning:approve",
    "sales_planning:create",
    "sales_planning:edit",
    "sales_planning:submit",
    "sales_planning:view",
)

GRANT = sa.text(
    "INSERT INTO module_role_permissions (role_id, permission) "
    "SELECT r.id, :permission FROM module_roles r "
    "WHERE r.module_id = 'crm' AND r.name = 'Administrator' "
    "ON CONFLICT DO NOTHING"
)


def _rls(force: bool) -> None:
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} {'' if force else 'NO '}FORCE ROW LEVEL SECURITY")


def upgrade() -> None:
    _rls(False)
    op.execute("SET LOCAL row_security = off")
    bind = op.get_bind()
    for permission in PERMISSIONS:
        bind.execute(GRANT, {"permission": permission})
    _rls(True)


def downgrade() -> None:
    """Nothing to undo (see the module docstring)."""
