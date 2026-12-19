"""unit configurations, and the rest of the schedule fields

unit_configuration_rows: what the design says about each flat type (built-up and common area,
bathrooms, balconies, parking entitlement, plan, specification package, target segment); a flat
type has one. Also the wall and ceiling area of a room and the inspection checklist and approved
grade of a BOQ mapping. Row level security by organization, like the other project tables.

Revision ID: 0108
Revises: 0107
Create Date: 2026-12-19 19:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0108'
down_revision: str | None = '0107'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('unit_configuration_rows',
    sa.Column('unit_type_id', sa.Uuid(), nullable=False),
    sa.Column('built_up_sqft', sa.Numeric(precision=10, scale=2), nullable=True),
    sa.Column('common_area_sqft', sa.Numeric(precision=10, scale=2), nullable=True),
    sa.Column('bathrooms', sa.SmallInteger(), nullable=True),
    sa.Column('balconies', sa.SmallInteger(), nullable=True),
    sa.Column('parking_entitlement', sa.String(length=60), nullable=True),
    sa.Column('floor_plan_reference', sa.String(length=120), nullable=True),
    sa.Column('specification_package', sa.String(length=60), nullable=True),
    sa.Column('target_segment', sa.String(length=120), nullable=True),
    sa.Column('accessibility', sa.Text(), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('number', sa.Integer(), nullable=False),
    sa.Column('organization_id', sa.Uuid(), nullable=False),
    sa.Column('project_id', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('draft', 'under_review', 'approved')", name=op.f('ck_unit_configuration_rows_status')),
    sa.CheckConstraint('built_up_sqft IS NULL OR built_up_sqft > 0', name=op.f('ck_unit_configuration_rows_built_up')),
    sa.CheckConstraint('common_area_sqft IS NULL OR common_area_sqft >= 0', name=op.f('ck_unit_configuration_rows_common_area')),
    sa.CheckConstraint('bathrooms IS NULL OR bathrooms BETWEEN 0 AND 20', name=op.f('ck_unit_configuration_rows_bathrooms')),
    sa.CheckConstraint('balconies IS NULL OR balconies BETWEEN 0 AND 20', name=op.f('ck_unit_configuration_rows_balconies')),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_unit_configuration_rows_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['project_id', 'organization_id'], ['projects.id', 'projects.organization_id'], name='fk_unit_configuration_rows_project_id_projects', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['unit_type_id', 'organization_id'], ['unit_types.id', 'unit_types.organization_id'], name='fk_unit_configuration_rows_unit_type_id_unit_types'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_unit_configuration_rows')),
    sa.UniqueConstraint('project_id', 'number', name='uq_unit_configuration_rows_project_id_number'),
    sa.UniqueConstraint('unit_type_id', name='uq_unit_configuration_rows_unit_type_id')
    )
    op.create_index(op.f('ix_unit_configuration_rows_organization_id'), 'unit_configuration_rows', ['organization_id'], unique=False)
    op.execute("ALTER TABLE unit_configuration_rows ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE unit_configuration_rows FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY unit_configuration_rows_tenant ON unit_configuration_rows "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )
    op.add_column('room_schedule_rows', sa.Column('wall_area_sqm', sa.Numeric(precision=8, scale=2), nullable=True))
    op.add_column('room_schedule_rows', sa.Column('ceiling_area_sqm', sa.Numeric(precision=8, scale=2), nullable=True))
    op.create_check_constraint(op.f('ck_room_schedule_rows_wall_area'), 'room_schedule_rows', 'wall_area_sqm IS NULL OR wall_area_sqm > 0')
    op.create_check_constraint(op.f('ck_room_schedule_rows_ceiling_area'), 'room_schedule_rows', 'ceiling_area_sqm IS NULL OR ceiling_area_sqm > 0')
    op.add_column('boq_mapping_rows', sa.Column('inspection_checklist', sa.String(length=200), nullable=True))
    op.add_column('boq_mapping_rows', sa.Column('approved_grade', sa.String(length=80), nullable=True))


def downgrade() -> None:
    op.drop_column('boq_mapping_rows', 'approved_grade')
    op.drop_column('boq_mapping_rows', 'inspection_checklist')
    op.drop_constraint(op.f('ck_room_schedule_rows_ceiling_area'), 'room_schedule_rows', type_='check')
    op.drop_constraint(op.f('ck_room_schedule_rows_wall_area'), 'room_schedule_rows', type_='check')
    op.drop_column('room_schedule_rows', 'ceiling_area_sqm')
    op.drop_column('room_schedule_rows', 'wall_area_sqm')
    op.execute("DROP POLICY IF EXISTS unit_configuration_rows_tenant ON unit_configuration_rows")
    op.drop_index(op.f('ix_unit_configuration_rows_organization_id'), table_name='unit_configuration_rows')
    op.drop_table('unit_configuration_rows')
