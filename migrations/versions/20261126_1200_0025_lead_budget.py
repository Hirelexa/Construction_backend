"""lead budget: what the buyer can spend, in rupees

Revision ID: 0025
Revises: 0024
Create Date: 2026-11-26 12:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0025"
down_revision: str | None = "0024_assets"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE leads ADD COLUMN budget numeric(14, 2)")
    op.execute(
        "ALTER TABLE leads ADD CONSTRAINT ck_leads_budget "
        "CHECK (budget IS NULL OR (budget > 0 AND budget <= 10000000000))"
    )
    # Segments such as "budget above 1 Cr" filter on it within a project.
    op.execute(
        "CREATE INDEX ix_leads_budget ON leads (project_id, budget) WHERE budget IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX ix_leads_budget")
    op.execute("ALTER TABLE leads DROP COLUMN budget")
