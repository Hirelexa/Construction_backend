"""marketing assets belong to a channel

Revision ID: 0034
Revises: 0033
Create Date: 2026-11-26 21:00:00

Each channel (Hoardings, Google Ads, ...) keeps its own brochures and images. ``source_id`` is null
for the project-wide assets uploaded before channels had their own.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0034"
down_revision: str | None = "0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE marketing_assets ADD COLUMN source_id uuid")
    op.execute("""
        ALTER TABLE marketing_assets
          ADD CONSTRAINT fk_marketing_assets_source_id_lead_sources
          FOREIGN KEY (source_id, organization_id)
          REFERENCES lead_sources (id, organization_id) ON DELETE RESTRICT""")
    op.execute(
        "CREATE INDEX ix_marketing_assets_source_created "
        "ON marketing_assets (source_id, created_at DESC, id DESC) "
        "WHERE deleted_at IS NULL AND source_id IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX ix_marketing_assets_source_created")
    op.execute(
        "ALTER TABLE marketing_assets DROP CONSTRAINT fk_marketing_assets_source_id_lead_sources"
    )
    op.execute("ALTER TABLE marketing_assets DROP COLUMN source_id")
