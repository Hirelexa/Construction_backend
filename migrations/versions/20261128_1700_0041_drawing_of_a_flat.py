"""a drawing belongs to a flat

Revision ID: 0041
Revises: 0040
Create Date: 2026-11-28 17:00:00

The drawings on the Inventory page are kept per flat. ``unit_id`` points at the flat with the same
composite foreign key every organization-scoped link uses, and a file with a flat must be a project
file. Site and parking layouts have no flat.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0041"
down_revision: str | None = "0040"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE documents ADD COLUMN unit_id uuid")
    op.execute(
        "ALTER TABLE documents ADD CONSTRAINT fk_documents_unit_id_units "
        "FOREIGN KEY (unit_id, organization_id) REFERENCES units (id, organization_id) "
        "ON DELETE RESTRICT"
    )
    op.execute(
        "ALTER TABLE documents ADD CONSTRAINT ck_documents_unit_on_project "
        "CHECK (unit_id IS NULL OR project_id IS NOT NULL)"
    )
    op.execute(
        "CREATE INDEX ix_documents_unit ON documents (unit_id, created_at DESC) "
        "WHERE unit_id IS NOT NULL AND deleted_at IS NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX ix_documents_unit")
    op.execute("ALTER TABLE documents DROP CONSTRAINT ck_documents_unit_on_project")
    op.execute("ALTER TABLE documents DROP CONSTRAINT fk_documents_unit_id_units")
    op.execute("ALTER TABLE documents DROP COLUMN unit_id")
