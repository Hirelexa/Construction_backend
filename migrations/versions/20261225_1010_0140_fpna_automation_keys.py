"""separate FP&A automation keys from insight access, keeping each stored role's current reach

``fpna_automation:view``, ``:run`` and ``:manage`` are new in the catalogue (RC4 final.2). Until now the
automation runs were listed with ``fpna_insight:view`` and started with ``fpna_policy:manage``. So that no
stored role silently loses what it can do today, this step gives, once:

- every CRM role holding ``fpna_policy:manage``: ``fpna_automation:view`` and ``fpna_automation:run``;
- every CRM role holding ``fpna_insight:view``: ``fpna_automation:view``;
- the CRM Administrator: all three (``manage`` is configuration, held by nobody else by default).

From now on the keys are separate: granting insight or policy keys gives no automation access.
Every row written is recorded in ``fpna_access_grant_provenance`` (origin ``migration-0140``), so a
downgrade removes exactly these rows and keeps any grant given independently.

Revision ID: 0140
Revises: 0139
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0140"
down_revision: str | None = "0139"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ORIGIN = "migration-0140"
# A snapshot on purpose: (the key granted, the stored roles that receive it).
RULES = (
    ("fpna_automation:view", "r.id IN (SELECT role_id FROM module_role_permissions WHERE permission IN ('fpna_policy:manage', 'fpna_insight:view'))"),
    ("fpna_automation:run", "r.id IN (SELECT role_id FROM module_role_permissions WHERE permission = 'fpna_policy:manage')"),
    ("fpna_automation:view", "r.name = 'Administrator'"),
    ("fpna_automation:run", "r.name = 'Administrator'"),
    ("fpna_automation:manage", "r.name = 'Administrator'"),
)  # fmt: skip


def _grant(where: str) -> sa.TextClause:
    return sa.text(
        "WITH added AS ("
        " INSERT INTO module_role_permissions (role_id, permission)"
        f" SELECT r.id, :permission FROM module_roles r WHERE r.module_id = 'crm' AND {where}"
        " ON CONFLICT DO NOTHING RETURNING role_id, permission)"
        " INSERT INTO fpna_access_grant_provenance (id, role_id, permission, origin, created_at, updated_at)"
        " SELECT gen_random_uuid(), role_id, permission, :origin, now(), now() FROM added"
        " ON CONFLICT DO NOTHING"
    )


def _rls(force: bool) -> None:
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} {'' if force else 'NO '}FORCE ROW LEVEL SECURITY")


def upgrade() -> None:
    _rls(False)
    op.execute("SET LOCAL row_security = off")
    bind = op.get_bind()
    for permission, where in RULES:
        bind.execute(_grant(where), {"permission": permission, "origin": ORIGIN})
    _rls(True)


def downgrade() -> None:
    _rls(False)
    op.execute("SET LOCAL row_security = off")
    bind = op.get_bind()
    bind.execute(
        sa.text(
            "DELETE FROM module_role_permissions g USING fpna_access_grant_provenance v"
            " WHERE g.role_id = v.role_id AND g.permission = v.permission AND v.origin = :origin"
        ),
        {"origin": ORIGIN},
    )
    bind.execute(
        sa.text("DELETE FROM fpna_access_grant_provenance WHERE origin = :origin"), {"origin": ORIGIN}
    )
    _rls(True)
