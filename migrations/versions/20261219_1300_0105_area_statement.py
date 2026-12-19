"""area statement

area_statement_rows: the area classifications of the Area & Building Configuration page, each
with an approved and a proposed figure. Row level security by organization, like the other
project tables.

Revision ID: 0105
Revises: 0104
Create Date: 2026-12-19 13:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0105'
down_revision: str | None = '0104'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('area_statement_rows',
    sa.Column('name', sa.String(length=120), nullable=False),
    sa.Column('basis', sa.String(length=160), nullable=True),
    sa.Column('approved_sqm', sa.Numeric(precision=14, scale=2), nullable=True),
    sa.Column('proposed_sqm', sa.Numeric(precision=14, scale=2), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('remarks', sa.Text(), nullable=True),
    sa.Column('number', sa.Integer(), nullable=False),
    sa.Column('organization_id', sa.Uuid(), nullable=False),
    sa.Column('project_id', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('draft', 'under_review', 'approved')", name=op.f('ck_area_statement_rows_status')),
    sa.CheckConstraint('approved_sqm IS NULL OR approved_sqm >= 0', name=op.f('ck_area_statement_rows_approved')),
    sa.CheckConstraint('proposed_sqm >= 0', name=op.f('ck_area_statement_rows_proposed')),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_area_statement_rows_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['project_id', 'organization_id'], ['projects.id', 'projects.organization_id'], name='fk_area_statement_rows_project_id_projects', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_area_statement_rows')),
    sa.UniqueConstraint('project_id', 'number', name='uq_area_statement_rows_project_id_number')
    )
    op.create_index(op.f('ix_area_statement_rows_organization_id'), 'area_statement_rows', ['organization_id'], unique=False)
    op.execute("ALTER TABLE area_statement_rows ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE area_statement_rows FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY area_statement_rows_tenant ON area_statement_rows "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS area_statement_rows_tenant ON area_statement_rows")
    op.drop_index(op.f('ix_area_statement_rows_organization_id'), table_name='area_statement_rows')
    op.drop_table('area_statement_rows')
    # ### end Alembic commands ###
