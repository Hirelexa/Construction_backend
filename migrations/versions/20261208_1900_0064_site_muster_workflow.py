"""persist generated site muster rolls and their attendance snapshots

Revision ID: 0064
Revises: 0063
Create Date: 2026-12-08 19:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0064"
down_revision: str | None = "0063"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "site_muster_rolls",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("work_site_id", sa.Uuid(), nullable=False),
        sa.Column("contractor_id", sa.Uuid(), nullable=False),
        sa.Column("work_order_id", sa.Uuid(), nullable=False),
        sa.Column("shift_id", sa.Uuid(), nullable=False),
        sa.Column("work_date", sa.Date(), nullable=False),
        sa.Column("attendance_count", sa.Integer(), nullable=False),
        sa.Column("present_count", sa.Integer(), nullable=False),
        sa.Column("absent_count", sa.Integer(), nullable=False),
        sa.Column("half_day_count", sa.Integer(), nullable=False),
        sa.Column("total_payable_days", sa.Numeric(10, 1), nullable=False),
        sa.Column("total_regular_hours", sa.Numeric(12, 2), nullable=False),
        sa.Column("total_overtime_hours", sa.Numeric(12, 2), nullable=False),
        sa.Column("total_wage", sa.Numeric(14, 2), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default="draft",
            nullable=False,
        ),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("submitted_by", sa.Uuid(), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("verified_by", sa.Uuid(), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("locked_by", sa.Uuid(), nullable=True),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("returned_by", sa.Uuid(), nullable=True),
        sa.Column("returned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("return_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "status IN ('draft', 'submitted', 'hr_verified', 'returned', 'locked')",
            name=op.f("ck_site_muster_rolls_status"),
        ),
        sa.CheckConstraint(
            "attendance_count > 0", name=op.f("ck_site_muster_rolls_attendance_count_positive")
        ),
        sa.CheckConstraint(
            "total_payable_days >= 0", name=op.f("ck_site_muster_rolls_payable_days_nonnegative")
        ),
        sa.CheckConstraint(
            "total_regular_hours >= 0", name=op.f("ck_site_muster_rolls_regular_hours_nonnegative")
        ),
        sa.CheckConstraint(
            "total_overtime_hours >= 0",
            name=op.f("ck_site_muster_rolls_overtime_hours_nonnegative"),
        ),
        sa.CheckConstraint(
            "total_wage >= 0", name=op.f("ck_site_muster_rolls_total_wage_nonnegative")
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_site_muster_rolls_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_site_muster_rolls_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["work_site_id", "project_id", "organization_id"],
            ["work_sites.id", "work_sites.project_id", "work_sites.organization_id"],
            name=op.f("fk_site_muster_rolls_work_site_id_work_sites"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["contractor_id", "organization_id"],
            ["labour_contractors.id", "labour_contractors.organization_id"],
            name=op.f("fk_site_muster_rolls_contractor_id_labour_contractors"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["work_order_id", "project_id", "organization_id"],
            [
                "contractor_work_orders.id",
                "contractor_work_orders.project_id",
                "contractor_work_orders.organization_id",
            ],
            name=op.f("fk_site_muster_rolls_work_order_id_contractor_work_orders"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["shift_id", "organization_id"],
            ["hrms_shifts.id", "hrms_shifts.organization_id"],
            name=op.f("fk_site_muster_rolls_shift_id_hrms_shifts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_site_muster_rolls_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["submitted_by"],
            ["users.id"],
            name=op.f("fk_site_muster_rolls_submitted_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["verified_by"],
            ["users.id"],
            name=op.f("fk_site_muster_rolls_verified_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["locked_by"],
            ["users.id"],
            name=op.f("fk_site_muster_rolls_locked_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["returned_by"],
            ["users.id"],
            name=op.f("fk_site_muster_rolls_returned_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_site_muster_rolls")),
        sa.UniqueConstraint(
            "id", "organization_id", name="uq_site_muster_rolls_id_organization_id"
        ),
        sa.UniqueConstraint(
            "organization_id",
            "project_id",
            "work_site_id",
            "contractor_id",
            "work_order_id",
            "shift_id",
            "work_date",
            name="uq_site_muster_rolls_scope_date",
        ),
    )
    op.create_index(
        "ix_site_muster_rolls_organization_id",
        "site_muster_rolls",
        ["organization_id"],
    )
    op.create_index(
        "ix_site_muster_rolls_status_date",
        "site_muster_rolls",
        ["organization_id", "status", "work_date"],
    )
    op.create_table(
        "site_muster_roll_lines",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("muster_roll_id", sa.Uuid(), nullable=False),
        sa.Column("attendance_id", sa.Uuid(), nullable=False),
        sa.Column("attendance_code", sa.String(length=30), nullable=False),
        sa.Column("worker_id", sa.Uuid(), nullable=False),
        sa.Column("worker_code", sa.String(length=30), nullable=False),
        sa.Column("worker_name", sa.String(length=160), nullable=False),
        sa.Column("trade_id", sa.Uuid(), nullable=False),
        sa.Column("trade_name", sa.String(length=80), nullable=False),
        sa.Column("contractor_name", sa.String(length=160), nullable=False),
        sa.Column("work_order_no", sa.String(length=60), nullable=False),
        sa.Column("shift_name", sa.String(length=80), nullable=False),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("check_in_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("check_out_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("break_minutes", sa.SmallInteger(), nullable=True),
        sa.Column("payable_days", sa.Numeric(3, 1), nullable=False),
        sa.Column("regular_hours", sa.Numeric(5, 2), nullable=False),
        sa.Column("overtime_hours", sa.Numeric(5, 2), nullable=False),
        sa.Column("overtime_status", sa.String(length=20), nullable=False),
        sa.Column("daily_rate", sa.Numeric(14, 2), nullable=True),
        sa.Column("overtime_rate", sa.Numeric(14, 2), nullable=True),
        sa.Column("total_wage", sa.Numeric(14, 2), nullable=False),
        sa.CheckConstraint(
            "payable_days IN (0, 0.5, 1)",
            name=op.f("ck_site_muster_roll_lines_payable_days"),
        ),
        sa.CheckConstraint(
            "regular_hours >= 0 AND overtime_hours >= 0",
            name=op.f("ck_site_muster_roll_lines_hours_nonnegative"),
        ),
        sa.CheckConstraint(
            "total_wage >= 0",
            name=op.f("ck_site_muster_roll_lines_total_wage_nonnegative"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_site_muster_roll_lines_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["muster_roll_id", "organization_id"],
            ["site_muster_rolls.id", "site_muster_rolls.organization_id"],
            name=op.f("fk_site_muster_roll_lines_muster_roll_id_site_muster_rolls"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["attendance_id", "organization_id"],
            ["worker_attendance.id", "worker_attendance.organization_id"],
            name=op.f("fk_site_muster_roll_lines_attendance_id_worker_attendance"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["worker_id", "organization_id"],
            ["contractor_workers.id", "contractor_workers.organization_id"],
            name=op.f("fk_site_muster_roll_lines_worker_id_contractor_workers"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["trade_id", "organization_id"],
            ["trades.id", "trades.organization_id"],
            name=op.f("fk_site_muster_roll_lines_trade_id_trades"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_site_muster_roll_lines")),
        sa.UniqueConstraint(
            "organization_id",
            "attendance_id",
            name="uq_site_muster_line_attendance",
        ),
    )
    op.create_index(
        "ix_site_muster_roll_lines_roll",
        "site_muster_roll_lines",
        ["muster_roll_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_site_muster_roll_lines_roll", table_name="site_muster_roll_lines")
    op.drop_table("site_muster_roll_lines")
    op.drop_index("ix_site_muster_rolls_status_date", table_name="site_muster_rolls")
    op.drop_index("ix_site_muster_rolls_organization_id", table_name="site_muster_rolls")
    op.drop_table("site_muster_rolls")
