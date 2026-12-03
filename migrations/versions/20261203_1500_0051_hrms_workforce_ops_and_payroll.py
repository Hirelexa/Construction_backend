"""hrms workforce ops: shifts, rosters, leave, timesheets, payroll and performance

Revision ID: 0051
Revises: 0050
Create Date: 2026-12-03 15:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0051"
down_revision: str | None = "0050"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = (
    "hrms_appraisals",
    "hrms_payslips",
    "hrms_pay_runs",
    "hrms_salary_structures",
    "hrms_timesheets",
    "hrms_leave_requests",
    "hrms_leave_policies",
    "hrms_rosters",
    "hrms_shifts",
)


def upgrade() -> None:
    op.execute("""
        CREATE TABLE hrms_shifts (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          name varchar(80) NOT NULL,
          start_time varchar(5) NOT NULL,
          end_time varchar(5) NOT NULL,
          break_minutes smallint NOT NULL DEFAULT 30,
          overtime_threshold_hours numeric(4, 2) NOT NULL DEFAULT 8.00,
          is_night_shift boolean NOT NULL DEFAULT false,
          status varchar(20) NOT NULL DEFAULT 'active',
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_hrms_shifts PRIMARY KEY (id),
          CONSTRAINT ck_hrms_shifts_break_minutes
            CHECK (break_minutes >= 0 AND break_minutes <= 240),
          CONSTRAINT ck_hrms_shifts_overtime_threshold_hours
            CHECK (overtime_threshold_hours > 0 AND overtime_threshold_hours <= 24),
          CONSTRAINT ck_hrms_shifts_status CHECK (status IN ('active', 'inactive')),
          CONSTRAINT uq_hrms_shifts_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT uq_hrms_shifts_organization_id_name UNIQUE (organization_id, name),
          CONSTRAINT fk_hrms_shifts_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_hrms_shifts_organization_id ON hrms_shifts (organization_id)")

    op.execute("""
        CREATE TABLE hrms_rosters (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          shift_id uuid NOT NULL,
          employee_code varchar(40) NOT NULL,
          employee_name varchar(120) NOT NULL,
          employee_id uuid,
          user_id uuid,
          start_date date NOT NULL,
          end_date date NOT NULL,
          notes varchar(300),
          status varchar(20) NOT NULL DEFAULT 'scheduled',
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_hrms_rosters PRIMARY KEY (id),
          CONSTRAINT ck_hrms_rosters_date_order CHECK (end_date >= start_date),
          CONSTRAINT ck_hrms_rosters_status
            CHECK (status IN ('scheduled', 'active', 'completed', 'cancelled')),
          CONSTRAINT fk_hrms_rosters_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_hrms_rosters_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_hrms_rosters_shift_id_hrms_shifts
            FOREIGN KEY (shift_id, organization_id) REFERENCES hrms_shifts (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_hrms_rosters_user_id_users
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute("CREATE INDEX ix_hrms_rosters_organization_id ON hrms_rosters (organization_id)")
    op.execute(
        "CREATE INDEX ix_hrms_rosters_project_dates ON hrms_rosters (project_id, start_date, end_date)"
    )

    op.execute("""
        CREATE TABLE hrms_leave_policies (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          name varchar(60) NOT NULL,
          code varchar(20) NOT NULL,
          annual_quota_days numeric(5, 1) NOT NULL,
          is_paid boolean NOT NULL DEFAULT true,
          status varchar(20) NOT NULL DEFAULT 'active',
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_hrms_leave_policies PRIMARY KEY (id),
          CONSTRAINT ck_hrms_leave_policies_annual_quota_days
            CHECK (annual_quota_days >= 0 AND annual_quota_days <= 365),
          CONSTRAINT ck_hrms_leave_policies_status CHECK (status IN ('active', 'inactive')),
          CONSTRAINT uq_hrms_leave_policies_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT uq_hrms_leave_policies_organization_id_name UNIQUE (organization_id, name),
          CONSTRAINT fk_hrms_leave_policies_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX ix_hrms_leave_policies_organization_id "
        "ON hrms_leave_policies (organization_id)"
    )

    op.execute("""
        CREATE TABLE hrms_leave_requests (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          policy_id uuid NOT NULL,
          employee_code varchar(40) NOT NULL,
          employee_name varchar(120) NOT NULL,
          employee_id uuid,
          user_id uuid,
          start_date date NOT NULL,
          end_date date NOT NULL,
          days_count numeric(5, 1) NOT NULL,
          reason varchar(300),
          status varchar(20) NOT NULL DEFAULT 'pending',
          reviewed_by uuid,
          reviewed_at timestamptz,
          review_note varchar(300),
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_hrms_leave_requests PRIMARY KEY (id),
          CONSTRAINT ck_hrms_leave_requests_date_order CHECK (end_date >= start_date),
          CONSTRAINT ck_hrms_leave_requests_days_count CHECK (days_count > 0),
          CONSTRAINT ck_hrms_leave_requests_status
            CHECK (status IN ('pending', 'approved', 'rejected', 'cancelled')),
          CONSTRAINT fk_hrms_leave_requests_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_hrms_leave_requests_policy_id_hrms_leave_policies
            FOREIGN KEY (policy_id, organization_id)
            REFERENCES hrms_leave_policies (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_hrms_leave_requests_user_id_users
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_hrms_leave_requests_reviewed_by_users
            FOREIGN KEY (reviewed_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_hrms_leave_requests_organization_id "
        "ON hrms_leave_requests (organization_id)"
    )
    op.execute(
        "CREATE INDEX ix_hrms_leave_requests_org_status "
        "ON hrms_leave_requests (organization_id, status)"
    )

    op.execute("""
        CREATE TABLE hrms_timesheets (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          employee_code varchar(40) NOT NULL,
          employee_name varchar(120) NOT NULL,
          employee_id uuid,
          user_id uuid,
          work_date date NOT NULL,
          task_category varchar(80) NOT NULL,
          regular_hours numeric(5, 2) NOT NULL,
          overtime_hours numeric(5, 2) NOT NULL DEFAULT 0,
          notes varchar(300),
          status varchar(20) NOT NULL DEFAULT 'draft',
          approved_by uuid,
          approved_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_hrms_timesheets PRIMARY KEY (id),
          CONSTRAINT ck_hrms_timesheets_regular_hours
            CHECK (regular_hours >= 0 AND regular_hours <= 24),
          CONSTRAINT ck_hrms_timesheets_overtime_hours
            CHECK (overtime_hours >= 0 AND overtime_hours <= 24),
          CONSTRAINT ck_hrms_timesheets_total_hours
            CHECK (regular_hours + overtime_hours > 0 AND regular_hours + overtime_hours <= 24),
          CONSTRAINT ck_hrms_timesheets_status
            CHECK (status IN ('draft', 'submitted', 'approved', 'rejected')),
          CONSTRAINT uq_hrms_timesheets_employee_day
            UNIQUE (organization_id, project_id, employee_code, work_date),
          CONSTRAINT fk_hrms_timesheets_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_hrms_timesheets_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_hrms_timesheets_user_id_users
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_hrms_timesheets_approved_by_users
            FOREIGN KEY (approved_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_hrms_timesheets_organization_id ON hrms_timesheets (organization_id)"
    )
    op.execute(
        "CREATE INDEX ix_hrms_timesheets_project_date ON hrms_timesheets (project_id, work_date)"
    )

    op.execute("""
        CREATE TABLE hrms_salary_structures (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          employee_code varchar(40) NOT NULL,
          employee_name varchar(120) NOT NULL,
          employee_id uuid,
          user_id uuid,
          basic_pay numeric(14, 2) NOT NULL,
          allowances numeric(14, 2) NOT NULL DEFAULT 0,
          deductions numeric(14, 2) NOT NULL DEFAULT 0,
          overtime_hourly_rate numeric(14, 2) NOT NULL DEFAULT 0,
          effective_from date NOT NULL,
          status varchar(20) NOT NULL DEFAULT 'active',
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_hrms_salary_structures PRIMARY KEY (id),
          CONSTRAINT ck_hrms_salary_structures_basic_pay CHECK (basic_pay >= 0),
          CONSTRAINT ck_hrms_salary_structures_allowances CHECK (allowances >= 0),
          CONSTRAINT ck_hrms_salary_structures_deductions CHECK (deductions >= 0),
          CONSTRAINT ck_hrms_salary_structures_overtime_hourly_rate
            CHECK (overtime_hourly_rate >= 0),
          CONSTRAINT ck_hrms_salary_structures_status CHECK (status IN ('active', 'inactive')),
          CONSTRAINT uq_hrms_salary_structures_organization_id_employee_code
            UNIQUE (organization_id, employee_code),
          CONSTRAINT fk_hrms_salary_structures_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_hrms_salary_structures_user_id_users
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_hrms_salary_structures_organization_id "
        "ON hrms_salary_structures (organization_id)"
    )

    op.execute("""
        CREATE TABLE hrms_pay_runs (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          pay_month date NOT NULL,
          status varchar(20) NOT NULL DEFAULT 'draft',
          employee_count integer NOT NULL DEFAULT 0,
          total_gross numeric(14, 2) NOT NULL DEFAULT 0,
          total_deductions numeric(14, 2) NOT NULL DEFAULT 0,
          total_net numeric(14, 2) NOT NULL DEFAULT 0,
          approved_at timestamptz,
          paid_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_hrms_pay_runs PRIMARY KEY (id),
          CONSTRAINT ck_hrms_pay_runs_pay_month CHECK (extract(day FROM pay_month) = 1),
          CONSTRAINT ck_hrms_pay_runs_status CHECK (status IN ('draft', 'approved', 'paid')),
          CONSTRAINT ck_hrms_pay_runs_totals
            CHECK (total_gross >= 0 AND total_deductions >= 0 AND total_net >= 0),
          CONSTRAINT ck_hrms_pay_runs_employee_count CHECK (employee_count >= 0),
          CONSTRAINT uq_hrms_pay_runs_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT uq_hrms_pay_runs_organization_id_pay_month
            UNIQUE (organization_id, pay_month),
          CONSTRAINT fk_hrms_pay_runs_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_hrms_pay_runs_organization_id ON hrms_pay_runs (organization_id)")

    op.execute("""
        CREATE TABLE hrms_payslips (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          pay_run_id uuid NOT NULL,
          employee_code varchar(40) NOT NULL,
          employee_name varchar(120) NOT NULL,
          employee_id uuid,
          basic_pay numeric(14, 2) NOT NULL,
          allowances numeric(14, 2) NOT NULL,
          overtime_hours numeric(7, 2) NOT NULL,
          overtime_pay numeric(14, 2) NOT NULL,
          gross_pay numeric(14, 2) NOT NULL,
          unpaid_leave_days numeric(5, 1) NOT NULL,
          lop_deduction numeric(14, 2) NOT NULL,
          other_deductions numeric(14, 2) NOT NULL,
          net_pay numeric(14, 2) NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_hrms_payslips PRIMARY KEY (id),
          CONSTRAINT ck_hrms_payslips_amounts CHECK (
            basic_pay >= 0 AND allowances >= 0 AND overtime_pay >= 0 AND gross_pay >= 0
            AND lop_deduction >= 0 AND other_deductions >= 0 AND net_pay >= 0
          ),
          CONSTRAINT ck_hrms_payslips_units
            CHECK (unpaid_leave_days >= 0 AND overtime_hours >= 0),
          CONSTRAINT uq_hrms_payslips_pay_run_id_employee_code
            UNIQUE (pay_run_id, employee_code),
          CONSTRAINT fk_hrms_payslips_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_hrms_payslips_pay_run_id_hrms_pay_runs
            FOREIGN KEY (pay_run_id, organization_id)
            REFERENCES hrms_pay_runs (id, organization_id) ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_hrms_payslips_organization_id ON hrms_payslips (organization_id)")
    op.execute("CREATE INDEX ix_hrms_payslips_pay_run_id ON hrms_payslips (pay_run_id)")

    op.execute("""
        CREATE TABLE hrms_appraisals (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid,
          cycle_name varchar(80) NOT NULL,
          employee_code varchar(40) NOT NULL,
          employee_name varchar(120) NOT NULL,
          employee_id uuid,
          reviewer_name varchar(120) NOT NULL,
          goals_summary varchar(500),
          self_rating smallint,
          manager_rating smallint,
          remarks varchar(500),
          status varchar(20) NOT NULL DEFAULT 'self_review',
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_hrms_appraisals PRIMARY KEY (id),
          CONSTRAINT ck_hrms_appraisals_self_rating
            CHECK (self_rating IS NULL OR (self_rating >= 1 AND self_rating <= 5)),
          CONSTRAINT ck_hrms_appraisals_manager_rating
            CHECK (manager_rating IS NULL OR (manager_rating >= 1 AND manager_rating <= 5)),
          CONSTRAINT ck_hrms_appraisals_status
            CHECK (status IN ('self_review', 'manager_review', 'completed')),
          CONSTRAINT fk_hrms_appraisals_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_hrms_appraisals_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_hrms_appraisals_organization_id ON hrms_appraisals (organization_id)"
    )

    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} "
            "USING (organization_id = app_org_id()) "
            "WITH CHECK (organization_id = app_org_id())"
        )


def downgrade() -> None:
    for table in _TABLES:
        op.execute(f"DROP POLICY {table}_tenant ON {table}")
        op.execute(f"DROP TABLE {table}")
