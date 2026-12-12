"""manpower plans, manpower requisitions and worker transfers

HR plans the headcount each trade needs per project or site (HR-WFM-001), site managers ask for
more workers (SITE-006) and move deployed workers between sites or work orders (SITE-007). Row
level security like every other HRMS table.

Revision ID: 0079
Revises: 0078
Create Date: 2026-12-10 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

TABLES = ("manpower_plans", "manpower_requisitions", "worker_transfers")

revision: str = "0079"
down_revision: str | None = "0078"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "manpower_plans",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("work_site_id", sa.Uuid(), nullable=True),
        sa.Column("activity_id", sa.Uuid(), nullable=True),
        sa.Column("trade_id", sa.Uuid(), nullable=False),
        sa.Column("skill_level", sa.String(length=30), nullable=True),
        sa.Column("required_count", sa.Integer(), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("shift_id", sa.Uuid(), nullable=True),
        sa.Column("estimated_daily_cost", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("status", sa.String(length=12), server_default="active", nullable=False),
        sa.Column("created_by_account", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("status IN ('active', 'closed')", name=op.f("ck_manpower_plans_status")),
        sa.CheckConstraint(
            "end_date IS NULL OR end_date >= start_date", name=op.f("ck_manpower_plans_date_order")
        ),
        sa.CheckConstraint(
            "estimated_daily_cost IS NULL OR estimated_daily_cost >= 0",
            name=op.f("ck_manpower_plans_estimated_cost"),
        ),
        sa.CheckConstraint("required_count > 0", name=op.f("ck_manpower_plans_required_count")),
        sa.ForeignKeyConstraint(
            ["activity_id", "organization_id"],
            ["construction_activities.id", "construction_activities.organization_id"],
            name="fk_manpower_plans_activity_id_construction_activities",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_manpower_plans_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_manpower_plans_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["shift_id", "organization_id"],
            ["hrms_shifts.id", "hrms_shifts.organization_id"],
            name="fk_manpower_plans_shift_id_hrms_shifts",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["trade_id", "organization_id"],
            ["trades.id", "trades.organization_id"],
            name="fk_manpower_plans_trade_id_trades",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["work_site_id", "organization_id"],
            ["work_sites.id", "work_sites.organization_id"],
            name="fk_manpower_plans_work_site_id_work_sites",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_manpower_plans")),
        sa.UniqueConstraint("id", "organization_id", name="uq_manpower_plans_id_organization_id"),
    )
    op.create_index(
        "ix_manpower_plans_organization_id", "manpower_plans", ["organization_id"], unique=False
    )
    op.create_index(
        "ix_manpower_plans_project_id", "manpower_plans", ["project_id", "status"], unique=False
    )
    op.create_table(
        "manpower_requisitions",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("work_site_id", sa.Uuid(), nullable=False),
        sa.Column("activity_id", sa.Uuid(), nullable=True),
        sa.Column("trade_id", sa.Uuid(), nullable=False),
        sa.Column("skill_level", sa.String(length=30), nullable=True),
        sa.Column("required_count", sa.Integer(), nullable=False),
        sa.Column("needed_from", sa.Date(), nullable=False),
        sa.Column("duration_days", sa.Integer(), nullable=False),
        sa.Column("priority", sa.String(length=10), server_default="medium", nullable=False),
        sa.Column(
            "fulfillment_mode", sa.String(length=12), server_default="undecided", nullable=False
        ),
        sa.Column("justification", sa.String(length=500), nullable=False),
        sa.Column("status", sa.String(length=12), server_default="pending", nullable=False),
        sa.Column("requested_by_account", sa.Uuid(), nullable=False),
        sa.Column("decided_by_account", sa.Uuid(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_note", sa.String(length=300), nullable=True),
        sa.Column("fulfilled_by_account", sa.Uuid(), nullable=True),
        sa.Column("fulfilled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "fulfillment_mode IN ('employee', 'contractor', 'undecided')",
            name=op.f("ck_manpower_requisitions_fulfillment_mode"),
        ),
        sa.CheckConstraint(
            "priority IN ('low', 'medium', 'high', 'urgent')",
            name=op.f("ck_manpower_requisitions_priority"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'fulfilled', 'cancelled')",
            name=op.f("ck_manpower_requisitions_status"),
        ),
        sa.CheckConstraint(
            "duration_days > 0", name=op.f("ck_manpower_requisitions_duration_days")
        ),
        sa.CheckConstraint(
            "required_count > 0", name=op.f("ck_manpower_requisitions_required_count")
        ),
        sa.ForeignKeyConstraint(
            ["activity_id", "organization_id"],
            ["construction_activities.id", "construction_activities.organization_id"],
            name="fk_manpower_requisitions_activity_id_construction_activities",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_manpower_requisitions_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_manpower_requisitions_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["trade_id", "organization_id"],
            ["trades.id", "trades.organization_id"],
            name="fk_manpower_requisitions_trade_id_trades",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["work_site_id", "organization_id"],
            ["work_sites.id", "work_sites.organization_id"],
            name="fk_manpower_requisitions_work_site_id_work_sites",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_manpower_requisitions")),
        sa.UniqueConstraint(
            "id", "organization_id", name="uq_manpower_requisitions_id_organization_id"
        ),
    )
    op.create_index(
        "ix_manpower_requisitions_organization_id",
        "manpower_requisitions",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_manpower_requisitions_project_status",
        "manpower_requisitions",
        ["project_id", "status"],
        unique=False,
    )
    op.create_table(
        "worker_transfers",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("worker_id", sa.Uuid(), nullable=False),
        sa.Column("from_allocation_id", sa.Uuid(), nullable=False),
        sa.Column("to_allocation_id", sa.Uuid(), nullable=True),
        sa.Column("from_project_id", sa.Uuid(), nullable=False),
        sa.Column("to_project_id", sa.Uuid(), nullable=False),
        sa.Column("from_site_id", sa.Uuid(), nullable=False),
        sa.Column("to_site_id", sa.Uuid(), nullable=False),
        sa.Column("to_work_order_id", sa.Uuid(), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("status", sa.String(length=12), server_default="requested", nullable=False),
        sa.Column("requested_by_account", sa.Uuid(), nullable=False),
        sa.Column("decided_by_account", sa.Uuid(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_note", sa.String(length=300), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('requested', 'approved', 'rejected', 'cancelled')",
            name=op.f("ck_worker_transfers_status"),
        ),
        sa.ForeignKeyConstraint(
            ["from_allocation_id", "organization_id"],
            ["worker_allocations.id", "worker_allocations.organization_id"],
            name="fk_worker_transfers_from_allocation_id_worker_allocations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["from_project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_worker_transfers_from_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["from_site_id", "organization_id"],
            ["work_sites.id", "work_sites.organization_id"],
            name="fk_worker_transfers_from_site_id_work_sites",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_worker_transfers_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["to_allocation_id", "organization_id"],
            ["worker_allocations.id", "worker_allocations.organization_id"],
            name="fk_worker_transfers_to_allocation_id_worker_allocations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["to_project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_worker_transfers_to_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["to_site_id", "organization_id"],
            ["work_sites.id", "work_sites.organization_id"],
            name="fk_worker_transfers_to_site_id_work_sites",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["to_work_order_id", "organization_id"],
            ["contractor_work_orders.id", "contractor_work_orders.organization_id"],
            name="fk_worker_transfers_to_work_order_id_contractor_work_orders",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["worker_id", "organization_id"],
            ["contractor_workers.id", "contractor_workers.organization_id"],
            name="fk_worker_transfers_worker_id_contractor_workers",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_transfers")),
        sa.UniqueConstraint("id", "organization_id", name="uq_worker_transfers_id_organization_id"),
    )
    op.create_index(
        "ix_worker_transfers_organization_id", "worker_transfers", ["organization_id"], unique=False
    )
    op.create_index(
        "ix_worker_transfers_status",
        "worker_transfers",
        ["organization_id", "status"],
        unique=False,
    )
    op.create_index(
        "uq_worker_transfers_open",
        "worker_transfers",
        ["from_allocation_id"],
        unique=True,
        postgresql_where=sa.text("status = 'requested'"),
    )

    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} "
            "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
        )


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"DROP POLICY IF EXISTS {table}_tenant ON {table}")
    op.drop_index(
        "uq_worker_transfers_open",
        table_name="worker_transfers",
        postgresql_where=sa.text("status = 'requested'"),
    )
    op.drop_index("ix_worker_transfers_status", table_name="worker_transfers")
    op.drop_index("ix_worker_transfers_organization_id", table_name="worker_transfers")
    op.drop_table("worker_transfers")
    op.drop_index("ix_manpower_requisitions_project_status", table_name="manpower_requisitions")
    op.drop_index("ix_manpower_requisitions_organization_id", table_name="manpower_requisitions")
    op.drop_table("manpower_requisitions")
    op.drop_index("ix_manpower_plans_project_id", table_name="manpower_plans")
    op.drop_index("ix_manpower_plans_organization_id", table_name="manpower_plans")
    op.drop_table("manpower_plans")
