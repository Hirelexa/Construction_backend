"""every organization member sees every project of the organization

Access is company-wide (module roles); project membership only decides which projects someone
sees. People invited after a project was created were never added to it, so they saw no projects.
This adds the missing memberships, with a project role named after the organization role.

Revision ID: 0058
Revises: 0057
Create Date: 2026-12-06 19:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0058"
down_revision: str | None = "0057"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        INSERT INTO project_roles (organization_id, project_id, name, description)
        SELECT DISTINCT p.organization_id, p.id, r.name, 'Organization role'
        FROM projects p
        JOIN users u ON u.organization_id = p.organization_id
        JOIN roles r ON r.id = u.role_id
        WHERE NOT EXISTS (
            SELECT 1 FROM project_roles pr WHERE pr.project_id = p.id AND pr.name = r.name
        )
    """)
    op.execute("""
        INSERT INTO project_memberships (account_id, organization_id, project_id, role_id, status)
        SELECT u.account_id, p.organization_id, p.id, pr.id, 'active'
        FROM projects p
        JOIN users u ON u.organization_id = p.organization_id
        JOIN roles r ON r.id = u.role_id
        JOIN project_roles pr ON pr.project_id = p.id AND pr.name = r.name
        WHERE NOT EXISTS (
            SELECT 1 FROM project_memberships m
            WHERE m.project_id = p.id AND m.account_id = u.account_id
        )
    """)


def downgrade() -> None:
    # Memberships added here cannot be told apart from others; nothing to undo safely.
    pass
