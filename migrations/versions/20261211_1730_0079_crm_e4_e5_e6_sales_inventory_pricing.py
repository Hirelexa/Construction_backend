"""E4, E5 & E6: Pre-sales qualification, site visit handoff, negotiations, and price configs.

Revision ID: 0084
Revises: 0083
Create Date: 2026-12-11 17:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0084"
down_revision: str | None = "0083"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # --- E4: Pre-Sales Qualification & Site Visit Lifecycle ---
    op.add_column("leads", sa.Column("qualification_notes", sa.Text(), nullable=True))
    op.add_column(
        "leads",
        sa.Column("loan_required", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column(
        "leads",
        sa.Column(
            "preferred_tower_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column("leads", sa.Column("disqualified_reason", sa.Text(), nullable=True))

    op.add_column(
        "lead_sources",
        sa.Column(
            "allow_direct_sales_bypass",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )

    op.add_column(
        "opportunities",
        sa.Column(
            "created_trigger",
            sa.String(length=30),
            server_default="manual",
            nullable=False,
        ),
    )

    op.execute("ALTER TABLE site_visits NO FORCE ROW LEVEL SECURITY")
    op.add_column(
        "site_visits",
        sa.Column(
            "opportunity_id",
            sa.Uuid(),
            sa.ForeignKey("opportunities.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "site_visits",
        sa.Column("visit_type", sa.String(length=20), server_default="first", nullable=False),
    )
    op.add_column(
        "site_visits",
        sa.Column("reschedule_count", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "site_visits", sa.Column("check_in_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "site_visits", sa.Column("check_out_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "site_visits",
        sa.Column(
            "check_in_meta",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column("site_visits", sa.Column("feedback_rating", sa.SmallInteger(), nullable=True))
    op.execute("ALTER TABLE site_visits FORCE ROW LEVEL SECURITY")

    # --- E5: Opportunity Negotiations ---
    op.create_table(
        "opportunity_negotiations",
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
            "opportunity_id",
            sa.Uuid(),
            sa.ForeignKey("opportunities.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("cost_sheet_id", sa.Uuid(), nullable=True),
        sa.Column("unit_id", sa.Uuid(), nullable=True),
        sa.Column(
            "requested_discount", sa.Numeric(14, 2), server_default="0", nullable=False
        ),
        sa.Column("approved_discount", sa.Numeric(14, 2), nullable=True),
        sa.Column("status", sa.String(length=24), server_default="pending", nullable=False),
        sa.Column(
            "approver_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index(
        "ix_opportunity_negotiations_opp", "opportunity_negotiations", ["opportunity_id"]
    )

    # --- E6: Unit Holds, Parking Level Pricing & Price Configuration Master ---
    op.add_column("units", sa.Column("blocked_reason", sa.Text(), nullable=True))
    op.add_column(
        "units", sa.Column("hold_ttl_hours", sa.Integer(), server_default="48", nullable=False)
    )
    op.add_column(
        "parking_slots",
        sa.Column("level_code", sa.String(length=20), server_default="B1", nullable=False),
    )
    op.add_column(
        "parking_slots",
        sa.Column("standard_price", sa.Numeric(14, 2), server_default="0", nullable=False),
    )

    op.create_table(
        "price_configurations",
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
        sa.Column("tower_id", sa.Uuid(), nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("effective_from", sa.Date(), server_default=sa.func.current_date(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("base_rate_per_sqft", sa.Numeric(12, 2), server_default="0", nullable=False),
        sa.Column("gst_percent", sa.Numeric(5, 2), server_default="5.00", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index("ix_price_configurations_project", "price_configurations", ["project_id"])

    op.create_table(
        "price_components",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "config_id",
            sa.Uuid(),
            sa.ForeignKey("price_configurations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("code", sa.String(length=40), nullable=False),
        sa.Column("label", sa.String(length=120), nullable=False),
        sa.Column("calc_type", sa.String(length=30), server_default="flat", nullable=False),
        sa.Column(
            "condition",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("rate_or_amount", sa.Numeric(14, 2), server_default="0", nullable=False),
        sa.Column("taxable", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("sort_order", sa.Integer(), server_default="0", nullable=False),
    )
    op.create_index("ix_price_components_config", "price_components", ["config_id"])


def downgrade() -> None:
    op.drop_index("ix_price_components_config", table_name="price_components")
    op.drop_table("price_components")
    op.drop_index("ix_price_configurations_project", table_name="price_configurations")
    op.drop_table("price_configurations")
    op.drop_column("parking_slots", "standard_price")
    op.drop_column("parking_slots", "level_code")
    op.drop_column("units", "hold_ttl_hours")
    op.drop_column("units", "blocked_reason")
    op.drop_index("ix_opportunity_negotiations_opp", table_name="opportunity_negotiations")
    op.drop_table("opportunity_negotiations")
    for col in (
        "feedback_rating",
        "check_in_meta",
        "check_out_at",
        "check_in_at",
        "reschedule_count",
        "visit_type",
        "opportunity_id",
    ):
        op.drop_column("site_visits", col)
    op.drop_column("opportunities", "created_trigger")
    op.drop_column("lead_sources", "allow_direct_sales_bypass")
    for col in ("disqualified_reason", "preferred_tower_ids", "loan_required", "qualification_notes"):
        op.drop_column("leads", col)
