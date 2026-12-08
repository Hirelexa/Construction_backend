"""work orders, effective-dated rates, and worker allocations

Revision ID: 0060
Revises: 0059
Create Date: 2026-12-08 16:00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0060"
down_revision: str | None = "0059"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT_TABLES = ("contractor_work_orders", "work_order_rates", "worker_allocations")


def _tenant(table: str) -> None:
    op.execute(f"CREATE INDEX ix_{table}_organization_id ON {table} (organization_id)")
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {table}_tenant ON {table} "
        "USING (organization_id = app_org_id()) "
        "WITH CHECK (organization_id = app_org_id())"
    )


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
    op.create_unique_constraint(
        op.f("uq_work_sites_id_project_organization"),
        "work_sites",
        ["id", "project_id", "organization_id"],
    )

    op.execute("""
        CREATE TABLE contractor_work_orders (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          contractor_id uuid NOT NULL,
          project_id uuid NOT NULL,
          work_order_no varchar(60) NOT NULL,
          package varchar(120),
          scope text,
          authorised_manpower integer NOT NULL,
          start_date date NOT NULL,
          end_date date,
          max_overtime_hours_per_day numeric(4, 1) NOT NULL DEFAULT 4.0,
          status varchar(20) NOT NULL DEFAULT 'draft',
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_contractor_work_orders PRIMARY KEY (id),
          CONSTRAINT uq_contractor_work_orders_id_organization_id
            UNIQUE (id, organization_id),
          CONSTRAINT uq_contractor_work_orders_id_project_organization
            UNIQUE (id, project_id, organization_id),
          CONSTRAINT uq_contractor_work_orders_no
            UNIQUE (organization_id, work_order_no),
          CONSTRAINT ck_contractor_work_orders_authorised_manpower
            CHECK (authorised_manpower >= 0),
          CONSTRAINT ck_contractor_work_orders_date_order
            CHECK (end_date IS NULL OR end_date >= start_date),
          CONSTRAINT ck_contractor_work_orders_max_overtime_hours_per_day
            CHECK (max_overtime_hours_per_day >= 0 AND max_overtime_hours_per_day <= 24),
          CONSTRAINT ck_contractor_work_orders_status
            CHECK (status IN ('draft', 'active', 'closed')),
          CONSTRAINT fk_contractor_work_orders_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_contractor_work_orders_contractor_id_labour_contractors
            FOREIGN KEY (contractor_id, organization_id)
            REFERENCES labour_contractors (id, organization_id) ON DELETE RESTRICT,
          CONSTRAINT fk_contractor_work_orders_project_id_projects
            FOREIGN KEY (project_id, organization_id)
            REFERENCES projects (id, organization_id) ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX ix_contractor_work_orders_project_status "
        "ON contractor_work_orders (project_id, status)"
    )

    op.execute("""
        CREATE TABLE work_order_rates (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          work_order_id uuid NOT NULL,
          trade_id uuid NOT NULL,
          skill_level varchar(30) NOT NULL,
          daily_rate numeric(14, 2) NOT NULL,
          overtime_rate numeric(14, 2) NOT NULL,
          effective_from date NOT NULL,
          effective_to date,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_work_order_rates PRIMARY KEY (id),
          CONSTRAINT uq_work_order_rates_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT ck_work_order_rates_daily_rate CHECK (daily_rate >= 0),
          CONSTRAINT ck_work_order_rates_overtime_rate CHECK (overtime_rate >= 0),
          CONSTRAINT ck_work_order_rates_effective_window
            CHECK (effective_to IS NULL OR effective_to >= effective_from),
          CONSTRAINT fk_work_order_rates_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_work_order_rates_work_order_id_contractor_work_orders
            FOREIGN KEY (work_order_id, organization_id)
            REFERENCES contractor_work_orders (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_work_order_rates_trade_id_trades
            FOREIGN KEY (trade_id, organization_id)
            REFERENCES trades (id, organization_id) ON DELETE RESTRICT,
          CONSTRAINT ex_work_order_rates_no_overlap
            EXCLUDE USING gist (
              work_order_id WITH =,
              trade_id WITH =,
              skill_level WITH =,
              daterange(effective_from, effective_to, '[]') WITH &&
            )
        )""")
    op.execute(
        "CREATE INDEX ix_work_order_rates_lookup "
        "ON work_order_rates (work_order_id, trade_id, skill_level)"
    )

    op.execute("""
        CREATE TABLE worker_allocations (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          worker_id uuid NOT NULL,
          project_id uuid NOT NULL,
          work_site_id uuid,
          work_order_id uuid NOT NULL,
          shift_id uuid,
          supervisor_user_id uuid,
          start_date date NOT NULL,
          end_date date,
          status varchar(20) NOT NULL DEFAULT 'active',
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_worker_allocations PRIMARY KEY (id),
          CONSTRAINT uq_worker_allocations_id_organization_id
            UNIQUE (id, organization_id),
          CONSTRAINT ck_worker_allocations_date_order
            CHECK (end_date IS NULL OR end_date >= start_date),
          CONSTRAINT ck_worker_allocations_status CHECK (status IN ('active', 'ended')),
          CONSTRAINT fk_worker_allocations_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_worker_allocations_worker_id_contractor_workers
            FOREIGN KEY (worker_id, organization_id)
            REFERENCES contractor_workers (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_worker_allocations_project_id_projects
            FOREIGN KEY (project_id, organization_id)
            REFERENCES projects (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_worker_allocations_work_order_project_organization
            FOREIGN KEY (work_order_id, project_id, organization_id)
            REFERENCES contractor_work_orders (id, project_id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_worker_allocations_work_site_id_work_sites
            FOREIGN KEY (work_site_id, project_id, organization_id)
            REFERENCES work_sites (id, project_id, organization_id),
          CONSTRAINT fk_worker_allocations_shift_id_hrms_shifts
            FOREIGN KEY (shift_id, organization_id)
            REFERENCES hrms_shifts (id, organization_id),
          CONSTRAINT fk_worker_allocations_supervisor_user_id_users
            FOREIGN KEY (supervisor_user_id) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT ex_worker_allocations_active_no_overlap
            EXCLUDE USING gist (
              worker_id WITH =,
              daterange(start_date, end_date, '[]') WITH &&
            ) WHERE (status = 'active')
        )""")
    op.execute(
        "CREATE INDEX ix_worker_allocations_worker_status "
        "ON worker_allocations (worker_id, status)"
    )
    op.execute(
        "CREATE INDEX ix_worker_allocations_project_dates "
        "ON worker_allocations (project_id, start_date, end_date)"
    )

    op.add_column(
        "contractor_deployments",
        sa.Column("work_order_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_contractor_deployments_work_order_id_contractor_work_orders"),
        "contractor_deployments",
        "contractor_work_orders",
        ["work_order_id", "organization_id"],
        ["id", "organization_id"],
    )

    for table in ("contractor_deployments", "muster_rolls"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("""
        INSERT INTO trades (organization_id, code, name, skill_category, standard_unit)
        SELECT DISTINCT
          organization_id,
          'LEGACY-' || upper(substr(
            md5(lower(coalesce(nullif(btrim(trade), ''), 'Unspecified'))), 1, 8
          )),
          left(coalesce(nullif(btrim(trade), ''), 'Unspecified'), 120),
          left(coalesce(nullif(btrim(trade), ''), 'Unspecified'), 60),
          'day'
        FROM contractor_deployments
        ON CONFLICT (organization_id, code) DO NOTHING
    """)
    op.execute("""
        INSERT INTO contractor_work_orders (
          organization_id, contractor_id, project_id, work_order_no, package, scope,
          authorised_manpower, start_date, end_date, max_overtime_hours_per_day, status
        )
        SELECT
          d.organization_id,
          d.contractor_id,
          d.project_id,
          'LEGACY-' || upper(substr(replace(d.id::text, '-', ''), 1, 8)),
          left(d.trade, 120),
          'Migrated from contractor deployment',
          coalesce((
            SELECT max(m.headcount)
            FROM muster_rolls AS m
            WHERE m.deployment_id = d.id AND m.organization_id = d.organization_id
          ), 0),
          d.start_date,
          d.end_date,
          4.0,
          CASE WHEN d.status = 'completed' THEN 'closed' ELSE 'active' END
        FROM contractor_deployments AS d
    """)
    op.execute("""
        INSERT INTO work_order_rates (
          organization_id, work_order_id, trade_id, skill_level,
          daily_rate, overtime_rate, effective_from
        )
        SELECT
          d.organization_id,
          wo.id,
          t.id,
          'legacy',
          d.daily_wage_rate,
          d.overtime_hourly_rate,
          d.start_date
        FROM contractor_deployments AS d
        JOIN contractor_work_orders AS wo
          ON wo.organization_id = d.organization_id
         AND wo.work_order_no =
             'LEGACY-' || upper(substr(replace(d.id::text, '-', ''), 1, 8))
        JOIN trades AS t
          ON t.organization_id = d.organization_id
         AND t.code = 'LEGACY-' || upper(substr(
           md5(lower(coalesce(nullif(btrim(d.trade), ''), 'Unspecified'))), 1, 8
         ))
    """)
    for table in ("contractor_deployments", "muster_rolls"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")

    for table in TENANT_TABLES:
        _tenant(table)


def downgrade() -> None:
    op.drop_constraint(
        op.f("fk_contractor_deployments_work_order_id_contractor_work_orders"),
        "contractor_deployments",
        type_="foreignkey",
    )
    op.drop_column("contractor_deployments", "work_order_id")
    for table in reversed(TENANT_TABLES):
        op.drop_table(table)
    op.drop_constraint(
        op.f("uq_work_sites_id_project_organization"),
        "work_sites",
        type_="unique",
    )
