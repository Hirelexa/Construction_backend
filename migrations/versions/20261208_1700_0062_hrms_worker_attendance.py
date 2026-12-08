"""worker attendance, append-only changes, and correction requests

Revision ID: 0062
Revises: 0061
Create Date: 2026-12-08 17:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0062"
down_revision: str | None = "0061"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT_TABLES = (
    "worker_attendance",
    "attendance_correction_requests",
    "worker_attendance_changes",
)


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
    op.create_unique_constraint(
        op.f("uq_attendance_records_id_organization_id"),
        "attendance_records",
        ["id", "organization_id"],
    )

    op.execute("""
        CREATE TABLE worker_attendance (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          attendance_code varchar(30) NOT NULL,
          work_date date NOT NULL,
          project_id uuid NOT NULL,
          work_site_id uuid NOT NULL,
          location_id uuid,
          contractor_id uuid NOT NULL,
          work_order_id uuid,
          worker_id uuid NOT NULL,
          trade_id uuid NOT NULL,
          activity_id uuid,
          shift_id uuid NOT NULL,
          status varchar(12) NOT NULL,
          check_in_at timestamptz,
          check_out_at timestamptz,
          break_minutes smallint,
          regular_hours numeric(5, 2) NOT NULL DEFAULT 0,
          overtime_hours numeric(5, 2) NOT NULL DEFAULT 0,
          payable_days numeric(3, 1) NOT NULL,
          daily_rate numeric(14, 2),
          overtime_rate numeric(14, 2),
          total_wage numeric(14, 2),
          source varchar(12) NOT NULL,
          remarks text,
          evidence_key varchar(120),
          recorded_by uuid,
          recorded_at timestamptz NOT NULL DEFAULT now(),
          client_ref uuid,
          state varchar(16) NOT NULL DEFAULT 'recorded',
          muster_roll_id uuid,
          verified_by uuid,
          verified_at timestamptz,
          locked_by uuid,
          locked_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_worker_attendance PRIMARY KEY (id),
          CONSTRAINT uq_worker_attendance_id_organization_id
            UNIQUE (id, organization_id),
          CONSTRAINT uq_worker_attendance_organization_code
            UNIQUE (organization_id, attendance_code),
          CONSTRAINT uq_worker_attendance_worker_date_shift
            UNIQUE (organization_id, worker_id, work_date, shift_id),
          CONSTRAINT ck_worker_attendance_status
            CHECK (status IN ('present', 'absent', 'half_day')),
          CONSTRAINT ck_worker_attendance_source
            CHECK (source IN ('manual', 'biometric', 'qr')),
          CONSTRAINT ck_worker_attendance_state
            CHECK (state IN ('recorded', 'submitted', 'hr_verified', 'locked')),
          CONSTRAINT ck_worker_attendance_hours_nonnegative
            CHECK (regular_hours >= 0 AND overtime_hours >= 0),
          CONSTRAINT ck_worker_attendance_payable_days
            CHECK (payable_days IN (0, 0.5, 1)),
          CONSTRAINT ck_worker_attendance_break_minutes
            CHECK (break_minutes IS NULL OR break_minutes >= 0),
          CONSTRAINT ck_worker_attendance_daily_rate
            CHECK (daily_rate IS NULL OR daily_rate >= 0),
          CONSTRAINT ck_worker_attendance_overtime_rate
            CHECK (overtime_rate IS NULL OR overtime_rate >= 0),
          CONSTRAINT ck_worker_attendance_total_wage
            CHECK (total_wage IS NULL OR total_wage >= 0),
          CONSTRAINT ck_worker_attendance_punch_order
            CHECK (check_out_at IS NULL OR check_in_at IS NULL OR check_out_at > check_in_at),
          CONSTRAINT ck_worker_attendance_punches_required
            CHECK (
              status NOT IN ('present', 'half_day') OR source = 'manual' OR
              (check_in_at IS NOT NULL AND check_out_at IS NOT NULL)
            ),
          CONSTRAINT fk_worker_attendance_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_worker_attendance_project_id_projects
            FOREIGN KEY (project_id, organization_id)
            REFERENCES projects (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_worker_attendance_work_site_project_organization
            FOREIGN KEY (work_site_id, project_id, organization_id)
            REFERENCES work_sites (id, project_id, organization_id),
          CONSTRAINT fk_worker_attendance_location_id_site_locations
            FOREIGN KEY (location_id, organization_id)
            REFERENCES site_locations (id, organization_id),
          CONSTRAINT fk_worker_attendance_contractor_id_labour_contractors
            FOREIGN KEY (contractor_id, organization_id)
            REFERENCES labour_contractors (id, organization_id),
          CONSTRAINT fk_worker_attendance_work_order_project_organization
            FOREIGN KEY (work_order_id, project_id, organization_id)
            REFERENCES contractor_work_orders (id, project_id, organization_id),
          CONSTRAINT fk_worker_attendance_worker_id_contractor_workers
            FOREIGN KEY (worker_id, organization_id)
            REFERENCES contractor_workers (id, organization_id),
          CONSTRAINT fk_worker_attendance_trade_id_trades
            FOREIGN KEY (trade_id, organization_id)
            REFERENCES trades (id, organization_id),
          CONSTRAINT fk_worker_attendance_activity_project_organization
            FOREIGN KEY (activity_id, project_id, organization_id)
            REFERENCES construction_activities (id, project_id, organization_id),
          CONSTRAINT fk_worker_attendance_shift_id_hrms_shifts
            FOREIGN KEY (shift_id, organization_id)
            REFERENCES hrms_shifts (id, organization_id),
          CONSTRAINT fk_worker_attendance_recorded_by_users
            FOREIGN KEY (recorded_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_worker_attendance_verified_by_users
            FOREIGN KEY (verified_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_worker_attendance_locked_by_users
            FOREIGN KEY (locked_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT ex_worker_attendance_no_overlap
            EXCLUDE USING gist (
              worker_id WITH =,
              tstzrange(check_in_at, check_out_at, '[)') WITH &&
            )
            WHERE (check_in_at IS NOT NULL AND check_out_at IS NOT NULL)
        )""")
    op.execute("""
        CREATE UNIQUE INDEX uq_worker_attendance_client_ref
        ON worker_attendance (organization_id, client_ref)
        WHERE client_ref IS NOT NULL
    """)
    op.execute(
        "CREATE INDEX ix_worker_attendance_project_date "
        "ON worker_attendance (project_id, work_date)"
    )
    op.execute(
        "CREATE INDEX ix_worker_attendance_contractor_date "
        "ON worker_attendance (contractor_id, work_date)"
    )
    op.execute(
        "CREATE INDEX ix_worker_attendance_worker_date "
        "ON worker_attendance (worker_id, work_date)"
    )

    op.execute("""
        CREATE TABLE attendance_correction_requests (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          target_attendance_id uuid,
          target_record_id uuid,
          raised_by uuid NOT NULL,
          raised_as varchar(30) NOT NULL,
          proposed_changes jsonb NOT NULL,
          reason text NOT NULL,
          evidence_key varchar(120),
          status varchar(20) NOT NULL DEFAULT 'pending',
          decided_by uuid,
          decided_at timestamptz,
          decision_note text,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_attendance_correction_requests PRIMARY KEY (id),
          CONSTRAINT uq_attendance_correction_requests_id_organization_id
            UNIQUE (id, organization_id),
          CONSTRAINT ck_attendance_correction_requests_exactly_one_target
            CHECK (
              (target_attendance_id IS NOT NULL AND target_record_id IS NULL) OR
              (target_attendance_id IS NULL AND target_record_id IS NOT NULL)
            ),
          CONSTRAINT ck_attendance_correction_requests_raised_as
            CHECK (raised_as IN ('site_manager', 'contractor_dispute', 'employee')),
          CONSTRAINT ck_attendance_correction_requests_status
            CHECK (status IN ('pending', 'approved', 'rejected')),
          CONSTRAINT ck_attendance_correction_requests_reason_nonempty
            CHECK (btrim(reason) <> ''),
          CONSTRAINT fk_attendance_correction_requests_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_attendance_correction_requests_attendance_id_worker_attendance
            FOREIGN KEY (target_attendance_id, organization_id)
            REFERENCES worker_attendance (id, organization_id),
          CONSTRAINT fk_attendance_correction_requests_record_id_attendance_records
            FOREIGN KEY (target_record_id, organization_id)
            REFERENCES attendance_records (id, organization_id),
          CONSTRAINT fk_attendance_correction_requests_raised_by_users
            FOREIGN KEY (raised_by) REFERENCES users (id),
          CONSTRAINT fk_attendance_correction_requests_decided_by_users
            FOREIGN KEY (decided_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_attendance_correction_requests_status "
        "ON attendance_correction_requests (organization_id, status, created_at)"
    )

    op.execute("""
        CREATE TABLE worker_attendance_changes (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          attendance_id uuid NOT NULL,
          field varchar(40) NOT NULL,
          previous_value text,
          new_value text,
          reason text NOT NULL,
          changed_by uuid NOT NULL,
          changed_at timestamptz NOT NULL DEFAULT now(),
          correction_request_id uuid,
          CONSTRAINT pk_worker_attendance_changes PRIMARY KEY (id),
          CONSTRAINT ck_worker_attendance_changes_field_nonempty
            CHECK (btrim(field) <> ''),
          CONSTRAINT ck_worker_attendance_changes_reason_nonempty
            CHECK (btrim(reason) <> ''),
          CONSTRAINT fk_worker_attendance_changes_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_worker_attendance_changes_attendance_id_worker_attendance
            FOREIGN KEY (attendance_id, organization_id)
            REFERENCES worker_attendance (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_worker_attendance_changes_request_id_correction_requests
            FOREIGN KEY (correction_request_id, organization_id)
            REFERENCES attendance_correction_requests (id, organization_id),
          CONSTRAINT fk_worker_attendance_changes_changed_by_users
            FOREIGN KEY (changed_by) REFERENCES users (id)
        )""")
    op.execute(
        "CREATE INDEX ix_worker_attendance_changes_attendance "
        "ON worker_attendance_changes (attendance_id, changed_at)"
    )

    op.execute("""
        CREATE FUNCTION worker_attendance_locked_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP = 'DELETE' THEN
            IF OLD.state = 'locked' THEN
              RAISE EXCEPTION 'locked worker attendance cannot be changed'
                USING ERRCODE = 'check_violation';
            END IF;
            RETURN OLD;
          END IF;
          IF OLD.state = 'locked' THEN
            IF (to_jsonb(NEW) - 'updated_at') IS DISTINCT FROM
               (to_jsonb(OLD) - 'updated_at') THEN
              RAISE EXCEPTION 'locked worker attendance cannot be changed'
                USING ERRCODE = 'check_violation';
            END IF;
          END IF;
          RETURN NEW;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER worker_attendance_locked_guard
        BEFORE UPDATE OR DELETE ON worker_attendance
        FOR EACH ROW EXECUTE FUNCTION worker_attendance_locked_guard()
    """)
    op.execute("""
        CREATE FUNCTION worker_attendance_changes_append_only() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          RAISE EXCEPTION 'worker attendance changes are append-only'
            USING ERRCODE = 'check_violation';
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER worker_attendance_changes_append_only
        BEFORE UPDATE OR DELETE ON worker_attendance_changes
        FOR EACH ROW EXECUTE FUNCTION worker_attendance_changes_append_only()
    """)

    for table in TENANT_TABLES:
        _tenant(table)


def downgrade() -> None:
    for table in reversed(TENANT_TABLES):
        op.drop_table(table)
    op.execute("DROP FUNCTION worker_attendance_changes_append_only()")
    op.execute("DROP FUNCTION worker_attendance_locked_guard()")
    op.drop_constraint(
        op.f("uq_attendance_records_id_organization_id"),
        "attendance_records",
        type_="unique",
    )
