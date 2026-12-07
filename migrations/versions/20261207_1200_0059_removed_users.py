"""a user can be removed from an organization without erasing what they did

Deleting the row would null out (or, for the append-only audit log and history tables, fail on)
every record that names the person. A removed user keeps the row, cannot sign in and is not listed.

Revision ID: 0059
Revises: 0058
Create Date: 2026-12-07 12:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0059"
down_revision: str | None = "0058"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_users_status"), "users", type_="check")
    op.create_check_constraint(
        op.f("ck_users_status"), "users", "status in ('active', 'suspended', 'removed')"
    )


def downgrade() -> None:
    op.execute("UPDATE users SET status = 'suspended' WHERE status = 'removed'")
    op.drop_constraint(op.f("ck_users_status"), "users", type_="check")
    op.create_check_constraint(op.f("ck_users_status"), "users", "status in ('active', 'suspended')")
