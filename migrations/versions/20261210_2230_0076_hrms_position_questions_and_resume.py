"""Add custom application_questions on positions and candidate resume/answers.

Revision ID: 0076
Revises: 0075
Create Date: 2026-12-10 22:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0076"
down_revision: str | None = "0075"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "positions",
        sa.Column(
            "application_questions",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "candidates",
        sa.Column(
            "answers",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column("candidates", sa.Column("resume_filename", sa.Text(), nullable=True))
    op.add_column("candidates", sa.Column("resume_content_type", sa.Text(), nullable=True))
    op.add_column("candidates", sa.Column("resume_data", sa.LargeBinary(), nullable=True))
    op.add_column(
        "candidates",
        sa.Column(
            "file_attachments",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("candidates", "file_attachments")
    op.drop_column("candidates", "resume_data")
    op.drop_column("candidates", "resume_content_type")
    op.drop_column("candidates", "resume_filename")
    op.drop_column("candidates", "answers")
    op.drop_column("positions", "application_questions")
