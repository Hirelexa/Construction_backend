"""index voice_calls.organization_id, as the model declares

Migration 0022 created voice_calls without the organization index that the model (and every other
tenant table) has, so `alembic check` reported drift. IF NOT EXISTS keeps this safe on a database
where the index was added by hand.

Revision ID: 0027
Revises: 0026
Create Date: 2026-11-26 14:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_voice_calls_organization_id ON voice_calls (organization_id)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_voice_calls_organization_id")
