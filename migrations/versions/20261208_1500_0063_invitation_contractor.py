"""an invitation can name the contractor a contractor-portal user will act for

Revision ID: 0063
Revises: 0062
Create Date: 2026-12-08 15:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0063"
down_revision: str | None = "0062"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("invitations", sa.Column("contractor_id", sa.Uuid(), nullable=True))


def downgrade() -> None:
    op.drop_column("invitations", "contractor_id")
