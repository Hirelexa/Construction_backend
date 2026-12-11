"""Create crm_domain_events_outbox and seed E1 department role permissions.

Revision ID: 0073
Revises: 0072
Create Date: 2026-12-11 16:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0073"
down_revision: str | None = "0072"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "crm_domain_events_outbox",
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
            nullable=True,
        ),
        sa.Column("event_type", sa.String(length=80), nullable=False),
        sa.Column("entity_type", sa.String(length=60), nullable=False),
        sa.Column("entity_id", sa.Uuid(), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("status", sa.String(length=24), server_default="pending", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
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
        "ix_crm_domain_events_outbox_org", "crm_domain_events_outbox", ["organization_id"]
    )
    op.create_index(
        "ix_crm_domain_events_outbox_event_type", "crm_domain_events_outbox", ["event_type"]
    )
    op.create_index(
        "ix_crm_outbox_pending",
        "crm_domain_events_outbox",
        ["status", "next_attempt_at"],
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("ix_crm_outbox_pending", table_name="crm_domain_events_outbox", if_exists=True)
    op.drop_index(
        "ix_crm_domain_events_outbox_event_type",
        table_name="crm_domain_events_outbox",
        if_exists=True,
    )
    op.drop_index(
        "ix_crm_domain_events_outbox_org", table_name="crm_domain_events_outbox", if_exists=True
    )
    op.drop_table("crm_domain_events_outbox")
