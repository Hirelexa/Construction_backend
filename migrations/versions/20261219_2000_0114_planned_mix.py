"""planned product mix, and the building of a design deliverable

unit_configuration_rows gets the planned number of flats and planned saleable area of a flat type,
so the product mix can be set against the flats the project really has. A design deliverable may
now belong to one building (empty: the whole project).

Revision ID: 0114
Revises: 0113
Create Date: 2026-12-19 20:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0114'
down_revision: str | None = '0113'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('unit_configuration_rows', sa.Column('planned_units', sa.Integer(), nullable=True))
    op.add_column('unit_configuration_rows', sa.Column('planned_saleable_sqft', sa.Numeric(precision=12, scale=2), nullable=True))
    op.create_check_constraint(op.f('ck_unit_configuration_rows_planned_units'), 'unit_configuration_rows', 'planned_units IS NULL OR planned_units BETWEEN 0 AND 100000')
    op.create_check_constraint(op.f('ck_unit_configuration_rows_planned_saleable'), 'unit_configuration_rows', 'planned_saleable_sqft IS NULL OR planned_saleable_sqft >= 0')
    op.add_column('design_deliverable_rows', sa.Column('tower_id', sa.Uuid(), nullable=True))
    op.create_foreign_key('fk_design_deliverable_rows_tower_id_towers', 'design_deliverable_rows', 'towers', ['tower_id', 'organization_id'], ['id', 'organization_id'])


def downgrade() -> None:
    op.drop_constraint('fk_design_deliverable_rows_tower_id_towers', 'design_deliverable_rows', type_='foreignkey')
    op.drop_column('design_deliverable_rows', 'tower_id')
    op.drop_constraint(op.f('ck_unit_configuration_rows_planned_saleable'), 'unit_configuration_rows', type_='check')
    op.drop_constraint(op.f('ck_unit_configuration_rows_planned_units'), 'unit_configuration_rows', type_='check')
    op.drop_column('unit_configuration_rows', 'planned_saleable_sqft')
    op.drop_column('unit_configuration_rows', 'planned_units')
