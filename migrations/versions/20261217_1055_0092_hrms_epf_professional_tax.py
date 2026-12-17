"""Add epf_contribution and professional_tax to salary structures and payslips.

Revision ID: 0092
Revises: 0091
Create Date: 2026-12-17 10:55:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0092"
down_revision: str | None = "0091"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for table in ("hrms_salary_structures", "hrms_payslips"):
        for col in ("epf_contribution", "professional_tax"):
            op.add_column(
                table,
                sa.Column(col, sa.Numeric(14, 2), nullable=False, server_default=sa.text("0")),
            )
            op.create_check_constraint(f"ck_{table}_{col}", table, f"{col} >= 0")


def downgrade() -> None:
    for table in ("hrms_payslips", "hrms_salary_structures"):
        for col in ("professional_tax", "epf_contribution"):
            op.drop_constraint(f"ck_{table}_{col}", table, type_="check")
            op.drop_column(table, col)
