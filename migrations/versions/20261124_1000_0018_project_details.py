"""project details: address, RERA number, launch and possession dates, and the status archived

Revision ID: 0018
Revises: 0017
Create Date: 2026-11-24 10:00:00

A company starts with no project and its Administrator sets one up from the app, so a project now
carries the details a buyer or a regulator asks for (all optional) and can be archived instead of
deleted once it holds data.

Downgrade: ``archived`` does not exist in the old list, so archived projects are set to
``completed`` (the closest old status) before the check constraint is narrowed again.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_STATUSES = "'planning', 'active', 'completed'"
NEW_STATUSES = OLD_STATUSES + ", 'archived'"


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE projects
          ADD COLUMN address varchar(300),
          ADD COLUMN rera_number varchar(60),
          ADD COLUMN launch_date date,
          ADD COLUMN possession_date date"""
    )
    op.execute("ALTER TABLE projects DROP CONSTRAINT ck_projects_project_status")
    op.execute(
        "ALTER TABLE projects ADD CONSTRAINT ck_projects_project_status "
        f"CHECK (status IN ({NEW_STATUSES}))"
    )


def downgrade() -> None:
    op.execute("UPDATE projects SET status = 'completed' WHERE status = 'archived'")
    op.execute("ALTER TABLE projects DROP CONSTRAINT ck_projects_project_status")
    op.execute(
        "ALTER TABLE projects ADD CONSTRAINT ck_projects_project_status "
        f"CHECK (status IN ({OLD_STATUSES}))"
    )
    op.execute(
        """
        ALTER TABLE projects
          DROP COLUMN possession_date,
          DROP COLUMN launch_date,
          DROP COLUMN rera_number,
          DROP COLUMN address"""
    )
