"""deliverable revisions and a link to the document

A design deliverable can carry a link to its document, and every change of its revision or status
is kept as a row of design_deliverable_revisions (who, and when). Row level security by
organization, like the other project tables.

Revision ID: 0115
Revises: 0114
Create Date: 2026-12-19 21:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0115'
down_revision: str | None = '0114'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('design_deliverable_rows', sa.Column('document_url', sa.String(length=500), nullable=True))
    op.create_unique_constraint('uq_design_deliverable_rows_id_organization_id', 'design_deliverable_rows', ['id', 'organization_id'])
    op.create_table('design_deliverable_revisions',
    sa.Column('deliverable_id', sa.Uuid(), nullable=False),
    sa.Column('revision', sa.String(length=20), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('changed_by', sa.Uuid(), nullable=True),
    sa.Column('changed_by_name', sa.String(length=120), nullable=True),
    sa.Column('organization_id', sa.Uuid(), nullable=False),
    sa.Column('project_id', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['deliverable_id', 'organization_id'], ['design_deliverable_rows.id', 'design_deliverable_rows.organization_id'], name='fk_design_deliverable_revisions_deliverable_id', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_design_deliverable_revisions_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['project_id', 'organization_id'], ['projects.id', 'projects.organization_id'], name='fk_design_deliverable_revisions_project_id_projects', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_design_deliverable_revisions'))
    )
    op.create_index(op.f('ix_design_deliverable_revisions_organization_id'), 'design_deliverable_revisions', ['organization_id'], unique=False)
    op.execute("ALTER TABLE design_deliverable_revisions ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE design_deliverable_revisions FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY design_deliverable_revisions_tenant ON design_deliverable_revisions "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS design_deliverable_revisions_tenant ON design_deliverable_revisions")
    op.drop_index(op.f('ix_design_deliverable_revisions_organization_id'), table_name='design_deliverable_revisions')
    op.drop_table('design_deliverable_revisions')
    op.drop_constraint('uq_design_deliverable_rows_id_organization_id', 'design_deliverable_rows', type_='unique')
    op.drop_column('design_deliverable_rows', 'document_url')
