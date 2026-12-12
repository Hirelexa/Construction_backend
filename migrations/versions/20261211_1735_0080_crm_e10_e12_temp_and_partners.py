"""E10 & E12: AI Lead Temperature Engine, temperature history, and partner commissions.

Revision ID: 0080
Revises: 0079
Create Date: 2026-12-11 17:35:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0080"
down_revision: str | None = "0079"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # --- E10: AI Lead Temperature Engine (0-100) ---
    op.add_column(
        "lead_scoring_models",
        sa.Column(
            "dimension_weights",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text(
                "jsonb_build_object('purchase_intent', 25, 'budget_fit', 20, "
                "'site_visit', 20, 'engagement', 15, 'timeline', 10, 'decision_readiness', 10)"
            ),
            nullable=False,
        ),
    )
    op.add_column(
        "leads",
        sa.Column("temperature_score", sa.SmallInteger(), server_default="0", nullable=False),
    )
    op.add_column(
        "leads",
        sa.Column("temperature_band", sa.String(length=10), server_default="Cold", nullable=False),
    )
    op.add_column(
        "leads",
        sa.Column(
            "score_factors",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )

    op.create_table(
        "lead_temperature_history",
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
            "lead_id",
            sa.Uuid(),
            sa.ForeignKey("leads.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("previous_score", sa.SmallInteger(), nullable=False),
        sa.Column("new_score", sa.SmallInteger(), nullable=False),
        sa.Column("previous_band", sa.String(length=10), nullable=False),
        sa.Column("new_band", sa.String(length=10), nullable=False),
        sa.Column("trigger_source", sa.String(length=20), server_default="auto", nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "factor_delta",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "changed_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index("ix_lead_temp_history_lead", "lead_temperature_history", ["lead_id", "created_at"])

    # --- E12 / S28: Channel Partners Lead Protection & Commissions Ledger ---
    op.add_column(
        "partners",
        sa.Column("lead_protection_days", sa.Integer(), server_default="30", nullable=False),
    )
    op.create_table(
        "partner_commissions",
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
            "partner_id",
            sa.Uuid(),
            sa.ForeignKey("partners.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("booking_id", sa.Uuid(), nullable=True),
        sa.Column("rule_id", sa.Uuid(), nullable=True),
        sa.Column("tranche_id", sa.Uuid(), nullable=True),
        sa.Column("gross_amount", sa.Numeric(14, 2), server_default="0", nullable=False),
        sa.Column("tds_amount", sa.Numeric(14, 2), server_default="0", nullable=False),
        sa.Column("gst_amount", sa.Numeric(14, 2), server_default="0", nullable=False),
        sa.Column("net_payable", sa.Numeric(14, 2), server_default="0", nullable=False),
        sa.Column("status", sa.String(length=24), server_default="accrued", nullable=False),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index("ix_partner_commissions_partner", "partner_commissions", ["partner_id"])


def downgrade() -> None:
    op.drop_index("ix_partner_commissions_partner", table_name="partner_commissions")
    op.drop_table("partner_commissions")
    op.drop_column("partners", "lead_protection_days")
    op.drop_index("ix_lead_temp_history_lead", table_name="lead_temperature_history")
    op.drop_table("lead_temperature_history")
    op.drop_column("leads", "score_factors")
    op.drop_column("leads", "temperature_band")
    op.drop_column("leads", "temperature_score")
    op.drop_column("lead_scoring_models", "dimension_weights")
