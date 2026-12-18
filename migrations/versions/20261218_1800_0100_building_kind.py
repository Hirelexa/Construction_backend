"""a building is a tower, a clubhouse or something else

* ``towers.kind``: ``tower`` (flats for sale, the default), ``clubhouse`` or ``other``. A clubhouse
  or other building has floors but no flats and no parking of its own.

Revision ID: 0100
Revises: 0099
Create Date: 2026-12-18 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0100"
down_revision: str | None = "0099"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "towers",
        sa.Column("kind", sa.String(length=20), server_default="tower", nullable=False),
    )
    op.create_check_constraint(
        "ck_towers_kind", "towers", "kind IN ('tower', 'clubhouse', 'other')"
    )


def downgrade() -> None:
    op.drop_constraint("ck_towers_kind", "towers", type_="check")
    op.drop_column("towers", "kind")
