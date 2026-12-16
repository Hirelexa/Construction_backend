"""Allow public position lookup by share_token under RLS.

Revision ID: 0089
Revises: 0088
Create Date: 2026-12-16 12:55:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0089"
down_revision: str | None = "0088"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "CREATE FUNCTION app_position_token() RETURNS text LANGUAGE sql STABLE AS "
        "$$ SELECT NULLIF(current_setting('app.position_token', true), '') $$"
    )
    op.execute(
        "CREATE POLICY positions_public_token ON positions FOR SELECT "
        "USING (share_token = app_position_token())"
    )


def downgrade() -> None:
    op.execute("DROP POLICY positions_public_token ON positions")
    op.execute("DROP FUNCTION app_position_token()")
