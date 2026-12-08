"""wage registers, contractor invoices, payments and daily labour cost

Schema only (docs/HRMS_SCHEMA_AND_STORIES.md section 4.8). Row level security on every new table.

Revision ID: 0062
Revises: 0061
Create Date: 2026-12-08 13:11:30.796268
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

NEW_TABLES = (
    'wage_registers',
    'wage_register_lines',
    'contractor_invoices',
    'contractor_invoice_muster_rolls',
    'contractor_payments',
    'labour_cost_entries',
)

revision: str = '0062'
down_revision: str | None = '0061'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('wage_registers',
    sa.Column('organization_id', sa.Uuid(), nullable=False),
    sa.Column('contractor_id', sa.Uuid(), nullable=False),
    sa.Column('project_id', sa.Uuid(), nullable=False),
    sa.Column('period_start', sa.Date(), nullable=False),
    sa.Column('period_end', sa.Date(), nullable=False),
    sa.Column('status', sa.String(length=12), server_default='draft', nullable=False),
    sa.Column('approved_by', sa.Uuid(), nullable=True),
    sa.Column('approved_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('draft', 'approved', 'paid')", name=op.f('ck_wage_registers_status')),
    sa.CheckConstraint('period_end >= period_start', name=op.f('ck_wage_registers_period')),
    sa.ForeignKeyConstraint(['contractor_id', 'organization_id'], ['labour_contractors.id', 'labour_contractors.organization_id'], name='fk_wage_registers_contractor_id_labour_contractors', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_wage_registers_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['project_id', 'organization_id'], ['projects.id', 'projects.organization_id'], name='fk_wage_registers_project_id_projects', ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_wage_registers')),
    sa.UniqueConstraint('id', 'organization_id', name='uq_wage_registers_id_organization_id'),
    sa.UniqueConstraint('organization_id', 'contractor_id', 'project_id', 'period_start', 'period_end', name='uq_wage_registers_period')
    )
    op.create_index('ix_wage_registers_contractor_period', 'wage_registers', ['contractor_id', 'period_start'], unique=False)
    op.create_index('ix_wage_registers_organization_id', 'wage_registers', ['organization_id'], unique=False)
    op.create_table('contractor_invoices',
    sa.Column('organization_id', sa.Uuid(), nullable=False),
    sa.Column('invoice_no', sa.String(length=60), nullable=False),
    sa.Column('contractor_id', sa.Uuid(), nullable=False),
    sa.Column('work_order_id', sa.Uuid(), nullable=False),
    sa.Column('period_start', sa.Date(), nullable=False),
    sa.Column('period_end', sa.Date(), nullable=False),
    sa.Column('amount', sa.Numeric(precision=14, scale=2), server_default=sa.text('0'), nullable=False),
    sa.Column('tax', sa.Numeric(precision=14, scale=2), server_default=sa.text('0'), nullable=False),
    sa.Column('retention', sa.Numeric(precision=14, scale=2), server_default=sa.text('0'), nullable=False),
    sa.Column('deductions', sa.Numeric(precision=14, scale=2), server_default=sa.text('0'), nullable=False),
    sa.Column('net_amount', sa.Numeric(precision=14, scale=2), server_default=sa.text('0'), nullable=False),
    sa.Column('status', sa.String(length=20), server_default='submitted', nullable=False),
    sa.Column('submitted_by_account', sa.Uuid(), nullable=False),
    sa.Column('verified_manpower_by', sa.Uuid(), nullable=True),
    sa.Column('verified_manpower_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('verified_records_by', sa.Uuid(), nullable=True),
    sa.Column('verified_records_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('decision_note', sa.String(length=300), nullable=True),
    sa.Column('documents', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('submitted', 'manpower_verified', 'records_verified', 'approved', 'rejected', 'paid')", name=op.f('ck_contractor_invoices_status')),
    sa.CheckConstraint('amount >= 0 AND tax >= 0 AND retention >= 0 AND deductions >= 0', name=op.f('ck_contractor_invoices_amounts')),
    sa.CheckConstraint('period_end >= period_start', name=op.f('ck_contractor_invoices_period')),
    sa.ForeignKeyConstraint(['contractor_id', 'organization_id'], ['labour_contractors.id', 'labour_contractors.organization_id'], name='fk_contractor_invoices_contractor_id_labour_contractors', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_contractor_invoices_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['work_order_id', 'organization_id'], ['contractor_work_orders.id', 'contractor_work_orders.organization_id'], name='fk_contractor_invoices_work_order_id_contractor_work_orders', ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_contractor_invoices')),
    sa.UniqueConstraint('id', 'organization_id', name='uq_contractor_invoices_id_organization_id'),
    sa.UniqueConstraint('organization_id', 'contractor_id', 'invoice_no', name='uq_contractor_invoices_no')
    )
    op.create_index('ix_contractor_invoices_organization_id', 'contractor_invoices', ['organization_id'], unique=False)
    op.create_index('ix_contractor_invoices_status', 'contractor_invoices', ['organization_id', 'status'], unique=False)
    op.create_table('contractor_payments',
    sa.Column('organization_id', sa.Uuid(), nullable=False),
    sa.Column('invoice_id', sa.Uuid(), nullable=False),
    sa.Column('amount', sa.Numeric(precision=14, scale=2), nullable=False),
    sa.Column('paid_on', sa.Date(), nullable=True),
    sa.Column('mode', sa.String(length=20), nullable=False),
    sa.Column('reference', sa.String(length=80), nullable=True),
    sa.Column('status', sa.String(length=12), server_default='initiated', nullable=False),
    sa.Column('recorded_by', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("mode IN ('bank_transfer', 'cheque', 'cash', 'upi')", name=op.f('ck_contractor_payments_mode')),
    sa.CheckConstraint("status IN ('initiated', 'processed', 'failed')", name=op.f('ck_contractor_payments_status')),
    sa.CheckConstraint('amount > 0', name=op.f('ck_contractor_payments_amount')),
    sa.ForeignKeyConstraint(['invoice_id', 'organization_id'], ['contractor_invoices.id', 'contractor_invoices.organization_id'], name='fk_contractor_payments_invoice_id_contractor_invoices', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_contractor_payments_organization_id_organizations'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_contractor_payments'))
    )
    op.create_index('ix_contractor_payments_invoice_id', 'contractor_payments', ['invoice_id'], unique=False)
    op.create_index('ix_contractor_payments_organization_id', 'contractor_payments', ['organization_id'], unique=False)
    op.create_table('contractor_invoice_muster_rolls',
    sa.Column('organization_id', sa.Uuid(), nullable=False),
    sa.Column('invoice_id', sa.Uuid(), nullable=False),
    sa.Column('muster_roll_id', sa.Uuid(), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.ForeignKeyConstraint(['invoice_id', 'organization_id'], ['contractor_invoices.id', 'contractor_invoices.organization_id'], name='fk_invoice_muster_rolls_invoice_id', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['muster_roll_id', 'organization_id'], ['muster_rolls.id', 'muster_rolls.organization_id'], name='fk_invoice_muster_rolls_muster_roll_id', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_contractor_invoice_muster_rolls_organization_id_organizations'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_contractor_invoice_muster_rolls')),
    sa.UniqueConstraint('muster_roll_id', name='uq_contractor_invoice_muster_rolls_roll')
    )
    op.create_index('ix_invoice_muster_rolls_invoice_id', 'contractor_invoice_muster_rolls', ['invoice_id'], unique=False)
    op.create_index('ix_invoice_muster_rolls_organization_id', 'contractor_invoice_muster_rolls', ['organization_id'], unique=False)
    op.create_table('labour_cost_entries',
    sa.Column('organization_id', sa.Uuid(), nullable=False),
    sa.Column('project_id', sa.Uuid(), nullable=False),
    sa.Column('work_order_id', sa.Uuid(), nullable=False),
    sa.Column('muster_roll_id', sa.Uuid(), nullable=False),
    sa.Column('period', sa.Date(), nullable=False),
    sa.Column('regular_wages', sa.Numeric(precision=14, scale=2), server_default=sa.text('0'), nullable=False),
    sa.Column('overtime_wages', sa.Numeric(precision=14, scale=2), server_default=sa.text('0'), nullable=False),
    sa.Column('total', sa.Numeric(precision=14, scale=2), server_default=sa.text('0'), nullable=False),
    sa.Column('finance_ref', sa.String(length=60), nullable=True),
    sa.Column('posted_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['muster_roll_id', 'organization_id'], ['muster_rolls.id', 'muster_rolls.organization_id'], name='fk_labour_cost_entries_muster_roll_id_muster_rolls', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_labour_cost_entries_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['project_id', 'organization_id'], ['projects.id', 'projects.organization_id'], name='fk_labour_cost_entries_project_id_projects', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['work_order_id', 'organization_id'], ['contractor_work_orders.id', 'contractor_work_orders.organization_id'], name='fk_labour_cost_entries_work_order_id_contractor_work_orders', ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_labour_cost_entries')),
    sa.UniqueConstraint('organization_id', 'muster_roll_id', name='uq_labour_cost_entries_roll')
    )
    op.create_index('ix_labour_cost_entries_organization_id', 'labour_cost_entries', ['organization_id'], unique=False)
    op.create_index('ix_labour_cost_entries_project_period', 'labour_cost_entries', ['project_id', 'period'], unique=False)
    op.create_table('wage_register_lines',
    sa.Column('organization_id', sa.Uuid(), nullable=False),
    sa.Column('register_id', sa.Uuid(), nullable=False),
    sa.Column('worker_id', sa.Uuid(), nullable=False),
    sa.Column('approved_days', sa.Numeric(precision=7, scale=1), server_default=sa.text('0'), nullable=False),
    sa.Column('approved_hours', sa.Numeric(precision=9, scale=2), server_default=sa.text('0'), nullable=False),
    sa.Column('overtime_hours', sa.Numeric(precision=9, scale=2), server_default=sa.text('0'), nullable=False),
    sa.Column('daily_rate', sa.Numeric(precision=14, scale=2), nullable=True),
    sa.Column('gross_wages', sa.Numeric(precision=14, scale=2), server_default=sa.text('0'), nullable=False),
    sa.Column('overtime_amount', sa.Numeric(precision=14, scale=2), server_default=sa.text('0'), nullable=False),
    sa.Column('lawful_deductions', sa.Numeric(precision=14, scale=2), server_default=sa.text('0'), nullable=False),
    sa.Column('net_wages', sa.Numeric(precision=14, scale=2), server_default=sa.text('0'), nullable=False),
    sa.Column('id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.CheckConstraint('approved_days >= 0 AND approved_hours >= 0', name=op.f('ck_wage_register_lines_quantities')),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_wage_register_lines_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['register_id', 'organization_id'], ['wage_registers.id', 'wage_registers.organization_id'], name='fk_wage_register_lines_register_id_wage_registers', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['worker_id', 'organization_id'], ['contractor_workers.id', 'contractor_workers.organization_id'], name='fk_wage_register_lines_worker_id_contractor_workers', ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_wage_register_lines')),
    sa.UniqueConstraint('register_id', 'worker_id', name='uq_wage_register_lines_worker')
    )
    op.create_index('ix_wage_register_lines_organization_id', 'wage_register_lines', ['organization_id'], unique=False)

    for table in NEW_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} "
            "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
        )


def downgrade() -> None:
    for table in NEW_TABLES:
        op.execute(f"DROP POLICY IF EXISTS {table}_tenant ON {table}")
    op.drop_index('ix_wage_register_lines_organization_id', table_name='wage_register_lines')
    op.drop_table('wage_register_lines')
    op.drop_index('ix_labour_cost_entries_project_period', table_name='labour_cost_entries')
    op.drop_index('ix_labour_cost_entries_organization_id', table_name='labour_cost_entries')
    op.drop_table('labour_cost_entries')
    op.drop_index('ix_invoice_muster_rolls_organization_id', table_name='contractor_invoice_muster_rolls')
    op.drop_index('ix_invoice_muster_rolls_invoice_id', table_name='contractor_invoice_muster_rolls')
    op.drop_table('contractor_invoice_muster_rolls')
    op.drop_index('ix_contractor_payments_organization_id', table_name='contractor_payments')
    op.drop_index('ix_contractor_payments_invoice_id', table_name='contractor_payments')
    op.drop_table('contractor_payments')
    op.drop_index('ix_contractor_invoices_status', table_name='contractor_invoices')
    op.drop_index('ix_contractor_invoices_organization_id', table_name='contractor_invoices')
    op.drop_table('contractor_invoices')
    op.drop_index('ix_wage_registers_organization_id', table_name='wage_registers')
    op.drop_index('ix_wage_registers_contractor_period', table_name='wage_registers')
    op.drop_table('wage_registers')
