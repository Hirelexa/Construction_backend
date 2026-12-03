"""HRMS, the first six areas: departments, employees, recruitment, attendance, biometrics

Revision ID: 0049
Revises: 0048
Create Date: 2026-12-03 10:00:00

Every table carries ``organization_id`` and every parent link is a composite foreign key
``(parent_id, organization_id)``, so a row can never point into another organization. Row level
security backs the repository filters. Three rules live in the database itself:

* an employee who has left has an exit date, and nobody else has one;
* a candidate is ``hired`` exactly when it points at the employee it became;
* an employee has at most one open attendance record (no check-out yet).

A biometric device authenticates with an API key. Like the intake keys, it may read exactly the
one device row whose key hash it sends (``app.device_hash``); the organization is bound from that.
"""

# ruff: noqa: E501, S608  (SQL text: constants only; nothing here comes from a request)

from collections.abc import Sequence

from alembic import op

revision: str = "0049"
down_revision: str | None = "0048"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_PERMISSIONS = (
    "hrms:view",
    "hrms:manage",
    "hrms:recruit",
    "hrms:attendance",
    "hrms:biometrics",
)
OLD_CATEGORIES = (
    "'Roles', 'Users', 'Security', 'Inventory', 'Marketing', 'Partners', "
    "'Owners', 'Leads', 'Sales', 'Finance', 'Organization'"
)
NEW_CATEGORIES = OLD_CATEGORIES + ", 'HRMS'"
TABLES = (
    "employee_counters",
    "departments",
    "employees",
    "positions",
    "candidates",
    "work_sites",
    "biometric_devices",
    "biometric_enrolments",
    "attendance_records",
)


def _tenant(table: str) -> None:
    op.execute(f"CREATE INDEX ix_{table}_organization_id ON {table} (organization_id)")
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {table}_tenant ON {table} "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )


