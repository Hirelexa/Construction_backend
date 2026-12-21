"""approval level: a named alternate approver

An alternate approver can now be a person (an employee with a login) instead of a role. A level
names a role or a person, never both. The employee link is composite, so it can never point into
another organization.

Revision ID: 0110
Revises: 0109
Create Date: 2026-12-19 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0110"
down_revision: str | None = "0109"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("approval_levels", sa.Column("alternate_employee_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_approval_levels_alternate_employee_id_employees",
        "approval_levels",
        "employees",
        ["alternate_employee_id", "organization_id"],
        ["id", "organization_id"],
    )
    op.create_check_constraint(
        op.f("ck_approval_levels_alternate_one"),
        "approval_levels",
        "alternate_role_id IS NULL OR alternate_employee_id IS NULL",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_approval_levels_alternate_one"), "approval_levels", type_="check")
    op.drop_constraint(
        "fk_approval_levels_alternate_employee_id_employees", "approval_levels", type_="foreignkey"
    )
    op.drop_column("approval_levels", "alternate_employee_id")
