"""track HR review status for worker overtime

Revision ID: 0063
Revises: 0062
Create Date: 2026-12-08 18:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0063"
down_revision: str | None = "0062"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "worker_attendance",
        sa.Column(
            "overtime_status",
            sa.String(length=20),
            server_default="not_applicable",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        op.f("ck_worker_attendance_overtime_status"),
        "worker_attendance",
        "overtime_status IN ('not_applicable', 'approved', 'pending_hr')",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_worker_attendance_overtime_status"),
        "worker_attendance",
        type_="check",
    )
    op.drop_column("worker_attendance", "overtime_status")