def upgrade() -> None:
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT ck_audit_log_category")
    op.execute(
        "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_category "
        f"CHECK (category in ({NEW_CATEGORIES}))"
    )

    op.execute("""
        CREATE TABLE employee_counters (
          organization_id uuid NOT NULL,
          last_number bigint NOT NULL DEFAULT 0,
          CONSTRAINT pk_employee_counters PRIMARY KEY (organization_id),
          CONSTRAINT ck_employee_counters_last_number CHECK (last_number >= 0),
          CONSTRAINT fk_employee_counters_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE
        )""")
    _tenant("employee_counters")

    op.execute("""
        CREATE TABLE departments (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          name text NOT NULL,
          code text,
          description text,
          parent_id uuid,
          head_id uuid,
          is_active boolean NOT NULL DEFAULT true,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_departments PRIMARY KEY (id),
          CONSTRAINT uq_departments_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT ck_departments_name CHECK (length(btrim(name)) BETWEEN 1 AND 120),
          CONSTRAINT ck_departments_not_its_own_parent CHECK (parent_id IS NULL OR parent_id <> id),
          CONSTRAINT fk_departments_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_departments_parent_id_departments
            FOREIGN KEY (parent_id, organization_id) REFERENCES departments (id, organization_id)
        )""")
    op.execute(
        "CREATE UNIQUE INDEX uq_departments_name ON departments (organization_id, lower(name)) "
        "WHERE is_active"
    )
    _tenant("departments")

    op.execute("""
        CREATE TABLE employees (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          employee_code text NOT NULL,
          user_id uuid,
          department_id uuid,
          manager_id uuid,
          project_id uuid,
          full_name text NOT NULL,
          email text,
          phone text,
          designation text,
          employment_type text NOT NULL DEFAULT 'full_time',
          worker_kind text NOT NULL DEFAULT 'office',
          status text NOT NULL DEFAULT 'active',
          joined_on date NOT NULL,
          exited_on date,
          address text,
          emergency_contact_name text,
          emergency_contact_phone text,
          notes text,
          created_by uuid,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_employees PRIMARY KEY (id),
          CONSTRAINT uq_employees_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT uq_employees_code UNIQUE (organization_id, employee_code),
          CONSTRAINT uq_employees_user UNIQUE (organization_id, user_id),
          CONSTRAINT ck_employees_full_name CHECK (length(btrim(full_name)) BETWEEN 1 AND 160),
          CONSTRAINT ck_employees_employment_type
            CHECK (employment_type IN ('full_time', 'part_time', 'contract', 'intern')),
          CONSTRAINT ck_employees_worker_kind CHECK (worker_kind IN ('office', 'site')),
          CONSTRAINT ck_employees_status CHECK (status IN ('active', 'on_notice', 'exited')),
          CONSTRAINT ck_employees_exit_date CHECK ((status = 'exited') = (exited_on IS NOT NULL)),
          CONSTRAINT ck_employees_exit_after_join CHECK (exited_on IS NULL OR exited_on >= joined_on),
          CONSTRAINT ck_employees_not_its_own_manager CHECK (manager_id IS NULL OR manager_id <> id),
          CONSTRAINT fk_employees_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_employees_user_id_users
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_employees_department_id_departments
            FOREIGN KEY (department_id, organization_id) REFERENCES departments (id, organization_id),
          CONSTRAINT fk_employees_manager_id_employees
            FOREIGN KEY (manager_id, organization_id) REFERENCES employees (id, organization_id),
          CONSTRAINT fk_employees_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id),
          CONSTRAINT fk_employees_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute("CREATE INDEX ix_employees_department ON employees (department_id)")
    op.execute("CREATE INDEX ix_employees_status ON employees (organization_id, status)")
    _tenant("employees")
    op.execute(
        "ALTER TABLE departments ADD CONSTRAINT fk_departments_head_id_employees "
        "FOREIGN KEY (head_id, organization_id) REFERENCES employees (id, organization_id)"
    )

    op.execute("""
        CREATE TABLE positions (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          department_id uuid NOT NULL,
          project_id uuid,
          title text NOT NULL,
          openings smallint NOT NULL DEFAULT 1,
          employment_type text NOT NULL DEFAULT 'full_time',
          description text,
          status text NOT NULL DEFAULT 'open',
          opened_on date NOT NULL DEFAULT CURRENT_DATE,
          closed_on date,
          created_by uuid,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_positions PRIMARY KEY (id),
          CONSTRAINT uq_positions_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT ck_positions_title CHECK (length(btrim(title)) BETWEEN 1 AND 160),
          CONSTRAINT ck_positions_openings CHECK (openings BETWEEN 1 AND 500),
          CONSTRAINT ck_positions_employment_type
            CHECK (employment_type IN ('full_time', 'part_time', 'contract', 'intern')),
          CONSTRAINT ck_positions_status CHECK (status IN ('open', 'on_hold', 'closed')),
          CONSTRAINT ck_positions_closed_on CHECK ((status = 'closed') = (closed_on IS NOT NULL)),
          CONSTRAINT fk_positions_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_positions_department_id_departments
            FOREIGN KEY (department_id, organization_id) REFERENCES departments (id, organization_id),
          CONSTRAINT fk_positions_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id),
          CONSTRAINT fk_positions_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute("CREATE INDEX ix_positions_status ON positions (organization_id, status)")
    _tenant("positions")

    op.execute("""
        CREATE TABLE candidates (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          position_id uuid NOT NULL,
          full_name text NOT NULL,
          email text,
          phone text,
          source text,
          stage text NOT NULL DEFAULT 'applied',
          notes text,
          rejected_reason text,
          employee_id uuid,
          stage_changed_at timestamptz NOT NULL DEFAULT now(),
          created_by uuid,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_candidates PRIMARY KEY (id),
          CONSTRAINT uq_candidates_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT ck_candidates_full_name CHECK (length(btrim(full_name)) BETWEEN 1 AND 160),
          CONSTRAINT ck_candidates_stage
            CHECK (stage IN ('applied', 'screening', 'interview', 'offer', 'hired', 'rejected')),
          CONSTRAINT ck_candidates_hired_has_employee CHECK ((stage = 'hired') = (employee_id IS NOT NULL)),
          CONSTRAINT fk_candidates_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_candidates_position_id_positions
            FOREIGN KEY (position_id, organization_id) REFERENCES positions (id, organization_id),
          CONSTRAINT fk_candidates_employee_id_employees
            FOREIGN KEY (employee_id, organization_id) REFERENCES employees (id, organization_id),
          CONSTRAINT fk_candidates_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute("CREATE INDEX ix_candidates_position ON candidates (position_id, stage)")
    _tenant("candidates")

    op.execute("""
        CREATE TABLE work_sites (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          name text NOT NULL,
          latitude numeric(9, 6) NOT NULL,
          longitude numeric(9, 6) NOT NULL,
          radius_m integer NOT NULL DEFAULT 100,
          qr_token text NOT NULL,
          is_active boolean NOT NULL DEFAULT true,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_work_sites PRIMARY KEY (id),
          CONSTRAINT uq_work_sites_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT uq_work_sites_qr_token UNIQUE (qr_token),
          CONSTRAINT uq_work_sites_name UNIQUE (project_id, name),
          CONSTRAINT ck_work_sites_name CHECK (length(btrim(name)) BETWEEN 1 AND 120),
          CONSTRAINT ck_work_sites_latitude CHECK (latitude BETWEEN -90 AND 90),
          CONSTRAINT ck_work_sites_longitude CHECK (longitude BETWEEN -180 AND 180),
          CONSTRAINT ck_work_sites_radius_m CHECK (radius_m BETWEEN 10 AND 5000),
          CONSTRAINT fk_work_sites_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_work_sites_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE
        )""")
    _tenant("work_sites")

    op.execute("""
        CREATE TABLE biometric_devices (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          work_site_id uuid NOT NULL,
          name text NOT NULL,
          vendor text,
          serial_number text NOT NULL,
          key_hash text NOT NULL,
          key_last4 text NOT NULL,
          status text NOT NULL DEFAULT 'active',
          last_seen_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_biometric_devices PRIMARY KEY (id),
          CONSTRAINT uq_biometric_devices_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT uq_biometric_devices_serial UNIQUE (organization_id, serial_number),
          CONSTRAINT uq_biometric_devices_key_hash UNIQUE (key_hash),
          CONSTRAINT ck_biometric_devices_name CHECK (length(btrim(name)) BETWEEN 1 AND 120),
          CONSTRAINT ck_biometric_devices_status CHECK (status IN ('active', 'disabled')),
          CONSTRAINT fk_biometric_devices_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_biometric_devices_work_site_id_work_sites
            FOREIGN KEY (work_site_id, organization_id) REFERENCES work_sites (id, organization_id)
        )""")
    _tenant("biometric_devices")
    # A device knows only the key it was sent. It may read exactly that device, and the
    # organization is bound from the row it finds (the same shape as the intake keys).
    op.execute(
        "CREATE FUNCTION app_device_hash() RETURNS text LANGUAGE sql STABLE AS "
        "$$ SELECT NULLIF(current_setting('app.device_hash', true), '') $$"
    )
    op.execute(
        "CREATE POLICY biometric_devices_key_lookup ON biometric_devices FOR SELECT "
        "USING (key_hash = app_device_hash())"
    )

    op.execute("""
        CREATE TABLE biometric_enrolments (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          device_id uuid NOT NULL,
          employee_id uuid NOT NULL,
          device_user_code text NOT NULL,
          enrolled_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_biometric_enrolments PRIMARY KEY (id),
          CONSTRAINT uq_biometric_enrolments_code UNIQUE (device_id, device_user_code),
          CONSTRAINT uq_biometric_enrolments_employee UNIQUE (device_id, employee_id),
          CONSTRAINT ck_biometric_enrolments_code
            CHECK (length(btrim(device_user_code)) BETWEEN 1 AND 40),
          CONSTRAINT fk_biometric_enrolments_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_biometric_enrolments_device_id_biometric_devices
            FOREIGN KEY (device_id, organization_id) REFERENCES biometric_devices (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_biometric_enrolments_employee_id_employees
            FOREIGN KEY (employee_id, organization_id) REFERENCES employees (id, organization_id)
        )""")
    _tenant("biometric_enrolments")

    op.execute("""
        CREATE TABLE attendance_records (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          employee_id uuid NOT NULL,
          work_site_id uuid,
          device_id uuid,
          work_date date NOT NULL,
          check_in_at timestamptz NOT NULL,
          check_out_at timestamptz,
          source text NOT NULL,
          in_latitude numeric(9, 6),
          in_longitude numeric(9, 6),
          in_distance_m integer,
          out_latitude numeric(9, 6),
          out_longitude numeric(9, 6),
          out_distance_m integer,
          note text,
          corrected_by uuid,
          corrected_at timestamptz,
          corrected_reason text,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_attendance_records PRIMARY KEY (id),
          CONSTRAINT ck_attendance_records_source CHECK (source IN ('qr_gps', 'biometric', 'manual')),
          CONSTRAINT ck_attendance_records_out_after_in
            CHECK (check_out_at IS NULL OR check_out_at >= check_in_at),
          CONSTRAINT fk_attendance_records_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_attendance_records_employee_id_employees
            FOREIGN KEY (employee_id, organization_id) REFERENCES employees (id, organization_id),
          CONSTRAINT fk_attendance_records_work_site_id_work_sites
            FOREIGN KEY (work_site_id, organization_id) REFERENCES work_sites (id, organization_id),
          CONSTRAINT fk_attendance_records_device_id_biometric_devices
            FOREIGN KEY (device_id, organization_id) REFERENCES biometric_devices (id, organization_id),
          CONSTRAINT fk_attendance_records_corrected_by_users
            FOREIGN KEY (corrected_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE UNIQUE INDEX uq_attendance_one_open ON attendance_records (employee_id) "
        "WHERE check_out_at IS NULL"
    )
    op.execute("CREATE INDEX ix_attendance_day ON attendance_records (organization_id, work_date)")
    op.execute(
        "CREATE INDEX ix_attendance_employee_day ON attendance_records (employee_id, work_date)"
    )
    _tenant("attendance_records")

    # Existing organizations: Project managers get all of HRMS, Viewers may look.
    values = ", ".join(f"('{p}')" for p in NEW_PERMISSIONS)
    op.execute(
        "INSERT INTO role_permissions (role_id, permission) "
        f"SELECT r.id, p.permission FROM roles r CROSS JOIN (VALUES {values}) AS p (permission) "
        "WHERE r.name = 'Project manager' AND NOT r.is_system ON CONFLICT DO NOTHING"
    )
    op.execute(
        "INSERT INTO role_permissions (role_id, permission) "
        "SELECT r.id, 'hrms:view' FROM roles r "
        "WHERE r.name = 'Viewer' AND NOT r.is_system ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    values = ", ".join(f"'{p}'" for p in NEW_PERMISSIONS)
    op.execute(f"DELETE FROM role_permissions WHERE permission IN ({values})")
    op.execute("DROP POLICY biometric_devices_key_lookup ON biometric_devices")
    op.execute("DROP FUNCTION app_device_hash()")
    op.execute("ALTER TABLE departments DROP CONSTRAINT fk_departments_head_id_employees")
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE {table}")
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT ck_audit_log_category")
    op.execute(
        "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_category "
        f"CHECK (category in ({OLD_CATEGORIES})) NOT VALID"
    )
