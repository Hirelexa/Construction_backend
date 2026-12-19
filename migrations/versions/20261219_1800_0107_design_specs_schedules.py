"""design, specifications and schedules

Seven project registers for the Design & Engineering pages: design deliverables and design freezes,
specification groups and items with their BOQ mappings, and the room and opening schedules of the
flat types. Each links to its project (and to a specification or a flat type) by a composite foreign
key. Row level security by organization, like the other project tables.

Revision ID: 0107
Revises: 0106
Create Date: 2026-12-19 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0107'
down_revision: str | None = '0106'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('design_deliverable_rows',
    sa.Column('name', sa.String(length=120), nullable=False),
    sa.Column('discipline', sa.String(length=60), nullable=False),
    sa.Column('revision', sa.String(length=20), nullable=True),
    sa.Column('consultant', sa.String(length=120), nullable=True),
    sa.Column('target_date', sa.Date(), nullable=True),
    sa.Column('actual_date', sa.Date(), nullable=True),
    sa.Column('drawing_reference', sa.String(length=120), nullable=True),
    sa.Column('freeze_baseline', sa.String(length=40), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('remarks', sa.Text(), nullable=True),
    sa.Column('number', sa.Integer(), nullable=False),
    sa.Column('organization_id', sa.Uuid(), nullable=False),
    sa.Column('project_id', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('draft', 'under_review', 'approved')", name=op.f('ck_design_deliverable_rows_status')),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_design_deliverable_rows_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['project_id', 'organization_id'], ['projects.id', 'projects.organization_id'], name='fk_design_deliverable_rows_project_id_projects', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_design_deliverable_rows')),
    sa.UniqueConstraint('project_id', 'number', name='uq_design_deliverable_rows_project_id_number')
    )
    op.create_index(op.f('ix_design_deliverable_rows_organization_id'), 'design_deliverable_rows', ['organization_id'], unique=False)
    op.execute("ALTER TABLE design_deliverable_rows ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE design_deliverable_rows FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY design_deliverable_rows_tenant ON design_deliverable_rows "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )

    op.create_table('design_freeze_rows',
    sa.Column('name', sa.String(length=120), nullable=False),
    sa.Column('scope', sa.String(length=160), nullable=True),
    sa.Column('approver', sa.String(length=120), nullable=True),
    sa.Column('target_date', sa.Date(), nullable=True),
    sa.Column('revision', sa.String(length=20), nullable=True),
    sa.Column('impact_assessment', sa.Text(), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('number', sa.Integer(), nullable=False),
    sa.Column('organization_id', sa.Uuid(), nullable=False),
    sa.Column('project_id', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('draft', 'under_review', 'approved')", name=op.f('ck_design_freeze_rows_status')),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_design_freeze_rows_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['project_id', 'organization_id'], ['projects.id', 'projects.organization_id'], name='fk_design_freeze_rows_project_id_projects', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_design_freeze_rows')),
    sa.UniqueConstraint('project_id', 'number', name='uq_design_freeze_rows_project_id_number')
    )
    op.create_index(op.f('ix_design_freeze_rows_organization_id'), 'design_freeze_rows', ['organization_id'], unique=False)
    op.execute("ALTER TABLE design_freeze_rows ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE design_freeze_rows FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY design_freeze_rows_tenant ON design_freeze_rows "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )

    op.create_table('specification_group_rows',
    sa.Column('name', sa.String(length=120), nullable=False),
    sa.Column('default_uom', sa.String(length=20), nullable=True),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('number', sa.Integer(), nullable=False),
    sa.Column('organization_id', sa.Uuid(), nullable=False),
    sa.Column('project_id', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_specification_group_rows_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['project_id', 'organization_id'], ['projects.id', 'projects.organization_id'], name='fk_specification_group_rows_project_id_projects', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_specification_group_rows')),
    sa.UniqueConstraint('project_id', 'number', name='uq_specification_group_rows_project_id_number')
    )
    op.create_index(op.f('ix_specification_group_rows_organization_id'), 'specification_group_rows', ['organization_id'], unique=False)
    op.execute("ALTER TABLE specification_group_rows ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE specification_group_rows FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY specification_group_rows_tenant ON specification_group_rows "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )

    op.create_table('specification_item_rows',
    sa.Column('name', sa.String(length=120), nullable=False),
    sa.Column('spec_group', sa.String(length=80), nullable=False),
    sa.Column('grade_material', sa.String(length=120), nullable=True),
    sa.Column('revision', sa.String(length=20), nullable=True),
    sa.Column('standard', sa.String(length=120), nullable=True),
    sa.Column('approved_brands', sa.String(length=200), nullable=True),
    sa.Column('uom', sa.String(length=20), nullable=True),
    sa.Column('boq_reference', sa.String(length=60), nullable=True),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('inspection_criteria', sa.Text(), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('number', sa.Integer(), nullable=False),
    sa.Column('organization_id', sa.Uuid(), nullable=False),
    sa.Column('project_id', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('draft', 'under_review', 'approved')", name=op.f('ck_specification_item_rows_status')),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_specification_item_rows_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['project_id', 'organization_id'], ['projects.id', 'projects.organization_id'], name='fk_specification_item_rows_project_id_projects', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_specification_item_rows')),
    sa.UniqueConstraint('id', 'organization_id', name='uq_specification_item_rows_id_organization_id'),
    sa.UniqueConstraint('project_id', 'number', name='uq_specification_item_rows_project_id_number')
    )
    op.create_index(op.f('ix_specification_item_rows_organization_id'), 'specification_item_rows', ['organization_id'], unique=False)
    op.execute("ALTER TABLE specification_item_rows ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE specification_item_rows FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY specification_item_rows_tenant ON specification_item_rows "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )

    op.create_table('boq_mapping_rows',
    sa.Column('specification_id', sa.Uuid(), nullable=False),
    sa.Column('boq_reference', sa.String(length=60), nullable=False),
    sa.Column('material_requirement', sa.String(length=160), nullable=True),
    sa.Column('uom', sa.String(length=20), nullable=True),
    sa.Column('procurement_code', sa.String(length=60), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('number', sa.Integer(), nullable=False),
    sa.Column('organization_id', sa.Uuid(), nullable=False),
    sa.Column('project_id', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('pending', 'linked')", name=op.f('ck_boq_mapping_rows_status')),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_boq_mapping_rows_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['project_id', 'organization_id'], ['projects.id', 'projects.organization_id'], name='fk_boq_mapping_rows_project_id_projects', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['specification_id', 'organization_id'], ['specification_item_rows.id', 'specification_item_rows.organization_id'], name='fk_boq_mapping_rows_specification_id_specification_item_rows'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_boq_mapping_rows')),
    sa.UniqueConstraint('project_id', 'number', name='uq_boq_mapping_rows_project_id_number')
    )
    op.create_index(op.f('ix_boq_mapping_rows_organization_id'), 'boq_mapping_rows', ['organization_id'], unique=False)
    op.execute("ALTER TABLE boq_mapping_rows ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE boq_mapping_rows FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY boq_mapping_rows_tenant ON boq_mapping_rows "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )

    op.create_table('room_schedule_rows',
    sa.Column('unit_type_id', sa.Uuid(), nullable=False),
    sa.Column('name', sa.String(length=80), nullable=False),
    sa.Column('length_m', sa.Numeric(precision=6, scale=2), nullable=True),
    sa.Column('width_m', sa.Numeric(precision=6, scale=2), nullable=True),
    sa.Column('floor_area_sqm', sa.Numeric(precision=8, scale=2), nullable=True),
    sa.Column('floor_finish', sa.String(length=80), nullable=True),
    sa.Column('wall_finish', sa.String(length=80), nullable=True),
    sa.Column('ceiling_finish', sa.String(length=80), nullable=True),
    sa.Column('doors', sa.String(length=80), nullable=True),
    sa.Column('windows', sa.String(length=80), nullable=True),
    sa.Column('electrical_points', sa.SmallInteger(), nullable=True),
    sa.Column('plumbing_fixtures', sa.String(length=120), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('number', sa.Integer(), nullable=False),
    sa.Column('organization_id', sa.Uuid(), nullable=False),
    sa.Column('project_id', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('draft', 'under_review', 'approved')", name=op.f('ck_room_schedule_rows_status')),
    sa.CheckConstraint("length_m IS NULL OR length_m > 0", name=op.f('ck_room_schedule_rows_length')),
    sa.CheckConstraint("width_m IS NULL OR width_m > 0", name=op.f('ck_room_schedule_rows_width')),
    sa.CheckConstraint("floor_area_sqm IS NULL OR floor_area_sqm > 0", name=op.f('ck_room_schedule_rows_area')),
    sa.CheckConstraint("electrical_points IS NULL OR electrical_points BETWEEN 0 AND 200", name=op.f('ck_room_schedule_rows_electrical_points')),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_room_schedule_rows_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['project_id', 'organization_id'], ['projects.id', 'projects.organization_id'], name='fk_room_schedule_rows_project_id_projects', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['unit_type_id', 'organization_id'], ['unit_types.id', 'unit_types.organization_id'], name='fk_room_schedule_rows_unit_type_id_unit_types'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_room_schedule_rows')),
    sa.UniqueConstraint('project_id', 'number', name='uq_room_schedule_rows_project_id_number'),
    sa.UniqueConstraint('unit_type_id', 'name', name='uq_room_schedule_rows_unit_type_id_name')
    )
    op.create_index(op.f('ix_room_schedule_rows_organization_id'), 'room_schedule_rows', ['organization_id'], unique=False)
    op.execute("ALTER TABLE room_schedule_rows ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE room_schedule_rows FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY room_schedule_rows_tenant ON room_schedule_rows "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )

    op.create_table('opening_schedule_rows',
    sa.Column('unit_type_id', sa.Uuid(), nullable=True),
    sa.Column('name', sa.String(length=80), nullable=False),
    sa.Column('opening_type', sa.String(length=20), nullable=False),
    sa.Column('quantity_per_unit', sa.SmallInteger(), server_default='1', nullable=False),
    sa.Column('width_mm', sa.Integer(), nullable=False),
    sa.Column('height_mm', sa.Integer(), nullable=False),
    sa.Column('material', sa.String(length=80), nullable=True),
    sa.Column('fire_rating', sa.String(length=40), nullable=True),
    sa.Column('glazing_type', sa.String(length=60), nullable=True),
    sa.Column('frame_specification', sa.String(length=120), nullable=True),
    sa.Column('hardware', sa.String(length=120), nullable=True),
    sa.Column('sill_height_mm', sa.Integer(), nullable=True),
    sa.Column('drawing_reference', sa.String(length=120), nullable=True),
    sa.Column('applicable_room', sa.String(length=80), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('number', sa.Integer(), nullable=False),
    sa.Column('organization_id', sa.Uuid(), nullable=False),
    sa.Column('project_id', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('draft', 'under_review', 'approved')", name=op.f('ck_opening_schedule_rows_status')),
    sa.CheckConstraint("opening_type IN ('door', 'window', 'ventilator')", name=op.f('ck_opening_schedule_rows_opening_type')),
    sa.CheckConstraint("quantity_per_unit BETWEEN 1 AND 50", name=op.f('ck_opening_schedule_rows_quantity')),
    sa.CheckConstraint("width_mm > 0 AND height_mm > 0", name=op.f('ck_opening_schedule_rows_size')),
    sa.CheckConstraint("sill_height_mm IS NULL OR sill_height_mm >= 0", name=op.f('ck_opening_schedule_rows_sill')),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_opening_schedule_rows_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['project_id', 'organization_id'], ['projects.id', 'projects.organization_id'], name='fk_opening_schedule_rows_project_id_projects', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['unit_type_id', 'organization_id'], ['unit_types.id', 'unit_types.organization_id'], name='fk_opening_schedule_rows_unit_type_id_unit_types'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_opening_schedule_rows')),
    sa.UniqueConstraint('project_id', 'number', name='uq_opening_schedule_rows_project_id_number')
    )
    op.create_index(op.f('ix_opening_schedule_rows_organization_id'), 'opening_schedule_rows', ['organization_id'], unique=False)
    op.execute("ALTER TABLE opening_schedule_rows ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE opening_schedule_rows FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY opening_schedule_rows_tenant ON opening_schedule_rows "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS opening_schedule_rows_tenant ON opening_schedule_rows")
    op.drop_index(op.f('ix_opening_schedule_rows_organization_id'), table_name='opening_schedule_rows')
    op.drop_table('opening_schedule_rows')
    op.execute("DROP POLICY IF EXISTS room_schedule_rows_tenant ON room_schedule_rows")
    op.drop_index(op.f('ix_room_schedule_rows_organization_id'), table_name='room_schedule_rows')
    op.drop_table('room_schedule_rows')
    op.execute("DROP POLICY IF EXISTS boq_mapping_rows_tenant ON boq_mapping_rows")
    op.drop_index(op.f('ix_boq_mapping_rows_organization_id'), table_name='boq_mapping_rows')
    op.drop_table('boq_mapping_rows')
    op.execute("DROP POLICY IF EXISTS specification_item_rows_tenant ON specification_item_rows")
    op.drop_index(op.f('ix_specification_item_rows_organization_id'), table_name='specification_item_rows')
    op.drop_table('specification_item_rows')
    op.execute("DROP POLICY IF EXISTS specification_group_rows_tenant ON specification_group_rows")
    op.drop_index(op.f('ix_specification_group_rows_organization_id'), table_name='specification_group_rows')
    op.drop_table('specification_group_rows')
    op.execute("DROP POLICY IF EXISTS design_freeze_rows_tenant ON design_freeze_rows")
    op.drop_index(op.f('ix_design_freeze_rows_organization_id'), table_name='design_freeze_rows')
    op.drop_table('design_freeze_rows')
    op.execute("DROP POLICY IF EXISTS design_deliverable_rows_tenant ON design_deliverable_rows")
    op.drop_index(op.f('ix_design_deliverable_rows_organization_id'), table_name='design_deliverable_rows')
    op.drop_table('design_deliverable_rows')
