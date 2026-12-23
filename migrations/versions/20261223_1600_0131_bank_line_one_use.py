"""bank lines used once, the day a refund was paid, and a bank account on investments

One bank statement line backs one receipt's clearance or one refund, never two. The database now
refuses a second use in each table (a partial unique index on ``bank_transaction_id``); the code also
checks the line against the other table and against the reconciliation matches before it is taken.

Before the indexes are built the migration looks for a line already used twice. If there is one it
stops and lists them, and changes nothing: a person decides which entry keeps the line, clears the
other's ``bank_transaction_id``, and runs the migration again.

``refund_requests.settled_on`` is the day the refund was paid. ``updated_at`` moves when the refund
is reconciled, so it cannot date the payment. Refunds already settled or reconciled get the project
date of their last change, the best the data holds.

``investments.bank_account_id`` is the account the money came into, one of the project's own accounts.
Existing investments have none.

Rollback: the indexes and the two columns go. The column values are lost.

Revision ID: 0131
Revises: 0130
Create Date: 2026-12-23 16:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0131"
down_revision: str | None = "0130"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = {"payment_submissions": "receipt clearance", "refund_requests": "refund"}


def _stop_on_reused_lines() -> None:
    bind = op.get_bind()
    problems: list[str] = []
    for table, what in TABLES.items():
        rows = bind.execute(
            sa.text(
                f"SELECT bank_transaction_id AS line, array_agg(id::text ORDER BY id) AS ids "  # noqa: S608
                f"FROM {table} WHERE bank_transaction_id IS NOT NULL "
                "GROUP BY bank_transaction_id HAVING count(*) > 1"
            )
        ).all()
        problems += [f"{what}s {', '.join(r.ids)} share bank line {r.line}" for r in rows]
    if problems:
        raise RuntimeError(
            "A bank line is used twice. Correct these, then run the migration again "
            "(clear bank_transaction_id on all but one entry of each): " + "; ".join(problems)
        )


def upgrade() -> None:
    _stop_on_reused_lines()
    op.execute(
        "CREATE UNIQUE INDEX uq_payment_submissions_bank_line ON payment_submissions "
        "(bank_transaction_id) WHERE bank_transaction_id IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_refund_requests_bank_line ON refund_requests "
        "(bank_transaction_id) WHERE bank_transaction_id IS NOT NULL"
    )

    op.add_column("refund_requests", sa.Column("settled_on", sa.Date(), nullable=True))
    op.execute(
        "UPDATE refund_requests r SET settled_on = (r.updated_at AT TIME ZONE p.timezone)::date "
        "FROM projects p WHERE p.id = r.project_id AND p.organization_id = r.organization_id "
        "AND r.status IN ('settled', 'reconciled')"
    )

    op.add_column("investments", sa.Column("bank_account_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_investments_bank_account_id_bank_accounts",
        "investments",
        "bank_accounts",
        ["bank_account_id", "project_id", "organization_id"],
        ["id", "project_id", "organization_id"],
    )


def downgrade() -> None:
    op.drop_constraint("fk_investments_bank_account_id_bank_accounts", "investments")
    op.drop_column("investments", "bank_account_id")
    op.drop_column("refund_requests", "settled_on")
    op.execute("DROP INDEX uq_refund_requests_bank_line")
    op.execute("DROP INDEX uq_payment_submissions_bank_line")
