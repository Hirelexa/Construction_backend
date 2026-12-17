"""an invitation can be for a channel partner's portal login

``invitations.partner_id`` names the partner a portal invitation is for. When the person accepts,
their new login is linked to that partner, so the partner does not wait for a second step. It is
a plain column, like ``contractor_id``: the link is checked against the invitation's organization
when it is used.

Revision ID: 0097
Revises: 0096
Create Date: 2026-12-18 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0097"
down_revision: str | None = "0096"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("invitations", sa.Column("partner_id", sa.Uuid(), nullable=True))


def downgrade() -> None:
    op.drop_column("invitations", "partner_id")
