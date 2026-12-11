"""E1 RBAC alignment marker (crm_domain_events_outbox created in 0074).

Revision ID: 0075
Revises: 0074
Create Date: 2026-12-11 16:35:00
"""

from collections.abc import Sequence

revision: str = "0075"
down_revision: str | None = "0074"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
