"""let CommHub send free-text messages without a template

``ck_outreach_messages_template`` required a template on every channel but calls, which suits
campaign and outreach sends but made every free-text CommHub email, SMS or WhatsApp a 500. A call
still has no template; other channels need one unless the message is a CommHub send.

Revision ID: 0087
Revises: 0086
Create Date: 2026-12-12 12:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0087"
down_revision: str | None = "0086"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NAME = "ck_outreach_messages_template"


NEW = (
    "CASE WHEN channel = 'call' THEN template_id IS NULL "
    "ELSE template_id IS NOT NULL OR provider = 'commhub' END"
)
OLD = "(channel = 'call') = (template_id IS NULL)"


def upgrade() -> None:
    op.execute("ALTER TABLE outreach_messages NO FORCE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE outreach_messages DROP CONSTRAINT {NAME}")
    op.execute(f"ALTER TABLE outreach_messages ADD CONSTRAINT {NAME} CHECK ({NEW})")
    op.execute("ALTER TABLE outreach_messages FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    # Free-text CommHub messages cannot satisfy the old rule; remove them first.
    op.execute("ALTER TABLE outreach_messages NO FORCE ROW LEVEL SECURITY")
    op.execute("DELETE FROM outreach_messages WHERE channel <> 'call' AND template_id IS NULL")
    op.execute(f"ALTER TABLE outreach_messages DROP CONSTRAINT {NAME}")
    op.execute(f"ALTER TABLE outreach_messages ADD CONSTRAINT {NAME} CHECK ({OLD})")
    op.execute("ALTER TABLE outreach_messages FORCE ROW LEVEL SECURITY")
