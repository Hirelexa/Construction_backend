"""rename the built-in lead source "AI chatbot" to "Website chatbot"

Revision ID: 0038
Revises: 0037
Create Date: 2026-11-28 09:00:00

The source is the chatbot on the project's website. Organizations that already have the source
keep its leads, only the name changes. An organization that already made its own "Website chatbot"
source is left alone so the unique name is not broken.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0038"
down_revision: str | None = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        UPDATE lead_sources s SET name = 'Website chatbot'
        WHERE s.name = 'AI chatbot'
          AND NOT EXISTS (
            SELECT 1 FROM lead_sources o
            WHERE o.organization_id = s.organization_id AND o.name = 'Website chatbot'
          )
    """)


def downgrade() -> None:
    op.execute("""
        UPDATE lead_sources s SET name = 'AI chatbot'
        WHERE s.name = 'Website chatbot'
          AND s.kind = 'built_in'
          AND NOT EXISTS (
            SELECT 1 FROM lead_sources o
            WHERE o.organization_id = s.organization_id AND o.name = 'AI chatbot'
          )
    """)
