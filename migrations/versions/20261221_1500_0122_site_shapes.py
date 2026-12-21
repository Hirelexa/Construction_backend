"""the boundary wall and the amenities on the site plan

site_shapes: a shape drawn on the site plan, in metres: the wall round the project (at most one) or
an amenity such as a park or a basketball court, with its name and its corners in order. Row level
security by organization, like the other project tables.

Revision ID: 0122
Revises: 0121
Create Date: 2026-12-21 15:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = '0122'
down_revision: str | None = '0121'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = 'site_shapes'


def upgrade() -> None:
    # A database that ran this as 0120, before the planning migrations took that number, has the table.
    if sa.inspect(op.get_bind()).has_table(TABLE):
        return
    op.create_table(
        TABLE,
        sa.Column('kind', sa.String(length=10), nullable=False),
        sa.Column('category', sa.String(length=10), server_default='other', nullable=False),
        sa.Column('name', sa.String(length=60), nullable=False),
        sa.Column('points', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('organization_id', sa.Uuid(), nullable=False),
        sa.Column('project_id', sa.Uuid(), nullable=False),
        sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("kind IN ('boundary', 'amenity')", name=op.f('ck_site_shapes_kind')),
        sa.CheckConstraint(
            "category IN ('park', 'court', 'pool', 'play', 'parking', 'utility', 'other')",
            name=op.f('ck_site_shapes_category'),
        ),
        sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_site_shapes_organization_id_organizations'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['project_id', 'organization_id'], ['projects.id', 'projects.organization_id'], name='fk_site_shapes_project_id_projects', ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_site_shapes')),
    )
    op.create_index(op.f('ix_site_shapes_organization_id'), TABLE, ['organization_id'], unique=False)
    op.create_index(
        'uq_site_shapes_boundary', TABLE, ['project_id'], unique=True, postgresql_where=sa.text("kind = 'boundary'")
    )
    op.execute(f'ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY')
    op.execute(f'ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY')
    op.execute(
        f'CREATE POLICY {TABLE}_tenant ON {TABLE} '
        'USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())'
    )


def downgrade() -> None:
    op.execute(f'DROP POLICY IF EXISTS {TABLE}_tenant ON {TABLE}')
    op.drop_index('uq_site_shapes_boundary', table_name=TABLE)
    op.drop_index(op.f('ix_site_shapes_organization_id'), table_name=TABLE)
    op.drop_table(TABLE)
