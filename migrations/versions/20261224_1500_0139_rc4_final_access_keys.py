"""give existing CRM Administrators the RC4 final access keys (D-11 review, budget policies)

Organizations created from now on get these keys from their setup (the Administrator resolves to every
catalogue key in code). Existing organizations store their CRM Administrator role's keys as rows, so the
D-11 access-impact review (``fpna_access:impact``, new in the catalogue) and the unused-budget and
approval policy keys (``fpna_policy:view``, ``fpna_policy:manage``, added by 0134 and given to no
stored role) cannot be used or delegated there. Same gap and same remedy as 0129.

Only the CRM Administrator role is filled. Every row this step writes is recorded in
``fpna_access_grant_provenance`` (origin ``migration-0138``), so a downgrade removes exactly those rows
and keeps any grant given independently, before or after (D-11 further instruction).

Revision ID: 0139
Revises: 0138
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0139"
down_revision: str | None = "0138"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Kept as first published (this step was revision 0138 before the migrations were put in one order):
# databases that already ran it hold provenance rows with this origin, and the downgrade must find them.
ORIGIN = "migration-0138"
# A snapshot on purpose: a migration must not change meaning when the catalogue changes later.
PERMISSIONS = ("fpna_access:impact", "fpna_policy:view", "fpna_policy:manage")

GRANT = sa.text(
    "WITH added AS ("
    " INSERT INTO module_role_permissions (role_id, permission)"
    " SELECT r.id, :permission FROM module_roles r"
    " WHERE r.module_id = 'crm' AND r.name = 'Administrator'"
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
    for permission in PERMISSIONS:
        bind.execute(GRANT, {"permission": permission, "origin": ORIGIN})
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
