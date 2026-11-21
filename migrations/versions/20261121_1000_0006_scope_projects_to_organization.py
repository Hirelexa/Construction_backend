"""scope projects to an organization

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-21 10:00:00

Every user sees all projects of their own organization and nothing else
(docs/AUTH_REQUIREMENTS.md section 13). The project code is unique per organization, and the
database refuses another tenant's rows even if a query forgets its filter.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("organization_id", sa.Uuid(), nullable=True))
    # Projects created before organizations existed belong to the only organization there is.
    # With several (or none) there is no safe guess, so stop rather than assign them wrongly.
    connection = op.get_bind()
    orphans = connection.scalar(sa.text("SELECT count(*) FROM projects"))
    if orphans:
        organizations = connection.execute(sa.text("SELECT id FROM organizations")).all()
        if len(organizations) != 1:
            raise RuntimeError(
                f"{orphans} existing project(s) have no organization and {len(organizations)} "
                "organizations exist. Assign them by hand, then run the migration again."
            )
        connection.execute(
            sa.text("UPDATE projects SET organization_id = :org"), {"org": organizations[0][0]}
        )
    op.alter_column("projects", "organization_id", nullable=False)
    op.create_foreign_key(
        op.f("fk_projects_organization_id_organizations"),
        "projects",
        "organizations",
        ["organization_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.drop_constraint(op.f("uq_projects_code"), "projects", type_="unique")
    op.create_unique_constraint(
        op.f("uq_projects_organization_id_code"), "projects", ["organization_id", "code"]
    )
    op.execute("ALTER TABLE projects ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE projects FORCE ROW LEVEL SECURITY")
    op.execute("CREATE POLICY projects_tenant ON projects USING (organization_id = app_org_id())")


def downgrade() -> None:
    op.execute("DROP POLICY projects_tenant ON projects")
    op.execute("ALTER TABLE projects NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE projects DISABLE ROW LEVEL SECURITY")
    op.drop_constraint(op.f("uq_projects_organization_id_code"), "projects", type_="unique")
    op.create_unique_constraint(op.f("uq_projects_code"), "projects", ["code"])
    op.drop_constraint(op.f("fk_projects_organization_id_organizations"), "projects", type_="foreignkey")
    op.drop_column("projects", "organization_id")
