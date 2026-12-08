"""contractor worker replacement requests

A contractor asks to take a deployed worker off a work order, optionally naming the worker who
takes their place. HR decides; approving ends the old allocation and starts the new one.
Row level security like every other HRMS table.

Revision ID: 0067
Revises: 0066
Create Date: 2026-12-09 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0067"
down_revision: str | None = "0066"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "worker_replacements"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("contractor_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("work_order_id", sa.Uuid(), nullable=False),
        sa.Column("allocation_id", sa.Uuid(), nullable=False),
        sa.Column("worker_id", sa.Uuid(), nullable=False),
        sa.Column("substitute_worker_id", sa.Uuid(), nullable=True),
        sa.Column("reason_code", sa.String(length=20), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("needed_from", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=12), server_default="requested", nullable=False),
        sa.Column("requested_by_account", sa.Uuid(), nullable=False),
        sa.Column("decided_by_account", sa.Uuid(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_note", sa.String(length=300), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(
            "status IN ('requested', 'approved', 'rejected', 'cancelled')",
            name=op.f("ck_worker_replacements_status"),
        ),
        sa.CheckConstraint(
            "reason_code IN ('absconded', 'unfit', 'performance', 'resigned', 'medical', 'other')",
            name=op.f("ck_worker_replacements_reason_code"),
        ),
        sa.CheckConstraint(
            "substitute_worker_id IS NULL OR substitute_worker_id <> worker_id",
            name=op.f("ck_worker_replacements_different_workers"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_worker_replacements_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["contractor_id", "organization_id"],
            ["labour_contractors.id", "labour_contractors.organization_id"],
            name="fk_worker_replacements_contractor_id_labour_contractors",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["worker_id", "organization_id"],
            ["contractor_workers.id", "contractor_workers.organization_id"],
            name="fk_worker_replacements_worker_id_contractor_workers",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["substitute_worker_id", "organization_id"],
            ["contractor_workers.id", "contractor_workers.organization_id"],
            name="fk_worker_replacements_substitute_worker_id_contractor_workers",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["allocation_id", "organization_id"],
            ["worker_allocations.id", "worker_allocations.organization_id"],
            name="fk_worker_replacements_allocation_id_worker_allocations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["work_order_id", "organization_id"],
            ["contractor_work_orders.id", "contractor_work_orders.organization_id"],
            name="fk_worker_replacements_work_order_id_contractor_work_orders",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_replacements")),
        sa.UniqueConstraint(
            "id", "organization_id", name="uq_worker_replacements_id_organization_id"
        ),
    )
    op.create_index(
        "ix_worker_replacements_organization_id", TABLE, ["organization_id"], unique=False
    )
    op.create_index(
        "ix_worker_replacements_contractor", TABLE, ["contractor_id", "status"], unique=False
    )
    op.create_index(
        "uq_worker_replacements_open",
        TABLE,
        ["allocation_id"],
        unique=True,
        postgresql_where=sa.text("status = 'requested'"),
    )
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {TABLE}_tenant ON {TABLE} "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )


def downgrade() -> None:
    op.execute(f"DROP POLICY IF EXISTS {TABLE}_tenant ON {TABLE}")
    op.drop_index("uq_worker_replacements_open", table_name=TABLE)
    op.drop_index("ix_worker_replacements_contractor", table_name=TABLE)
    op.drop_index("ix_worker_replacements_organization_id", table_name=TABLE)
    op.drop_table(TABLE)
