"""marketing assets and spend attachments max size 10mb

Revision ID: 0044
Revises: 0043
Create Date: 2026-11-30 16:05:00

Increases the max upload file size from 5 MB (5242880 bytes) to 10 MB (10485760 bytes)
for both marketing assets and spend attachments.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0044"
down_revision: str | None = "0043"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE marketing_assets DROP CONSTRAINT ck_marketing_assets_size_bytes")
    op.execute(
        "ALTER TABLE marketing_assets ADD CONSTRAINT ck_marketing_assets_size_bytes "
        "CHECK (size_bytes > 0 AND size_bytes <= 10485760)"
    )
    op.execute("ALTER TABLE spend_attachments DROP CONSTRAINT ck_spend_attachments_size_bytes")
    op.execute(
        "ALTER TABLE spend_attachments ADD CONSTRAINT ck_spend_attachments_size_bytes "
        "CHECK (size_bytes > 0 AND size_bytes <= 10485760)"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE spend_attachments DROP CONSTRAINT ck_spend_attachments_size_bytes")
    op.execute(
        "ALTER TABLE spend_attachments ADD CONSTRAINT ck_spend_attachments_size_bytes "
        "CHECK (size_bytes > 0 AND size_bytes <= 5242880)"
    )
    op.execute("ALTER TABLE marketing_assets DROP CONSTRAINT ck_marketing_assets_size_bytes")
    op.execute(
        "ALTER TABLE marketing_assets ADD CONSTRAINT ck_marketing_assets_size_bytes "
        "CHECK (size_bytes > 0 AND size_bytes <= 5242880)"
    )
