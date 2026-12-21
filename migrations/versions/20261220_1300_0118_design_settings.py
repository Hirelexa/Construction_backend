"""a project can hold the sale of flats back until its design is ready

design_settings: one row per project, with block_release. Row level security by organization,
like the other project tables.

Revision ID: 0118
Revises: 0117
Create Date: 2026-12-20 13:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0118'
down_revision: str | None = '0117'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = 'design_settings'


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column('block_release', sa.Boolean(), server_default='false', nullable=False),
        sa.Column('organization_id', sa.Uuid(), nullable=False),
        sa.Column('project_id', sa.Uuid(), nullable=False),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_design_settings_organization_id_organizations'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['project_id', 'organization_id'], ['projects.id', 'projects.organization_id'], name='fk_design_settings_project_id_projects', ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_design_settings')),
        sa.UniqueConstraint('project_id', name='uq_design_settings_project_id'),
    )
    op.create_index(op.f('ix_design_settings_organization_id'), TABLE, ['organization_id'], unique=False)
    op.execute(f'ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY')
    op.execute(f'ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY')
    op.execute(
        f'CREATE POLICY {TABLE}_tenant ON {TABLE} '
        'USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())'
    )


def downgrade() -> None:
    op.execute(f'DROP POLICY IF EXISTS {TABLE}_tenant ON {TABLE}')
    op.drop_index(op.f('ix_design_settings_organization_id'), table_name=TABLE)
    op.drop_table(TABLE)
