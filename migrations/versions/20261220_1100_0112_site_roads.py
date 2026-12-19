"""roads on the site plan

site_roads: a straight, named road of a project, between two points across or down the plan, with
a width. Row level security by organization, like the other project tables.

Revision ID: 0112
Revises: 0111
Create Date: 2026-12-20 11:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0112'
down_revision: str | None = '0111'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = 'site_roads'


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column('name', sa.String(length=60), nullable=False),
        sa.Column('x1_m', sa.Numeric(precision=7, scale=2), nullable=False),
        sa.Column('y1_m', sa.Numeric(precision=7, scale=2), nullable=False),
        sa.Column('x2_m', sa.Numeric(precision=7, scale=2), nullable=False),
        sa.Column('y2_m', sa.Numeric(precision=7, scale=2), nullable=False),
        sa.Column('width_m', sa.Numeric(precision=5, scale=2), server_default='6', nullable=False),
        sa.Column('organization_id', sa.Uuid(), nullable=False),
        sa.Column('project_id', sa.Uuid(), nullable=False),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(
            'x1_m BETWEEN -2000 AND 2000 AND y1_m BETWEEN -2000 AND 2000 '
            'AND x2_m BETWEEN -2000 AND 2000 AND y2_m BETWEEN -2000 AND 2000',
            name=op.f('ck_site_roads_range'),
        ),
        sa.CheckConstraint('(x1_m = x2_m) <> (y1_m = y2_m)', name=op.f('ck_site_roads_straight')),
        sa.CheckConstraint('width_m BETWEEN 2 AND 50', name=op.f('ck_site_roads_width')),
        sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_site_roads_organization_id_organizations'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['project_id', 'organization_id'], ['projects.id', 'projects.organization_id'], name='fk_site_roads_project_id_projects', ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_site_roads')),
    )
    op.create_index(op.f('ix_site_roads_organization_id'), TABLE, ['organization_id'], unique=False)
    op.execute(f'ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY')
    op.execute(f'ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY')
    op.execute(
        f'CREATE POLICY {TABLE}_tenant ON {TABLE} '
        'USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())'
    )


def downgrade() -> None:
    op.execute(f'DROP POLICY IF EXISTS {TABLE}_tenant ON {TABLE}')
    op.drop_index(op.f('ix_site_roads_organization_id'), table_name=TABLE)
    op.drop_table(TABLE)
