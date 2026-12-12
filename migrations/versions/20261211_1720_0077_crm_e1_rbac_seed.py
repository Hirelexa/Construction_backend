"""E1 RBAC alignment marker (crm_domain_events_outbox created in 0074).

Revision ID: 0082
Revises: 0081
Create Date: 2026-12-11 17:20:00
"""

from collections.abc import Sequence

revision: str = "0082"
down_revision: str | None = "0081"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
