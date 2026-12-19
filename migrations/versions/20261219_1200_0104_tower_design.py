"""tower design

The Area & Building Configuration page keeps the design of each building on the tower itself:
phase, podium and special floors, heights, structural system, lifts, construction order and
whether the design is approved. Every column is optional or has a default, so existing towers
are unchanged.

Revision ID: 0104
Revises: 0103
Create Date: 2026-12-19 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0104"
down_revision: str | None = "0103"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHECKS = {
    "structural_system": "structural_system IN ('rcc', 'steel', 'other')",
    "design_status": "design_status IN ('draft', 'approved')",
    "design_floors": (
        "podium_levels BETWEEN 0 AND 20 AND commercial_floors BETWEEN 0 AND 200"
        " AND service_floors BETWEEN 0 AND 50 AND refuge_floors BETWEEN 0 AND 50"
    ),
    "design_heights": "floor_height_m > 0 AND building_height_m > 0",
}


def upgrade() -> None:
    op.add_column("towers", sa.Column("phase", sa.String(length=40), nullable=True))
    for name in ("podium_levels", "commercial_floors", "service_floors", "refuge_floors"):
        op.add_column(
            "towers", sa.Column(name, sa.SmallInteger(), server_default="0", nullable=False)
        )
    op.add_column("towers", sa.Column("floor_height_m", sa.Numeric(5, 2), nullable=True))
    op.add_column("towers", sa.Column("building_height_m", sa.Numeric(6, 2), nullable=True))
    op.add_column("towers", sa.Column("structural_system", sa.String(length=20), nullable=True))
    op.add_column("towers", sa.Column("lift_configuration", sa.String(length=80), nullable=True))
    op.add_column("towers", sa.Column("construction_sequence", sa.SmallInteger(), nullable=True))
    op.add_column(
        "towers",
        sa.Column("design_status", sa.String(length=20), server_default="draft", nullable=False),
    )
    for name, expression in CHECKS.items():
        op.create_check_constraint(f"ck_towers_{name}", "towers", expression)


def downgrade() -> None:
    for name in CHECKS:
        op.drop_constraint(f"ck_towers_{name}", "towers", type_="check")
    for name in (
        "design_status",
        "construction_sequence",
        "lift_configuration",
        "structural_system",
        "building_height_m",
        "floor_height_m",
        "refuge_floors",
        "service_floors",
        "commercial_floors",
        "podium_levels",
        "phase",
    ):
        op.drop_column("towers", name)
