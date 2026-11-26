"""inventory extension: facts and tags on a flat, parking vehicle type, construction milestones

Revision ID: 0037
Revises: 0036
Create Date: 2026-11-27 09:00:00

A flat can carry labels, mortgaged / corner / ready to move in flags, a corpus fund and a
maintenance deposit, the dimensions of its four sides and the associate who looks after it. A
parking bay has a vehicle type (car or bike) and the level it is on. A tower has construction
milestones in order, each yet to start, in progress or completed.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0037"
down_revision: str | None = "0036"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE units
          ADD COLUMN labels text[] NOT NULL DEFAULT '{}',
          ADD COLUMN is_mortgaged boolean NOT NULL DEFAULT false,
          ADD COLUMN is_corner boolean NOT NULL DEFAULT false,
          ADD COLUMN ready_to_move_in boolean NOT NULL DEFAULT false,
          ADD COLUMN corpus_fund numeric(14,2),
          ADD COLUMN maintenance_deposit numeric(14,2),
          ADD COLUMN north varchar(60),
          ADD COLUMN south varchar(60),
          ADD COLUMN east varchar(60),
          ADD COLUMN west varchar(60),
          ADD COLUMN associate_id uuid""")
    op.execute("""
        ALTER TABLE units
          ADD CONSTRAINT fk_units_associate_id_users
            FOREIGN KEY (associate_id) REFERENCES users (id) ON DELETE SET NULL,
          ADD CONSTRAINT ck_units_corpus_fund CHECK (corpus_fund IS NULL OR corpus_fund >= 0),
          ADD CONSTRAINT ck_units_maintenance_deposit
            CHECK (maintenance_deposit IS NULL OR maintenance_deposit >= 0),
          ADD CONSTRAINT ck_units_labels CHECK (cardinality(labels) <= 20)""")

    op.execute("""
        ALTER TABLE parking_slots
          ADD COLUMN vehicle_type varchar(10) NOT NULL DEFAULT 'car',
          ADD COLUMN floor smallint,
          ADD CONSTRAINT ck_parking_slots_vehicle_type CHECK (vehicle_type IN ('car', 'bike'))""")

    op.execute("""
        CREATE TABLE construction_milestones (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          tower_id uuid NOT NULL,
          seq smallint NOT NULL,
          name varchar(120) NOT NULL,
          status varchar(15) NOT NULL DEFAULT 'yet_to_start',
          completed_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_construction_milestones PRIMARY KEY (id),
          CONSTRAINT ck_construction_milestones_seq CHECK (seq > 0),
          CONSTRAINT ck_construction_milestones_name CHECK (char_length(name) BETWEEN 1 AND 120),
          CONSTRAINT ck_construction_milestones_status
            CHECK (status IN ('yet_to_start', 'in_progress', 'completed')),
          CONSTRAINT ck_construction_milestones_completed
            CHECK ((status = 'completed') = (completed_at IS NOT NULL)),
          CONSTRAINT uq_construction_milestones_tower_id_seq UNIQUE (tower_id, seq),
          CONSTRAINT fk_construction_milestones_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_construction_milestones_project_id_projects
            FOREIGN KEY (project_id, organization_id)
            REFERENCES projects (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_construction_milestones_tower_id_towers
            FOREIGN KEY (tower_id, organization_id)
            REFERENCES towers (id, organization_id) ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX ix_construction_milestones_organization_id "
        "ON construction_milestones (organization_id)"
    )
    op.execute("ALTER TABLE construction_milestones ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE construction_milestones FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY construction_milestones_tenant ON construction_milestones "
        "USING (organization_id = app_org_id())"
    )


def downgrade() -> None:
    op.execute("DROP POLICY construction_milestones_tenant ON construction_milestones")
    op.execute("DROP TABLE construction_milestones")
    op.execute("""
        ALTER TABLE parking_slots
          DROP CONSTRAINT ck_parking_slots_vehicle_type,
          DROP COLUMN floor,
          DROP COLUMN vehicle_type""")
    op.execute("""
        ALTER TABLE units
          DROP CONSTRAINT ck_units_labels,
          DROP CONSTRAINT ck_units_maintenance_deposit,
          DROP CONSTRAINT ck_units_corpus_fund,
          DROP CONSTRAINT fk_units_associate_id_users""")
    op.execute("""
        ALTER TABLE units
          DROP COLUMN associate_id,
          DROP COLUMN west,
          DROP COLUMN east,
          DROP COLUMN south,
          DROP COLUMN north,
          DROP COLUMN maintenance_deposit,
          DROP COLUMN corpus_fund,
          DROP COLUMN ready_to_move_in,
          DROP COLUMN is_corner,
          DROP COLUMN is_mortgaged,
          DROP COLUMN labels""")
