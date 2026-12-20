"""readiness: gates people add, a verifier, and reviews in the activation history

readiness_gate_states gets ``custom`` (a gate someone added), its ``title`` and a ``verifier``.
activation_events gets the decision, status, notes and evidence a review carries, and two more
kinds: ``assessed`` (the readiness was evaluated) and ``review`` (written down by a person), plus
``created`` for the history's first line.

Revision ID: 0111
Revises: 0110
Create Date: 2026-12-19 19:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0111"
down_revision: str | None = "0110"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_KINDS = "'attested', 'withdrawn', 'requested', 'activated'"
NEW_KINDS = OLD_KINDS + ", 'assessed', 'review', 'created'"


def upgrade() -> None:
    op.add_column(
        "readiness_gate_states",
        sa.Column("custom", sa.Boolean(), server_default="false", nullable=False),
    )
    op.add_column("readiness_gate_states", sa.Column("title", sa.String(length=160), nullable=True))
    op.add_column(
        "readiness_gate_states", sa.Column("verifier", sa.String(length=120), nullable=True)
    )
    op.add_column("activation_events", sa.Column("decision", sa.String(length=120), nullable=True))
    op.add_column("activation_events", sa.Column("status", sa.String(length=20), nullable=True))
    op.add_column("activation_events", sa.Column("notes", sa.Text(), nullable=True))
    op.add_column("activation_events", sa.Column("evidence", sa.String(length=300), nullable=True))
    op.drop_constraint(op.f("ck_activation_events_kind"), "activation_events", type_="check")
    op.create_check_constraint(
        op.f("ck_activation_events_kind"), "activation_events", f"kind IN ({NEW_KINDS})"
    )
    op.create_check_constraint(
        op.f("ck_activation_events_status"),
        "activation_events",
        "status IS NULL OR status IN ('complete', 'ready', 'pending', 'blocked')",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_activation_events_status"), "activation_events", type_="check")
    op.drop_constraint(op.f("ck_activation_events_kind"), "activation_events", type_="check")
    op.execute("DELETE FROM activation_events WHERE kind IN ('assessed', 'review', 'created')")
    op.create_check_constraint(
        op.f("ck_activation_events_kind"), "activation_events", f"kind IN ({OLD_KINDS})"
    )
    for column in ("evidence", "notes", "status", "decision"):
        op.drop_column("activation_events", column)
    for column in ("verifier", "title", "custom"):
        op.drop_column("readiness_gate_states", column)
