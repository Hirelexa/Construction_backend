"""sales targets: units to sell per tower per month

Revision ID: 0048
Revises: 0047
Create Date: 2026-12-02 18:00:00

A sales team sets, for each tower and month, how many flats it means to sell and (optionally) the
average price per sq ft it aims for. The report compares them with the bookings: units not sold
in a month are added to the next month's target.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0048"
down_revision: str | None = "0047"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE sales_targets (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          tower_id uuid NOT NULL,
          month date NOT NULL,
          target_units smallint NOT NULL,
          avg_price numeric(14, 2),
          updated_by uuid,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_sales_targets PRIMARY KEY (id),
          CONSTRAINT uq_sales_targets_tower_id_month UNIQUE (tower_id, month),
          CONSTRAINT ck_sales_targets_month CHECK (extract(day FROM month) = 1),
          CONSTRAINT ck_sales_targets_target_units CHECK (target_units >= 0),
          CONSTRAINT ck_sales_targets_avg_price CHECK (avg_price >= 0),
          CONSTRAINT fk_sales_targets_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_sales_targets_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_sales_targets_tower_id_towers
            FOREIGN KEY (tower_id, organization_id) REFERENCES towers (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_sales_targets_updated_by_users
            FOREIGN KEY (updated_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_sales_targets_organization_id ON sales_targets (organization_id)"
    )
    op.execute("CREATE INDEX ix_sales_targets_project_month ON sales_targets (project_id, month)")
    op.execute("ALTER TABLE sales_targets ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE sales_targets FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY sales_targets_tenant ON sales_targets "
        "USING (organization_id = app_org_id()) "
        "WITH CHECK (organization_id = app_org_id())"
    )


def downgrade() -> None:
    op.execute("DROP POLICY sales_targets_tenant ON sales_targets")
    op.execute("DROP TABLE sales_targets")
