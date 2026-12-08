"""work orders, effective-dated rates and worker allocations

Revision ID: 0060
Revises: 0059
Create Date: 2026-12-08 14:30:00

Schema and one data step (docs/HRMS_SCHEMA_AND_STORIES.md section 4.4, decision D9).

* ``contractor_work_orders``, ``work_order_rates`` (effective dated; two rates for the same trade
  and skill cannot overlap) and ``worker_allocations`` (no two active allocations of one worker may
  overlap). Both rules are exclusion constraints and need the ``btree_gist`` extension.
* Every existing ``contractor_deployments`` row becomes a work order ``LEGACY-<8 chars of id>`` with
  one rate row (from ``daily_wage_rate`` and ``overtime_hourly_rate``, effective from
  ``start_date``). Trades are created from the distinct trade names. The deployment is kept, read
  only, with ``work_order_id`` pointing at its work order. Nothing is deleted.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0060"
down_revision: str | None = "0059"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_TABLES = ("contractor_work_orders", "work_order_rates", "worker_allocations")


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
    op.add_column("contractor_deployments", sa.Column("work_order_id", sa.Uuid(), nullable=True))
    op.create_index(
        "ix_contractor_deployments_work_order_id",
        "contractor_deployments",
        ["work_order_id"],
        unique=False,
    )
    op.create_table(
        "contractor_work_orders",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("work_order_no", sa.String(length=40), nullable=False),
        sa.Column("contractor_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("package", sa.String(length=120), nullable=True),
        sa.Column("scope", sa.Text(), nullable=True),
        sa.Column("authorised_manpower", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column(
            "max_overtime_hours_per_day",
            sa.Numeric(precision=4, scale=1),
            server_default=sa.text("4"),
            nullable=False,
        ),
        sa.Column("status", sa.String(length=20), server_default="draft", nullable=False),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('draft', 'active', 'closed')", name=op.f("ck_contractor_work_orders_status")
        ),
        sa.CheckConstraint(
            "authorised_manpower >= 0", name=op.f("ck_contractor_work_orders_manpower")
        ),
        sa.CheckConstraint(
            "end_date IS NULL OR end_date >= start_date",
            name=op.f("ck_contractor_work_orders_date_order"),
        ),
        sa.CheckConstraint(
            "max_overtime_hours_per_day >= 0", name=op.f("ck_contractor_work_orders_max_overtime")
        ),
        sa.ForeignKeyConstraint(
            ["contractor_id", "organization_id"],
            ["labour_contractors.id", "labour_contractors.organization_id"],
            name="fk_contractor_work_orders_contractor_id_labour_contractors",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_contractor_work_orders_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_contractor_work_orders_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_contractor_work_orders")),
        sa.UniqueConstraint("id", "organization_id", name="uq_contractor_work_orders_id_org"),
        sa.UniqueConstraint(
            "organization_id", "work_order_no", name="uq_contractor_work_orders_org_no"
        ),
    )
    op.create_index(
        "ix_contractor_work_orders_contractor_id",
        "contractor_work_orders",
        ["contractor_id"],
        unique=False,
    )
    op.create_index(
        "ix_contractor_work_orders_organization_id",
        "contractor_work_orders",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_contractor_work_orders_project_id",
        "contractor_work_orders",
        ["project_id"],
        unique=False,
    )
    op.create_table(
        "work_order_rates",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("work_order_id", sa.Uuid(), nullable=False),
        sa.Column("trade_id", sa.Uuid(), nullable=False),
        sa.Column("skill_level", sa.String(length=30), server_default="", nullable=False),
        sa.Column("daily_rate", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column(
            "overtime_rate",
            sa.Numeric(precision=14, scale=2),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_to", sa.Date(), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("daily_rate >= 0", name=op.f("ck_work_order_rates_daily_rate")),
        sa.CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name=op.f("ck_work_order_rates_dates"),
        ),
        sa.CheckConstraint("overtime_rate >= 0", name=op.f("ck_work_order_rates_overtime_rate")),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_work_order_rates_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["trade_id", "organization_id"],
            ["trades.id", "trades.organization_id"],
            name="fk_work_order_rates_trade_id_trades",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["work_order_id", "organization_id"],
            ["contractor_work_orders.id", "contractor_work_orders.organization_id"],
            name="fk_work_order_rates_work_order_id_contractor_work_orders",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_work_order_rates")),
    )
    op.create_index(
        "ix_work_order_rates_organization_id", "work_order_rates", ["organization_id"], unique=False
    )
    op.create_index(
        "ix_work_order_rates_work_order_id", "work_order_rates", ["work_order_id"], unique=False
    )
    op.create_table(
        "worker_allocations",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("worker_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("work_site_id", sa.Uuid(), nullable=True),
        sa.Column("work_order_id", sa.Uuid(), nullable=False),
        sa.Column("shift_id", sa.Uuid(), nullable=True),
        sa.Column("supervisor_user_id", sa.Uuid(), nullable=True),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="active", nullable=False),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('active', 'ended')", name=op.f("ck_worker_allocations_status")
        ),
        sa.CheckConstraint(
            "end_date IS NULL OR end_date >= start_date",
            name=op.f("ck_worker_allocations_date_order"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_worker_allocations_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_worker_allocations_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["shift_id", "organization_id"],
            ["hrms_shifts.id", "hrms_shifts.organization_id"],
            name="fk_worker_allocations_shift_id_hrms_shifts",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["work_order_id", "organization_id"],
            ["contractor_work_orders.id", "contractor_work_orders.organization_id"],
            name="fk_worker_allocations_work_order_id_contractor_work_orders",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["work_site_id", "organization_id"],
            ["work_sites.id", "work_sites.organization_id"],
            name="fk_worker_allocations_work_site_id_work_sites",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["worker_id", "organization_id"],
            ["contractor_workers.id", "contractor_workers.organization_id"],
            name="fk_worker_allocations_worker_id_contractor_workers",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_allocations")),
        sa.UniqueConstraint(
            "id", "organization_id", name="uq_worker_allocations_id_organization_id"
        ),
    )
    op.create_index(
        "ix_worker_allocations_organization_id",
        "worker_allocations",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_worker_allocations_work_order_id", "worker_allocations", ["work_order_id"], unique=False
    )
    op.create_index(
        "ix_worker_allocations_worker_id", "worker_allocations", ["worker_id"], unique=False
    )
    # PostgreSQL validates the new foreign key by reading existing deployments.
    op.execute("ALTER TABLE contractor_deployments NO FORCE ROW LEVEL SECURITY")
    op.create_foreign_key(
        "fk_contractor_deployments_work_order_id_contractor_work_orders",
        "contractor_deployments",
        "contractor_work_orders",
        ["work_order_id", "organization_id"],
        ["id", "organization_id"],
        ondelete="RESTRICT",
    )

    op.execute(
        "ALTER TABLE work_order_rates ADD CONSTRAINT ex_work_order_rates_no_overlap "
        "EXCLUDE USING gist (work_order_id WITH =, trade_id WITH =, skill_level WITH =, "
        "daterange(effective_from, effective_to, '[]') WITH &&)"
    )
    op.execute(
        "ALTER TABLE worker_allocations ADD CONSTRAINT ex_worker_allocations_no_overlap "
        "EXCLUDE USING gist (worker_id WITH =, daterange(start_date, end_date, '[]') WITH &&) "
        "WHERE (status = 'active')"
    )
    for table in NEW_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} "
            "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
        )

    # D9: convert each existing deployment to a work order plus one rate, keeping its headcount.
    for table in (
        "contractor_deployments",
        "muster_rolls",
        "trades",
        "contractor_work_orders",
        "work_order_rates",
    ):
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
        UPDATE contractor_deployments AS d
        SET work_order_id = wo.id
        FROM contractor_work_orders AS wo
        WHERE d.work_order_id IS NULL
          AND wo.organization_id = d.organization_id
          AND wo.work_order_no =
              'LEGACY-' || upper(substr(replace(d.id::text, '-', ''), 1, 8))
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
    for table in (
        "contractor_deployments",
        "muster_rolls",
        "trades",
        "contractor_work_orders",
        "work_order_rates",
    ):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    """Drops the three tables, so work orders entered after this migration are lost. The legacy
    deployments are untouched; they only lose their ``work_order_id``."""
    op.drop_constraint(
        "fk_contractor_deployments_work_order_id_contractor_work_orders",
        "contractor_deployments",
        type_="foreignkey",
    )
    op.drop_index("ix_contractor_deployments_work_order_id", table_name="contractor_deployments")
    op.drop_column("contractor_deployments", "work_order_id")
    op.drop_index("ix_worker_allocations_worker_id", table_name="worker_allocations")
    op.drop_index("ix_worker_allocations_work_order_id", table_name="worker_allocations")
    op.drop_index("ix_worker_allocations_organization_id", table_name="worker_allocations")
    op.drop_table("worker_allocations")
    op.drop_index("ix_work_order_rates_work_order_id", table_name="work_order_rates")
    op.drop_index("ix_work_order_rates_organization_id", table_name="work_order_rates")
    op.drop_table("work_order_rates")
    op.drop_index("ix_contractor_work_orders_project_id", table_name="contractor_work_orders")
    op.drop_index("ix_contractor_work_orders_organization_id", table_name="contractor_work_orders")
    op.drop_index("ix_contractor_work_orders_contractor_id", table_name="contractor_work_orders")
    op.drop_table("contractor_work_orders")
