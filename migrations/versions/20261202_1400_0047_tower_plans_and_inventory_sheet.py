"""tower payment plans with stage dates, and the owner share of a flat

Revision ID: 0047
Revises: 0046
Create Date: 2026-12-02 14:00:00

Each tower follows its own construction-linked plan (its slab counts differ), and every stage has
an estimated end date and, once reached, the day it was completed: a booking made after a stage
was completed is billed for it at once. A booking's milestones remember the plan they came from,
so completing a stage reaches every booking on that plan. A flat records whose share it is under
the development agreement (the landowners' or the developer's).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0047"
down_revision: str | None = "0046"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE payment_plans "
        "ADD COLUMN tower_id uuid, "
        "ADD CONSTRAINT fk_payment_plans_tower_id_towers FOREIGN KEY (tower_id, organization_id) "
        "REFERENCES towers (id, organization_id) ON DELETE CASCADE"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_payment_plans_one_per_tower ON payment_plans (tower_id) "
        "WHERE tower_id IS NOT NULL AND is_active"
    )
    op.execute(
        "ALTER TABLE payment_plan_milestones "
        "ADD COLUMN expected_on date, ADD COLUMN completed_on date"
    )
    op.execute(
        "ALTER TABLE booking_milestones "
        "ADD COLUMN plan_id uuid, ADD COLUMN expected_on date, "
        "ADD CONSTRAINT fk_booking_milestones_plan_id_payment_plans FOREIGN KEY "
        "(plan_id, organization_id) REFERENCES payment_plans (id, organization_id)"
    )
    op.execute(
        "CREATE INDEX ix_booking_milestones_plan ON booking_milestones (plan_id, name) "
        "WHERE plan_id IS NOT NULL AND completed_at IS NULL"
    )
    op.execute(
        "ALTER TABLE units ADD COLUMN allocation varchar(12), "
        "ADD CONSTRAINT ck_units_allocation CHECK (allocation IN ('landowner', 'developer'))"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE units DROP CONSTRAINT ck_units_allocation, DROP COLUMN allocation")
    op.execute("DROP INDEX ix_booking_milestones_plan")
    op.execute(
        "ALTER TABLE booking_milestones "
        "DROP CONSTRAINT fk_booking_milestones_plan_id_payment_plans, "
        "DROP COLUMN expected_on, DROP COLUMN plan_id"
    )
    op.execute(
        "ALTER TABLE payment_plan_milestones DROP COLUMN completed_on, DROP COLUMN expected_on"
    )
    op.execute("DROP INDEX uq_payment_plans_one_per_tower")
    op.execute(
        "ALTER TABLE payment_plans DROP CONSTRAINT fk_payment_plans_tower_id_towers, "
        "DROP COLUMN tower_id"
    )
