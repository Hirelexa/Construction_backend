"""Add position share_token and external job board tracking.

Revision ID: 0075
Revises: 0074
Create Date: 2026-12-10 21:50:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0075"
down_revision: str | None = "0074"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Backfill and constraints validate existing rows, so bypass forced RLS as the owner.
    op.execute("ALTER TABLE positions NO FORCE ROW LEVEL SECURITY")
    op.add_column("positions", sa.Column("share_token", sa.Text(), nullable=True))
    op.execute(
        "UPDATE positions SET share_token = replace(gen_random_uuid()::text, '-', '') "
        "WHERE share_token IS NULL"
    )
    op.alter_column("positions", "share_token", nullable=False)
    op.create_unique_constraint("uq_positions_share_token", "positions", ["share_token"])

    op.add_column(
        "positions",
        sa.Column(
            "job_boards",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.execute("ALTER TABLE positions FORCE ROW LEVEL SECURITY")
    op.add_column(
        "positions",
        sa.Column(
            "board_statuses",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("positions", "board_statuses")
    op.drop_column("positions", "job_boards")
    op.drop_constraint("uq_positions_share_token", "positions", type_="unique")
    op.drop_column("positions", "share_token")
