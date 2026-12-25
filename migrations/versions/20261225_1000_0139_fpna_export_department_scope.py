"""record the department scope an FP&A export was prepared under

``departments`` holds the sorted department ids of a department-limited person's export, or NULL for an
export of every department. ``scope_recorded`` is true from now on; existing rows stay false because
nobody knows which departments they hold, so they fail closed for department-limited readers (D-09).
Nothing is backfilled: an unknown scope is not guessed.

Revision ID: 0139
Revises: 0138
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0139"
down_revision: str | None = "0138"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "fpna_export_files",
        sa.Column("departments", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "fpna_export_files",
        sa.Column("scope_recorded", sa.Boolean(), server_default="false", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("fpna_export_files", "scope_recorded")
    op.drop_column("fpna_export_files", "departments")
