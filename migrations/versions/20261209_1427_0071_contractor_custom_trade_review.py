"""allow contractor-submitted custom trades to wait for HR verification

Revision ID: 0071
Revises: 0070
Create Date: 2026-12-09 14:27:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0071"
down_revision: str | None = "0070"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "contractor_workers",
        sa.Column("custom_trade_name", sa.String(length=100), nullable=True),
    )
    op.alter_column(
        "contractor_workers",
        "trade_id",
        existing_type=sa.Uuid(),
        nullable=True,
    )
    op.create_check_constraint(
        op.f("ck_contractor_workers_trade_or_custom_trade"),
        "contractor_workers",
        "trade_id IS NOT NULL OR custom_trade_name IS NOT NULL",
    )


def downgrade() -> None:
    bind = op.get_bind()
    has_custom_trade_workers = bind.scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM contractor_workers WHERE trade_id IS NULL)")
    )
    if has_custom_trade_workers:
        raise RuntimeError("Cannot remove custom trade support while custom trade workers exist.")
    op.drop_constraint(
        op.f("ck_contractor_workers_trade_or_custom_trade"),
        "contractor_workers",
        type_="check",
    )
    op.alter_column(
        "contractor_workers",
        "trade_id",
        existing_type=sa.Uuid(),
        nullable=False,
    )
    op.drop_column("contractor_workers", "custom_trade_name")
