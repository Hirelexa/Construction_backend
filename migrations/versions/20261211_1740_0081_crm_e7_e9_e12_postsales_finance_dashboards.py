"""E7, E9 & E12: Post-sales booking workflow, snags, demand letters, reminders.

Revision ID: 0086
Revises: 0085
Create Date: 2026-12-11 17:40:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0086"
down_revision: str | None = "0085"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # --- E7 S16 & S17: 11-step booking workflow, AOS/Sale Deed, Handover ---
    op.execute("ALTER TABLE bookings NO FORCE ROW LEVEL SECURITY")
    op.add_column(
        "bookings",
        sa.Column("workflow_step", sa.String(length=40), server_default="temp_reserve", nullable=False),
    )
    op.add_column(
        "bookings",
        sa.Column(
            "booking_approval_status", sa.String(length=24), server_default="pending", nullable=False
        ),
    )
    op.add_column(
        "bookings",
        sa.Column("approved_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )
    op.add_column("bookings", sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "bookings", sa.Column("aos_registered_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("bookings", sa.Column("aos_document_number", sa.String(length=80), nullable=True))
    op.add_column(
        "bookings", sa.Column("sale_deed_registered_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("bookings", sa.Column("sale_deed_number", sa.String(length=80), nullable=True))
    op.add_column(
        "bookings", sa.Column("handover_completed_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "bookings",
        sa.Column(
            "handover_checklist",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.execute("ALTER TABLE bookings FORCE ROW LEVEL SECURITY")

    # --- E7 S18: Customer Requests, Snags & Complaints SLA ---
    op.create_table(
        "customer_snags",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "project_id",
            sa.Uuid(),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "booking_id",
            sa.Uuid(),
            sa.ForeignKey("bookings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "customer_id",
            sa.Uuid(),
            sa.ForeignKey("customers.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "unit_id",
            sa.Uuid(),
            sa.ForeignKey("units.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("category", sa.String(length=24), server_default="snag", nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("priority", sa.String(length=16), server_default="medium", nullable=False),
        sa.Column("status", sa.String(length=24), server_default="open", nullable=False),
        sa.Column("sla_due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "assigned_to", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolution_notes", sa.Text(), nullable=True),
        sa.Column(
            "created_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index("ix_customer_snags_project_status", "customer_snags", ["project_id", "status"])
    op.create_index("ix_customer_snags_booking", "customer_snags", ["booking_id"])

    # --- E9 S21: Automated Milestone-to-Demand Letters ---
    op.create_table(
        "finance_demand_letters",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "project_id",
            sa.Uuid(),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "booking_id",
            sa.Uuid(),
            sa.ForeignKey("bookings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "milestone_id",
            sa.Uuid(),
            sa.ForeignKey("unit_milestones.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "invoice_id",
            sa.Uuid(),
            sa.ForeignKey("invoices.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("letter_number", sa.String(length=40), nullable=False),
        sa.Column("milestone_name", sa.String(length=160), nullable=False),
        sa.Column("amount_due", sa.Numeric(14, 2), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=20), server_default="draft", nullable=False),
        sa.Column(
            "reviewed_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("bank_disbursal_pack_url", sa.String(length=500), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("project_id", "letter_number", name="uq_demand_letter_proj_num"),
    )
    op.create_index(
        "ix_finance_demand_letters_project_status", "finance_demand_letters", ["project_id", "status"]
    )

    # --- E9 S22: Configurable Payment Reminder Rules & Logs ---
    op.create_table(
        "finance_payment_reminder_rules",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "project_id",
            sa.Uuid(),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("stage", sa.String(length=24), nullable=False),
        sa.Column("offset_days", sa.Integer(), server_default="0", nullable=False),
        sa.Column("channel", sa.String(length=20), server_default="whatsapp", nullable=False),
        sa.Column("template_body", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_finance_reminder_rules_project", "finance_payment_reminder_rules", ["project_id"]
    )

    op.create_table(
        "finance_payment_reminder_logs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "project_id",
            sa.Uuid(),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "invoice_id",
            sa.Uuid(),
            sa.ForeignKey("invoices.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "booking_id",
            sa.Uuid(),
            sa.ForeignKey("bookings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "rule_id",
            sa.Uuid(),
            sa.ForeignKey("finance_payment_reminder_rules.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("stage", sa.String(length=24), nullable=False),
        sa.Column("channel", sa.String(length=20), nullable=False),
        sa.Column("status", sa.String(length=20), server_default="sent", nullable=False),
        sa.Column(
            "sent_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_finance_reminder_logs_project", "finance_payment_reminder_logs", ["project_id"]
    )


def downgrade() -> None:
    op.drop_index(
        "ix_finance_reminder_logs_project",
        table_name="finance_payment_reminder_logs",
        if_exists=True,
    )
    op.drop_table("finance_payment_reminder_logs")
    op.drop_index(
        "ix_finance_reminder_rules_project",
        table_name="finance_payment_reminder_rules",
        if_exists=True,
    )
    op.drop_table("finance_payment_reminder_rules")
    op.drop_index(
        "ix_finance_demand_letters_project_status",
        table_name="finance_demand_letters",
        if_exists=True,
    )
    op.drop_table("finance_demand_letters")
    op.drop_index("ix_customer_snags_booking", table_name="customer_snags", if_exists=True)
    op.drop_index("ix_customer_snags_project_status", table_name="customer_snags", if_exists=True)
    op.drop_table("customer_snags")

    for col in (
        "handover_checklist",
        "handover_completed_at",
        "sale_deed_number",
        "sale_deed_registered_at",
        "aos_document_number",
        "aos_registered_at",
        "approved_at",
        "approved_by",
        "booking_approval_status",
        "workflow_step",
    ):
        op.drop_column("bookings", col)
