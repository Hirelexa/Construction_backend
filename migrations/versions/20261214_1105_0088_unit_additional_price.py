"""add additional_price_amount and additional_price_reason to units

Revision ID: 0088
Revises: 0087
Create Date: 2026-12-14 11:05:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0088"
down_revision: str | None = "0087"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "units",
        sa.Column(
            "additional_price_amount",
            sa.Numeric(14, 2),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "units",
        sa.Column("additional_price_reason", sa.String(120), nullable=True),
    )
    op.create_check_constraint(
        "ck_units_additional_price_amount",
        "units",
        "additional_price_amount >= 0",
    )


def downgrade() -> None:
    op.drop_constraint("ck_units_additional_price_amount", "units", type_="check")
    op.drop_column("units", "additional_price_reason")
    op.drop_column("units", "additional_price_amount")
