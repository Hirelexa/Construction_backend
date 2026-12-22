"""design deliverable uploaded documents

Additive: the stored file (key, name, type, size) of a design deliverable, next to its document
link. Rollback: ``alembic downgrade 0121``.

Revision ID: 0122
Revises: 0121
Create Date: 2026-12-21 15:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0122"
down_revision: str | None = "0121"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "design_deliverable_rows"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("document_key", sa.String(length=100), nullable=True))
    op.add_column(TABLE, sa.Column("document_name", sa.String(length=255), nullable=True))
    op.add_column(TABLE, sa.Column("document_type", sa.String(length=100), nullable=True))
    op.add_column(TABLE, sa.Column("document_size", sa.Integer(), nullable=True))


def downgrade() -> None:
    for column in ("document_size", "document_type", "document_name", "document_key"):
        op.drop_column(TABLE, column)
