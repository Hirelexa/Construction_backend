"""each parking level has a layout of its own, and a bay can have a size

* ``parking_areas.layout``: per basement level (``B1``, ``B2`` ...) how the bays are drawn: bays per
  row and where the driveway runs. Display only; the bays themselves keep their numbers.
* ``parking_slots.size_label``: the size of a bay as the team writes it, e.g. ``9 x 18 ft``.

Revision ID: 0099
Revises: 0098
Create Date: 2026-12-18 17:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0099"
down_revision: str | None = "0098"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "parking_areas",
        sa.Column(
            "layout",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column("parking_slots", sa.Column("size_label", sa.String(length=30), nullable=True))


def downgrade() -> None:
    op.drop_column("parking_slots", "size_label")
    op.drop_column("parking_areas", "layout")
