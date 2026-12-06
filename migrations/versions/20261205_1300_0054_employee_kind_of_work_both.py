"""an employee's kind of work may be both office and site

Revision ID: 0054
Revises: 0053
Create Date: 2026-12-05 13:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0054"
down_revision: str | None = "0053"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "DO $$ BEGIN "
        "ALTER TABLE employees DROP CONSTRAINT ck_employees_worker_kind; "
        "EXCEPTION WHEN undefined_object THEN NULL; END $$"
    )
    op.execute("ALTER TABLE employees DROP CONSTRAINT IF EXISTS ck_employees_worker_kind")
    op.execute(
        "ALTER TABLE employees ADD CONSTRAINT ck_employees_worker_kind "
        "CHECK (worker_kind IN ('office', 'site', 'both'))"
    )


def downgrade() -> None:
    # Anyone recorded as 'both' must be changed to 'office' or 'site' first, or this fails.
    op.execute("ALTER TABLE employees DROP CONSTRAINT ck_employees_worker_kind")
    op.execute(
        "ALTER TABLE employees ADD CONSTRAINT ck_employees_worker_kind "
        "CHECK (worker_kind IN ('office', 'site'))"
    )
