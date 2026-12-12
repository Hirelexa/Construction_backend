"""E2 & E3: Contact master, touchpoints, assignment rules, ad connections & versioned assets.

Revision ID: 0083
Revises: 0082
Create Date: 2026-12-11 17:25:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0083"
down_revision: str | None = "0082"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # --- E2 / S4: Unified Contact Master & Multi-Touch Attribution ---
    op.create_table(
        "crm_contacts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("primary_phone_e164", sa.String(length=20), nullable=False),
        sa.Column(
            "secondary_phones",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("email", postgresql.CITEXT(), nullable=True),
        sa.Column("full_name", sa.String(length=160), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("organization_id", "primary_phone_e164", name="uq_crm_contacts_org_phone"),
    )

    op.execute("ALTER TABLE leads NO FORCE ROW LEVEL SECURITY")
    op.add_column(
        "leads",
        sa.Column(
            "lead_owner_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.execute("UPDATE leads SET lead_owner_id = owner_id WHERE lead_owner_id IS NULL")
    op.create_index("ix_leads_lead_owner_id", "leads", ["lead_owner_id"])

    op.add_column(
        "leads",
        sa.Column(
            "contact_id",
            sa.Uuid(),
            sa.ForeignKey("crm_contacts.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "leads",
        sa.Column(
            "first_touch_source_id",
            sa.Uuid(),
            sa.ForeignKey("lead_sources.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "leads",
        sa.Column(
            "latest_touch_source_id",
            sa.Uuid(),
            sa.ForeignKey("lead_sources.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index("ix_leads_contact_id", "leads", ["contact_id"])
    op.execute("ALTER TABLE leads FORCE ROW LEVEL SECURITY")

    op.create_table(
        "lead_touchpoints",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "lead_id",
            sa.Uuid(),
            sa.ForeignKey("leads.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "contact_id",
            sa.Uuid(),
            sa.ForeignKey("crm_contacts.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "source_id",
            sa.Uuid(),
            sa.ForeignKey("lead_sources.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "sub_source_id",
            sa.Uuid(),
            sa.ForeignKey("lead_sub_sources.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("campaign_id", sa.Uuid(), nullable=True),
        sa.Column("partner_id", sa.Uuid(), nullable=True),
        sa.Column("touch_type", sa.String(length=24), server_default="latest", nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("arrived_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_lead_touchpoints_lead", "lead_touchpoints", ["lead_id", "arrived_at"])

    # --- E2 / S5: Assignment Rules & Members Extensions ---
    op.add_column(
        "lead_assignment_rules",
        sa.Column("rule_type", sa.String(length=24), server_default="round_robin", nullable=False),
    )
    op.add_column(
        "lead_assignment_rules",
        sa.Column(
            "working_hours",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "lead_assignment_rules",
        sa.Column("sla_minutes", sa.Integer(), server_default="30", nullable=False),
    )
    op.add_column(
        "lead_assignment_rules",
        sa.Column(
            "fallback_user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "lead_assignment_members",
        sa.Column("weight", sa.SmallInteger(), server_default="1", nullable=False),
    )
    op.add_column(
        "lead_assignment_members",
        sa.Column("is_available", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    )
    op.add_column(
        "lead_assignment_members",
        sa.Column("last_assigned_at", sa.DateTime(timezone=True), nullable=True),
    )

    # --- E3 / S6, S7, S8: Ad Connections, Versioned Assets & Intake Diagnostics ---
    op.create_table(
        "ad_channel_connections",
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
        sa.Column("platform", sa.String(length=40), nullable=False),
        sa.Column("account_ref", sa.String(length=160), nullable=False),
        sa.Column("status", sa.String(length=24), server_default="connected", nullable=False),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("credentials_encrypted", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_ad_channel_connections_project", "ad_channel_connections", ["project_id"])

    op.execute("ALTER TABLE marketing_assets NO FORCE ROW LEVEL SECURITY")
    op.add_column("marketing_assets", sa.Column("asset_group_id", sa.Uuid(), nullable=True))
    op.execute("UPDATE marketing_assets SET asset_group_id = id WHERE asset_group_id IS NULL")
    op.add_column("marketing_assets", sa.Column("title", sa.String(length=200), nullable=True))
    op.add_column(
        "marketing_assets",
        sa.Column("asset_type", sa.String(length=30), server_default="brochure", nullable=False),
    )
    op.add_column(
        "marketing_assets",
        sa.Column("version_number", sa.Integer(), server_default="1", nullable=False),
    )
    op.add_column(
        "marketing_assets",
        sa.Column("is_current", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    )
    op.add_column(
        "marketing_assets",
        sa.Column("approval_status", sa.String(length=24), server_default="approved", nullable=False),
    )
    op.add_column("marketing_assets", sa.Column("valid_from", sa.Date(), nullable=True))
    op.add_column("marketing_assets", sa.Column("valid_until", sa.Date(), nullable=True))
    op.add_column(
        "marketing_assets",
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_marketing_assets_group_current",
        "marketing_assets",
        ["project_id", "asset_group_id", "is_current"],
    )
    op.execute("ALTER TABLE marketing_assets FORCE ROW LEVEL SECURITY")

    op.add_column("lead_intake_events", sa.Column("latency_ms", sa.Integer(), nullable=True))
    op.add_column(
        "lead_intake_events", sa.Column("dedup_outcome", sa.String(length=30), nullable=True)
    )
    op.add_column(
        "lead_intake_events",
        sa.Column("signature_valid", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("lead_intake_events", "signature_valid")
    op.drop_column("lead_intake_events", "dedup_outcome")
    op.drop_column("lead_intake_events", "latency_ms")

    op.drop_index("ix_marketing_assets_group_current", table_name="marketing_assets")
    for col in (
        "archived_at",
        "valid_until",
        "valid_from",
        "approval_status",
        "is_current",
        "version_number",
        "asset_type",
        "title",
        "asset_group_id",
    ):
        op.drop_column("marketing_assets", col)

    op.drop_index("ix_ad_channel_connections_project", table_name="ad_channel_connections")
    op.drop_table("ad_channel_connections")

    op.drop_column("lead_assignment_members", "last_assigned_at")
    op.drop_column("lead_assignment_members", "is_available")
    op.drop_column("lead_assignment_members", "weight")
    op.drop_column("lead_assignment_rules", "fallback_user_id")
    op.drop_column("lead_assignment_rules", "sla_minutes")
    op.drop_column("lead_assignment_rules", "working_hours")
    op.drop_column("lead_assignment_rules", "rule_type")

    op.drop_index("ix_lead_touchpoints_lead", table_name="lead_touchpoints")
    op.drop_table("lead_touchpoints")

    op.drop_index("ix_leads_contact_id", table_name="leads")
    op.drop_column("leads", "latest_touch_source_id")
    op.drop_column("leads", "first_touch_source_id")
    op.drop_column("leads", "contact_id")
    op.drop_index("ix_leads_lead_owner_id", table_name="leads")
    op.drop_column("leads", "lead_owner_id")

    op.drop_table("crm_contacts")
