"""project keys on three financial planning tables, and the 0136 rollback limit

``fpna_automation_runs``, ``fpna_collection_revisions`` and ``fpna_policy_bindings`` (0134) carry
a ``project_id`` that nothing tied to a project of the same organization. Each now has the
composite foreign key to ``projects (id, organization_id)`` that the other project tables have
(removed with the project). ``fpna_policy_bindings`` and ``fpna_collection_revisions`` get an
index on ``project_id`` for the lookups by project and for that removal;
``fpna_automation_runs`` already has one on the organization and project
(``uq_fpna_automation_period``).

Before the keys are added the migration looks for rows whose project is missing or belongs to
another organization. If there is one it stops, says how many per table, and changes nothing: a
person decides what those rows were, corrects or removes them, and runs it again.

Rollback limit of 0136 (not changed here: 0136 is applied on shared databases). Once a carry has
been extended its ``extended`` event stays, because carry events are append-only, and
``alembic downgrade 0135`` then stops at 0136's check constraint. The whole run is one
transaction, so the database is left as it was. Going below 0136 after extensions have been used
is not supported; restore a backup taken before 0136 instead.

Rollback: ``alembic downgrade 0136`` removes the keys and the indexes. No data changes.

Revision ID: 0137
Revises: 0136
Create Date: 2026-12-24 13:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0137"
down_revision: str | None = "0136"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("fpna_automation_runs", "fpna_collection_revisions", "fpna_policy_bindings")
INDEXED = ("fpna_collection_revisions", "fpna_policy_bindings")


def _stop_on_rows_without_a_project() -> None:
    bind = op.get_bind()
    problems: list[str] = []
    for table in TABLES:
        count = bind.execute(
            sa.text(
                f"SELECT count(*) FROM {table} x WHERE NOT EXISTS (SELECT 1 FROM projects p "  # noqa: S608
                "WHERE p.id = x.project_id AND p.organization_id = x.organization_id)"
            )
        ).scalar_one()
        if count:
            problems.append(f"{table}: {count}")
    if problems:
        raise RuntimeError(
            "Rows name a project that does not exist in their organization. Correct or remove "
            "them, then run the migration again: " + "; ".join(problems)
        )


def upgrade() -> None:
    _stop_on_rows_without_a_project()
    for table in TABLES:
        op.create_foreign_key(
            f"fk_{table}_project_id_projects",
            table,
            "projects",
            ["project_id", "organization_id"],
            ["id", "organization_id"],
            ondelete="CASCADE",
        )
    for table in INDEXED:
        op.create_index(f"ix_{table}_project", table, ["project_id"])


def downgrade() -> None:
    for table in INDEXED:
        op.drop_index(f"ix_{table}_project", table_name=table)
    for table in TABLES:
        op.drop_constraint(f"fk_{table}_project_id_projects", table, type_="foreignkey")
