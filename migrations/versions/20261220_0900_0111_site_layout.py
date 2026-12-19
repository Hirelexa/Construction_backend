"""where a building stands on the site plan

towers gets site_x_m and site_y_m (metres from the middle of the site, both or neither) and
site_rotation (0, 90, 180 or 270 degrees), so the 3D view can show the buildings as planned.

Revision ID: 0111
Revises: 0110
Create Date: 2026-12-20 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0111'
down_revision: str | None = '0110'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('towers', sa.Column('site_x_m', sa.Numeric(precision=7, scale=2), nullable=True))
    op.add_column('towers', sa.Column('site_y_m', sa.Numeric(precision=7, scale=2), nullable=True))
    op.add_column('towers', sa.Column('site_rotation', sa.SmallInteger(), server_default='0', nullable=False))
    op.create_check_constraint(op.f('ck_towers_site_position'), 'towers', '(site_x_m IS NULL) = (site_y_m IS NULL) AND (site_x_m IS NULL OR (site_x_m BETWEEN -2000 AND 2000 AND site_y_m BETWEEN -2000 AND 2000))')
    op.create_check_constraint(op.f('ck_towers_site_rotation'), 'towers', 'site_rotation IN (0, 90, 180, 270)')


def downgrade() -> None:
    op.drop_constraint(op.f('ck_towers_site_rotation'), 'towers', type_='check')
    op.drop_constraint(op.f('ck_towers_site_position'), 'towers', type_='check')
    op.drop_column('towers', 'site_rotation')
    op.drop_column('towers', 'site_y_m')
    op.drop_column('towers', 'site_x_m')
