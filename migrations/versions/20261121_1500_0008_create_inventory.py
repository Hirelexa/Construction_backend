"""create the unit inventory: towers, unit types, units, holds, history and parking

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-21 15:00:00

Design reference: schema/inventory.sql and docs/INVENTORY_REQUIREMENTS.md. Every table carries
organization_id and every parent link is a composite foreign key (parent_id, organization_id), so a
row can never point at another organization's parent. Row level security follows schema/auth.sql.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT_TABLES = (
    "towers",
    "unit_types",
    "units",
    "unit_status_history",
    "unit_holds",
    "parking_areas",
    "parking_slots",
)

STATUSES = "'not_released', 'open', 'hold', 'booked', 'registered'"
FACINGS = (
    "'North', 'South', 'East', 'West', 'North-East', 'North-West', 'South-East', 'South-West'"
)

TIMESTAMPS = """
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()"""


def upgrade() -> None:
    # Prerequisite for the composite foreign keys below.
    op.execute(
        "ALTER TABLE projects ADD CONSTRAINT uq_projects_id_organization_id "
        "UNIQUE (id, organization_id)"
    )
    # The audit log gains the Inventory category.
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT ck_audit_log_category")
    op.execute(
        "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_category "
        "CHECK (category in ('Roles', 'Users', 'Security', 'Inventory'))"
    )

    op.execute(f"""
        CREATE TABLE towers (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          name varchar(40) NOT NULL,
          floors smallint NOT NULL,
          sort_order smallint NOT NULL DEFAULT 0,{TIMESTAMPS},
          CONSTRAINT pk_towers PRIMARY KEY (id),
          CONSTRAINT ck_towers_floors CHECK (floors > 0),
          CONSTRAINT uq_towers_project_id_name UNIQUE (project_id, name),
          CONSTRAINT uq_towers_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_towers_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_towers_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_towers_organization_id ON towers (organization_id)")

    op.execute(f"""
        CREATE TABLE unit_types (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          name varchar(60) NOT NULL,
          bedrooms smallint,
          sort_order smallint NOT NULL DEFAULT 0,{TIMESTAMPS},
          CONSTRAINT pk_unit_types PRIMARY KEY (id),
          CONSTRAINT uq_unit_types_project_id_name UNIQUE (project_id, name),
          CONSTRAINT uq_unit_types_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_unit_types_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_unit_types_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_unit_types_organization_id ON unit_types (organization_id)")

    op.execute(f"""
        CREATE TABLE units (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          tower_id uuid NOT NULL,
          unit_type_id uuid NOT NULL,
          number varchar(30) NOT NULL,
          floor smallint NOT NULL,
          position smallint NOT NULL,
          facing varchar(20) NOT NULL,
          view_label varchar(40),
          carpet_area numeric(10,2) NOT NULL,
          saleable_area numeric(10,2) NOT NULL,
          base_rate numeric(14,2) NOT NULL,
          floor_rise_amount numeric(14,2) NOT NULL DEFAULT 0,
          view_charge_amount numeric(14,2) NOT NULL DEFAULT 0,
          status varchar(20) NOT NULL DEFAULT 'not_released',
          status_changed_at timestamptz NOT NULL DEFAULT now(),
          version integer NOT NULL DEFAULT 1,{TIMESTAMPS},
          CONSTRAINT pk_units PRIMARY KEY (id),
          CONSTRAINT ck_units_position CHECK (position > 0),
          CONSTRAINT ck_units_facing CHECK (facing IN ({FACINGS})),
          CONSTRAINT ck_units_carpet_area CHECK (carpet_area > 0),
          CONSTRAINT ck_units_base_rate CHECK (base_rate >= 0),
          CONSTRAINT ck_units_floor_rise_amount CHECK (floor_rise_amount >= 0),
          CONSTRAINT ck_units_view_charge_amount CHECK (view_charge_amount >= 0),
          CONSTRAINT ck_units_status CHECK (status IN ({STATUSES})),
          CONSTRAINT ck_units_saleable_covers_carpet CHECK (saleable_area >= carpet_area),
          CONSTRAINT uq_units_project_id_number UNIQUE (project_id, number),
          CONSTRAINT uq_units_tower_id_floor_position UNIQUE (tower_id, floor, position),
          CONSTRAINT uq_units_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_units_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_units_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id),
          CONSTRAINT fk_units_tower_id_towers
            FOREIGN KEY (tower_id, organization_id) REFERENCES towers (id, organization_id),
          CONSTRAINT fk_units_unit_type_id_unit_types
            FOREIGN KEY (unit_type_id, organization_id) REFERENCES unit_types (id, organization_id)
        )""")
    op.execute("CREATE INDEX ix_units_project_status ON units (project_id, status)")
    op.execute("CREATE INDEX ix_units_project_type ON units (project_id, unit_type_id)")
    op.execute("CREATE INDEX ix_units_organization_id ON units (organization_id)")

    op.execute("""
        CREATE TABLE unit_status_history (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          unit_id uuid NOT NULL,
          from_status varchar(20) NOT NULL,
          to_status varchar(20) NOT NULL,
          changed_by uuid,
          changed_by_label varchar(150) NOT NULL,
          reason varchar(200),
          created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          CONSTRAINT pk_unit_status_history PRIMARY KEY (id),
          CONSTRAINT fk_unit_status_history_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_unit_status_history_changed_by_users
            FOREIGN KEY (changed_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_unit_status_history_unit_id_units
            FOREIGN KEY (unit_id, organization_id) REFERENCES units (id, organization_id)
            ON DELETE RESTRICT
        )""")
    op.execute(
        "CREATE INDEX ix_unit_status_history_unit ON unit_status_history (unit_id, created_at DESC)"
    )
    op.execute(
        "CREATE INDEX ix_unit_status_history_organization_id "
        "ON unit_status_history (organization_id)"
    )
    op.execute("""
        CREATE FUNCTION unit_status_history_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          RAISE EXCEPTION 'unit_status_history is append-only';
        END;
        $$""")
    op.execute(
        "CREATE TRIGGER unit_status_history_no_update_delete BEFORE UPDATE OR DELETE "
        "ON unit_status_history FOR EACH ROW EXECUTE FUNCTION unit_status_history_immutable()"
    )

    op.execute("""
        CREATE TABLE unit_holds (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          unit_id uuid NOT NULL,
          held_by uuid,
          held_by_label varchar(150) NOT NULL,
          lead_id uuid,
          note varchar(300),
          expires_at timestamptz NOT NULL,
          extended_at timestamptz,
          released_at timestamptz,
          release_reason varchar(20),
          created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          CONSTRAINT pk_unit_holds PRIMARY KEY (id),
          CONSTRAINT ck_unit_holds_release_reason
            CHECK (release_reason IN ('released', 'expired', 'converted', 'replaced')),
          CONSTRAINT ck_unit_holds_release_pair CHECK ((released_at IS NULL) = (release_reason IS NULL)),
          CONSTRAINT fk_unit_holds_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_unit_holds_held_by_users
            FOREIGN KEY (held_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_unit_holds_unit_id_units
            FOREIGN KEY (unit_id, organization_id) REFERENCES units (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE UNIQUE INDEX uq_unit_holds_one_active ON unit_holds (unit_id) "
        "WHERE released_at IS NULL"
    )
    op.execute(
        "CREATE INDEX ix_unit_holds_active_expiry ON unit_holds (expires_at) "
        "WHERE released_at IS NULL"
    )
    op.execute(
        "CREATE INDEX ix_unit_holds_held_by_active ON unit_holds (held_by) "
        "WHERE released_at IS NULL"
    )
    op.execute("CREATE INDEX ix_unit_holds_organization_id ON unit_holds (organization_id)")

    op.execute(f"""
        CREATE TABLE parking_areas (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          name varchar(60) NOT NULL,
          sort_order smallint NOT NULL DEFAULT 0,{TIMESTAMPS},
          CONSTRAINT pk_parking_areas PRIMARY KEY (id),
          CONSTRAINT uq_parking_areas_project_id_name UNIQUE (project_id, name),
          CONSTRAINT uq_parking_areas_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_parking_areas_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_parking_areas_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_parking_areas_organization_id ON parking_areas (organization_id)")

    op.execute(f"""
        CREATE TABLE parking_slots (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          area_id uuid NOT NULL,
          bay_number integer NOT NULL,
          status varchar(20) NOT NULL DEFAULT 'free',
          unit_id uuid,
          sale_price numeric(14,2),
          version integer NOT NULL DEFAULT 1,{TIMESTAMPS},
          CONSTRAINT pk_parking_slots PRIMARY KEY (id),
          CONSTRAINT ck_parking_slots_bay_number CHECK (bay_number > 0),
          CONSTRAINT ck_parking_slots_status CHECK (status IN ('free', 'allotted', 'separate_sale')),
          CONSTRAINT ck_parking_slots_sale_price CHECK (sale_price >= 0),
          CONSTRAINT ck_parking_slots_status_link CHECK (
            (status = 'allotted' AND unit_id IS NOT NULL)
            OR (status IN ('free', 'separate_sale') AND unit_id IS NULL)
          ),
          CONSTRAINT ck_parking_slots_price CHECK (status = 'separate_sale' OR sale_price IS NULL),
          CONSTRAINT uq_parking_slots_area_id_bay_number UNIQUE (area_id, bay_number),
          CONSTRAINT uq_parking_slots_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_parking_slots_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_parking_slots_area_id_parking_areas
            FOREIGN KEY (area_id, organization_id) REFERENCES parking_areas (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_parking_slots_unit_id_units
            FOREIGN KEY (unit_id, organization_id) REFERENCES units (id, organization_id)
            ON DELETE RESTRICT
        )""")
    op.execute(
        "CREATE INDEX ix_parking_slots_unit_id ON parking_slots (unit_id) WHERE unit_id IS NOT NULL"
    )
    op.execute("CREATE INDEX ix_parking_slots_organization_id ON parking_slots (organization_id)")

    # --- Row level security: the same pattern as the identity tables (app_org_id() is set per
    # request, see app/db/tenancy.py).
    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} USING (organization_id = app_org_id())"
        )


def downgrade() -> None:
    for table in reversed(TENANT_TABLES):
        op.execute(f"DROP POLICY {table}_tenant ON {table}")
    op.execute("DROP TABLE parking_slots")
    op.execute("DROP TABLE parking_areas")
    op.execute("DROP TABLE unit_holds")
    op.execute("DROP TRIGGER unit_status_history_no_update_delete ON unit_status_history")
    op.execute("DROP TABLE unit_status_history")
    op.execute("DROP FUNCTION unit_status_history_immutable()")
    op.execute("DROP TABLE units")
    op.execute("DROP TABLE unit_types")
    op.execute("DROP TABLE towers")
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT ck_audit_log_category")
    op.execute(
        "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_category "
        "CHECK (category in ('Roles', 'Users', 'Security'))"
    )
    op.execute("ALTER TABLE projects DROP CONSTRAINT uq_projects_id_organization_id")
