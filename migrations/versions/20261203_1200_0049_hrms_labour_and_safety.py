"""hrms operations: contract labour and safety compliance

Revision ID: 0049
Revises: 0048
Create Date: 2026-12-03 12:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0049"
down_revision: str | None = "0048"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = (
    "safety_incidents",
    "toolbox_talks",
    "safety_permits",
    "muster_rolls",
    "contractor_deployments",
    "labour_contractors",
)


def upgrade() -> None:
    op.execute("""
        CREATE TABLE labour_contractors (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          name varchar(120) NOT NULL,
          trade varchar(60) NOT NULL,
          contact_person varchar(120),
          phone varchar(30),
          registration_no varchar(60),
          status varchar(20) NOT NULL DEFAULT 'active',
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_labour_contractors PRIMARY KEY (id),
          CONSTRAINT ck_labour_contractors_status CHECK (status IN ('active', 'inactive')),
          CONSTRAINT uq_labour_contractors_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT uq_labour_contractors_organization_id_name UNIQUE (organization_id, name),
          CONSTRAINT fk_labour_contractors_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX ix_labour_contractors_organization_id ON labour_contractors (organization_id)"
    )

    op.execute("""
        CREATE TABLE contractor_deployments (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          contractor_id uuid NOT NULL,
          trade varchar(60) NOT NULL,
          daily_wage_rate numeric(14, 2) NOT NULL,
          overtime_hourly_rate numeric(14, 2) NOT NULL DEFAULT 0,
          start_date date NOT NULL,
          end_date date,
          status varchar(20) NOT NULL DEFAULT 'active',
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_contractor_deployments PRIMARY KEY (id),
          CONSTRAINT ck_contractor_deployments_daily_wage_rate CHECK (daily_wage_rate >= 0),
          CONSTRAINT ck_contractor_deployments_overtime_hourly_rate
            CHECK (overtime_hourly_rate >= 0),
          CONSTRAINT ck_contractor_deployments_date_order
            CHECK (end_date IS NULL OR end_date >= start_date),
          CONSTRAINT ck_contractor_deployments_status CHECK (status IN ('active', 'completed')),
          CONSTRAINT uq_contractor_deployments_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_contractor_deployments_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_contractor_deployments_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_contractor_deployments_contractor_id_labour_contractors
            FOREIGN KEY (contractor_id, organization_id)
            REFERENCES labour_contractors (id, organization_id) ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX ix_contractor_deployments_organization_id "
        "ON contractor_deployments (organization_id)"
    )
    op.execute(
        "CREATE INDEX ix_contractor_deployments_project_status "
        "ON contractor_deployments (project_id, status)"
    )

    op.execute("""
        CREATE TABLE muster_rolls (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          deployment_id uuid NOT NULL,
          work_date date NOT NULL,
          headcount smallint NOT NULL,
          overtime_hours numeric(7, 2) NOT NULL DEFAULT 0,
          total_wage numeric(14, 2) NOT NULL,
          notes varchar(300),
          recorded_by uuid,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_muster_rolls PRIMARY KEY (id),
          CONSTRAINT ck_muster_rolls_headcount CHECK (headcount > 0 AND headcount <= 5000),
          CONSTRAINT ck_muster_rolls_overtime_hours CHECK (overtime_hours >= 0),
          CONSTRAINT ck_muster_rolls_total_wage CHECK (total_wage >= 0),
          CONSTRAINT uq_muster_rolls_deployment_id_work_date UNIQUE (deployment_id, work_date),
          CONSTRAINT fk_muster_rolls_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_muster_rolls_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_muster_rolls_deployment_id_contractor_deployments
            FOREIGN KEY (deployment_id, organization_id)
            REFERENCES contractor_deployments (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_muster_rolls_recorded_by_users
            FOREIGN KEY (recorded_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute("CREATE INDEX ix_muster_rolls_organization_id ON muster_rolls (organization_id)")
    op.execute("CREATE INDEX ix_muster_rolls_project_date ON muster_rolls (project_id, work_date)")

    op.execute("""
        CREATE TABLE safety_permits (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          title varchar(160) NOT NULL,
          permit_type varchar(30) NOT NULL,
          location varchar(120) NOT NULL,
          valid_from timestamptz NOT NULL,
          valid_to timestamptz NOT NULL,
          status varchar(20) NOT NULL DEFAULT 'draft',
          issuer_name varchar(120),
          remarks varchar(500),
          created_by uuid,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_safety_permits PRIMARY KEY (id),
          CONSTRAINT ck_safety_permits_permit_type CHECK (
            permit_type IN (
              'hot_work', 'height', 'excavation', 'electrical', 'confined_space', 'general'
            )
          ),
          CONSTRAINT ck_safety_permits_valid_window CHECK (valid_to >= valid_from),
          CONSTRAINT ck_safety_permits_status CHECK (
            status IN ('draft', 'active', 'closed', 'revoked')
          ),
          CONSTRAINT fk_safety_permits_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_safety_permits_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_safety_permits_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute("CREATE INDEX ix_safety_permits_organization_id ON safety_permits (organization_id)")
    op.execute(
        "CREATE INDEX ix_safety_permits_project_status ON safety_permits (project_id, status)"
    )

    op.execute("""
        CREATE TABLE toolbox_talks (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          talk_date date NOT NULL,
          topic varchar(160) NOT NULL,
          conductor_name varchar(120) NOT NULL,
          attendee_count smallint NOT NULL,
          summary varchar(500),
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_toolbox_talks PRIMARY KEY (id),
          CONSTRAINT ck_toolbox_talks_attendee_count
            CHECK (attendee_count >= 1 AND attendee_count <= 5000),
          CONSTRAINT fk_toolbox_talks_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_toolbox_talks_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_toolbox_talks_organization_id ON toolbox_talks (organization_id)")
    op.execute(
        "CREATE INDEX ix_toolbox_talks_project_date ON toolbox_talks (project_id, talk_date)"
    )

    op.execute("""
        CREATE TABLE safety_incidents (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          record_type varchar(20) NOT NULL,
          title varchar(160) NOT NULL,
          severity varchar(20) NOT NULL,
          location varchar(120) NOT NULL,
          reported_date date NOT NULL,
          status varchar(20) NOT NULL DEFAULT 'open',
          corrective_action varchar(500),
          resolved_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_safety_incidents PRIMARY KEY (id),
          CONSTRAINT ck_safety_incidents_record_type
            CHECK (record_type IN ('inspection', 'incident', 'near_miss')),
          CONSTRAINT ck_safety_incidents_severity
            CHECK (severity IN ('low', 'medium', 'high', 'critical')),
          CONSTRAINT ck_safety_incidents_status
            CHECK (status IN ('open', 'investigating', 'resolved')),
          CONSTRAINT fk_safety_incidents_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_safety_incidents_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX ix_safety_incidents_organization_id ON safety_incidents (organization_id)"
    )
    op.execute(
        "CREATE INDEX ix_safety_incidents_project_status ON safety_incidents (project_id, status)"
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
