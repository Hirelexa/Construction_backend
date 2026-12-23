"""demand letters: who raised them, the stage they ask for, and their own number series

Demand letters were numbered by counting the letters of the project, so two raised at once got the
same number. They now take it from ``finance_counters``, like invoices and receipts: a new counter
kind ``demand``, one series (``all``) per project that never starts again. It starts from the highest
number already used, not from the count.

``created_by`` keeps who raised a letter by hand (none for an automatic one, and for every letter
from before this migration), so that someone else reviews it. ``booking_milestone_id`` is the stage
of the booking's own payment schedule the letter asks for.

Existing CRM Project manager roles get what approving a billing batch or a refund needs. New
organizations have had it in this role since 0120; organizations from before it did not, so only an
Administrator could approve there. Checked against the code (``rcv_router``, ``rcv_billing`` and
``rcv_credit``):

- a batch: ``finance:view`` to open it, ``billing:action`` for the actions route, ``billing:approve``
  and ``finance:invoice`` to approve, return or reject;
- a refund: ``refunds:view`` to open it, ``refunds:action`` for the actions route and
  ``refunds:approve`` to approve or reject. ``refunds:action`` also records the settlement and the
  bank match of a refund that is already approved; the route has no narrower key.

Submitting, issuing and creating are not granted.

Rollback: the columns, the ``demand`` counters and the wider check go. The permissions stay:
organizations created after 0120 hold the same keys from their setup, so a downgrade cannot tell
the two apart.

Revision ID: 0130
Revises: 0129
Create Date: 2026-12-23 15:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0130"
down_revision: str | None = "0129a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# A snapshot, on purpose: a migration must not change meaning when the code changes later.
PERMISSIONS = (
    "finance:view",
    "finance:invoice",
    "billing:action",
    "billing:approve",
    "refunds:view",
    "refunds:action",
    "refunds:approve",
)

GRANT = sa.text(
    "INSERT INTO module_role_permissions (role_id, permission) "
    "SELECT r.id, :permission FROM module_roles r "
    "WHERE r.module_id = 'crm' AND r.name = 'Project manager' "
    "ON CONFLICT DO NOTHING"
)

# finance_demand_letters has no row level security (0086); these do.
FORCED = ("module_role_permissions", "module_roles", "finance_counters")


def _rls(force: bool) -> None:
    for table in FORCED:
        op.execute(f"ALTER TABLE {table} {'' if force else 'NO '}FORCE ROW LEVEL SECURITY")


def _counter_kinds(kinds: str) -> None:
    op.drop_constraint(op.f("ck_finance_counters_kind"), "finance_counters", type_="check")
    op.create_check_constraint(
        op.f("ck_finance_counters_kind"), "finance_counters", f"kind IN ({kinds})"
    )


def upgrade() -> None:
    _rls(False)
    # If a policy still applied, reading would fail here instead of silently finding nothing.
    op.execute("SET LOCAL row_security = off")

    op.add_column("finance_demand_letters", sa.Column("created_by", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_finance_demand_letters_created_by_users"),
        "finance_demand_letters",
        "users",
        ["created_by"],
        ["id"],
        ondelete="SET NULL",
    )
    op.add_column(
        "finance_demand_letters", sa.Column("booking_milestone_id", sa.Uuid(), nullable=True)
    )
    op.create_foreign_key(
        op.f("fk_finance_demand_letters_booking_milestone_id"),
        "finance_demand_letters",
        "booking_milestones",
        ["booking_milestone_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_finance_demand_letters_booking_milestone_id",
        "finance_demand_letters",
        ["booking_milestone_id"],
    )

    _counter_kinds("'invoice', 'receipt', 'demand'")
    op.execute(
        "INSERT INTO finance_counters (project_id, organization_id, kind, series, last_number) "
        "SELECT project_id, organization_id, 'demand', 'all', "
        "max(substring(letter_number FROM 4)::bigint) FROM finance_demand_letters "
        "WHERE letter_number ~ '^DL-[0-9]{1,18}$' GROUP BY project_id, organization_id"
    )

    bind = op.get_bind()
    for permission in PERMISSIONS:
        bind.execute(GRANT, {"permission": permission})
    _rls(True)


def downgrade() -> None:
    _rls(False)
    op.execute("SET LOCAL row_security = off")
    op.execute("DELETE FROM finance_counters WHERE kind = 'demand'")
    _counter_kinds("'invoice', 'receipt'")
    op.drop_index(
        "ix_finance_demand_letters_booking_milestone_id", table_name="finance_demand_letters"
    )
    op.drop_column("finance_demand_letters", "booking_milestone_id")
    op.drop_column("finance_demand_letters", "created_by")
    _rls(True)
