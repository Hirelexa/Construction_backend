"""floor configuration

floor_configuration_rows: the floors of each building on the Area & Building Configuration page
(use, area, height, flats). A floor links to its building by a composite foreign key and is named
once within it. Row level security by organization, like the other project tables.

Revision ID: 0106
Revises: 0105
Create Date: 2026-12-19 14:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0106'
down_revision: str | None = '0105'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('floor_configuration_rows',
    sa.Column('tower_id', sa.Uuid(), nullable=False),
    sa.Column('name', sa.String(length=80), nullable=False),
    sa.Column('floor_type', sa.String(length=20), nullable=False),
    sa.Column('area_sqm', sa.Numeric(precision=14, scale=2), nullable=True),
    sa.Column('height_m', sa.Numeric(precision=5, scale=2), nullable=True),
    sa.Column('unit_count', sa.SmallInteger(), nullable=True),
    sa.Column('drawing_reference', sa.String(length=120), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('remarks', sa.Text(), nullable=True),
    sa.Column('number', sa.Integer(), nullable=False),
    sa.Column('organization_id', sa.Uuid(), nullable=False),
    sa.Column('project_id', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("floor_type IN ('residential', 'parking', 'podium', 'commercial', 'service', 'refuge', 'amenity', 'terrace')", name=op.f('ck_floor_configuration_rows_floor_type')),
    sa.CheckConstraint("status IN ('draft', 'under_review', 'approved')", name=op.f('ck_floor_configuration_rows_status')),
    sa.CheckConstraint('area_sqm IS NULL OR area_sqm > 0', name=op.f('ck_floor_configuration_rows_area')),
    sa.CheckConstraint('height_m IS NULL OR (height_m > 0 AND height_m <= 30)', name=op.f('ck_floor_configuration_rows_height')),
    sa.CheckConstraint('unit_count IS NULL OR unit_count BETWEEN 0 AND 500', name=op.f('ck_floor_configuration_rows_unit_count')),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_floor_configuration_rows_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['project_id', 'organization_id'], ['projects.id', 'projects.organization_id'], name='fk_floor_configuration_rows_project_id_projects', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['tower_id', 'organization_id'], ['towers.id', 'towers.organization_id'], name='fk_floor_configuration_rows_tower_id_towers'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_floor_configuration_rows')),
    sa.UniqueConstraint('project_id', 'number', name='uq_floor_configuration_rows_project_id_number'),
    sa.UniqueConstraint('tower_id', 'name', name='uq_floor_configuration_rows_tower_id_name')
    )
    op.create_index(op.f('ix_floor_configuration_rows_organization_id'), 'floor_configuration_rows', ['organization_id'], unique=False)
    op.execute("ALTER TABLE floor_configuration_rows ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE floor_configuration_rows FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY floor_configuration_rows_tenant ON floor_configuration_rows "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS floor_configuration_rows_tenant ON floor_configuration_rows")
    op.drop_index(op.f('ix_floor_configuration_rows_organization_id'), table_name='floor_configuration_rows')
    op.drop_table('floor_configuration_rows')
