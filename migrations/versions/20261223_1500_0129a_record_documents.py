"""uploaded documents on legal records and statutory approvals

Additive: the stored file (key, name, type, size) of a legal record and of an approval, next to the
reference text each already has. Rollback: ``alembic downgrade 0128``.

Revision ID: 0129
Revises: 0128
Create Date: 2026-12-23 15:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0129a"
down_revision: str | None = "0129"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("legal_records", "approvals")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("document_key", sa.String(length=100), nullable=True))
        op.add_column(table, sa.Column("document_name", sa.String(length=255), nullable=True))
        op.add_column(table, sa.Column("document_type", sa.String(length=100), nullable=True))
        op.add_column(table, sa.Column("document_size", sa.Integer(), nullable=True))


def downgrade() -> None:
    for table in TABLES:
        for column in ("document_size", "document_type", "document_name", "document_key"):
            op.drop_column(table, column)
