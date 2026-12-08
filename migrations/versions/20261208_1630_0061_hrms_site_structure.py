"""site locations, construction activities, and site assignments

Revision ID: 0061
Revises: 0060
Create Date: 2026-12-08 16:30:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0061"
down_revision: str | None = "0060"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT_TABLES = ("site_locations", "construction_activities", "site_assignments")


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
    op.execute("""
        CREATE TABLE site_locations (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          work_site_id uuid NOT NULL,
          tower text,
          floor text,
          zone text,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_site_locations PRIMARY KEY (id),
          CONSTRAINT uq_site_locations_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT ck_site_locations_location_component_required
            CHECK (tower IS NOT NULL OR floor IS NOT NULL OR zone IS NOT NULL),
          CONSTRAINT ck_site_locations_location_component_nonempty CHECK (
            (tower IS NULL OR btrim(tower) <> '') AND
            (floor IS NULL OR btrim(floor) <> '') AND
            (zone IS NULL OR btrim(zone) <> '')
          ),
          CONSTRAINT fk_site_locations_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_site_locations_work_site_id_work_sites
            FOREIGN KEY (work_site_id, organization_id)
            REFERENCES work_sites (id, organization_id) ON DELETE CASCADE
        )""")
    op.execute("""
        CREATE UNIQUE INDEX uq_site_locations_hierarchy
        ON site_locations (
          work_site_id,
          coalesce(tower, ''),
          coalesce(floor, ''),
          coalesce(zone, '')
        )
    """)

    op.execute("""
        CREATE TABLE construction_activities (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          code varchar(40) NOT NULL,
          name varchar(160) NOT NULL,
          wbs_ref varchar(80),
          uom varchar(30) NOT NULL,
          parent_id uuid,
          status varchar(20) NOT NULL DEFAULT 'active',
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_construction_activities PRIMARY KEY (id),
          CONSTRAINT uq_construction_activities_id_project_organization
            UNIQUE (id, project_id, organization_id),
          CONSTRAINT uq_construction_activities_project_code UNIQUE (project_id, code),
          CONSTRAINT ck_construction_activities_status
            CHECK (status IN ('active', 'inactive')),
          CONSTRAINT ck_construction_activities_code_nonempty CHECK (btrim(code) <> ''),
          CONSTRAINT ck_construction_activities_name_nonempty CHECK (btrim(name) <> ''),
          CONSTRAINT ck_construction_activities_uom_nonempty CHECK (btrim(uom) <> ''),
          CONSTRAINT fk_construction_activities_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_construction_activities_project_id_projects
            FOREIGN KEY (project_id, organization_id)
            REFERENCES projects (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_construction_activities_parent_same_project
            FOREIGN KEY (parent_id, project_id, organization_id)
            REFERENCES construction_activities (id, project_id, organization_id)
        )""")
    op.execute(
        "CREATE INDEX ix_construction_activities_project_status "
        "ON construction_activities (project_id, status)"
    )

    op.execute("""
        CREATE TABLE site_assignments (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          account_id uuid NOT NULL,
          project_id uuid NOT NULL,
          work_site_id uuid,
          role varchar(30) NOT NULL,
          delegated_by_account uuid,
          valid_from date NOT NULL,
          valid_to date,
          status varchar(20) NOT NULL DEFAULT 'active',
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_site_assignments PRIMARY KEY (id),
          CONSTRAINT uq_site_assignments_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT ck_site_assignments_role
            CHECK (role IN ('site_manager', 'site_supervisor')),
          CONSTRAINT ck_site_assignments_status CHECK (status IN ('active', 'revoked')),
          CONSTRAINT ck_site_assignments_valid_window
            CHECK (valid_to IS NULL OR valid_to >= valid_from),
          CONSTRAINT fk_site_assignments_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_site_assignments_account_id_accounts
            FOREIGN KEY (account_id) REFERENCES accounts (id) ON DELETE CASCADE,
          CONSTRAINT fk_site_assignments_project_id_projects
            FOREIGN KEY (project_id, organization_id)
            REFERENCES projects (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_site_assignments_work_site_id_work_sites
            FOREIGN KEY (work_site_id, project_id, organization_id)
            REFERENCES work_sites (id, project_id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_site_assignments_delegated_by_account_accounts
            FOREIGN KEY (delegated_by_account) REFERENCES accounts (id) ON DELETE SET NULL
        )""")
    op.execute("""
        CREATE UNIQUE INDEX uq_site_assignments_active_scope
        ON site_assignments (
          account_id,
          project_id,
          coalesce(work_site_id, '00000000-0000-0000-0000-000000000000'::uuid),
          role
        )
        WHERE status = 'active'
    """)
    op.execute(
        "CREATE INDEX ix_site_assignments_project_status "
        "ON site_assignments (project_id, status)"
    )
    op.execute(
        "CREATE INDEX ix_site_assignments_account_dates "
        "ON site_assignments (account_id, valid_from, valid_to)"
    )

    for table in TENANT_TABLES:
        _tenant(table)


def downgrade() -> None:
    for table in reversed(TENANT_TABLES):
        op.drop_table(table)
