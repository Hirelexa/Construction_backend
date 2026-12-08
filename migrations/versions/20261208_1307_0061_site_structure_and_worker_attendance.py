"""site structure, worker attendance and generated muster rolls

Schema only (docs/HRMS_SCHEMA_AND_STORIES.md sections 4.5 to 4.7), hand edited after autogenerate.

* ``muster_rolls`` becomes the generated roll. Existing rows keep working: they get
  ``source='legacy_manual'`` and ``status='locked'`` from the column defaults, and the unique key on
  deployment and date applies to them only.
* One exclusion constraint (a worker cannot have overlapping hours; needs ``btree_gist``, created in
  0060) and two triggers (locked attendance cannot change; the change history is append only).
* Row level security on every new table, like the rest of the tenant data.

Revision ID: 0061
Revises: 0060
Create Date: 2026-12-08 13:07:49.370830
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# ruff: noqa: E501

NEW_TABLES = (
    "construction_activities",
    "site_assignments",
    "site_locations",
    "worker_attendance",
    "attendance_correction_requests",
    "muster_roll_lines",
    "worker_attendance_changes",
)

revision: str = "0061"
down_revision: str | None = "0060"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Existing muster rolls are checked when the new foreign keys are validated.
    for table in ("muster_rolls", "labour_contractors", "hrms_shifts", "contractor_work_orders"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.create_unique_constraint(
        "uq_muster_rolls_id_organization_id", "muster_rolls", ["id", "organization_id"]
    )
    op.create_table(
        "construction_activities",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(length=30), nullable=False),
        sa.Column("name", sa.String(length=150), nullable=False),
        sa.Column("wbs_ref", sa.String(length=60), nullable=True),
        sa.Column("uom", sa.String(length=20), nullable=True),
        sa.Column("parent_id", sa.Uuid(), nullable=True),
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
            "status IN ('active', 'archived')", name=op.f("ck_construction_activities_status")
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_construction_activities_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["parent_id", "organization_id"],
            ["construction_activities.id", "construction_activities.organization_id"],
            name="fk_construction_activities_parent_id_construction_activities",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_construction_activities_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_construction_activities")),
        sa.UniqueConstraint("id", "organization_id", name="uq_construction_activities_id_org"),
        sa.UniqueConstraint("project_id", "code", name="uq_construction_activities_project_code"),
    )
    op.create_index(
        "ix_construction_activities_organization_id",
        "construction_activities",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_construction_activities_project_id",
        "construction_activities",
        ["project_id"],
        unique=False,
    )
    op.create_table(
        "site_assignments",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("work_site_id", sa.Uuid(), nullable=True),
        sa.Column("role", sa.String(length=20), nullable=False),
        sa.Column("delegated_by_account", sa.Uuid(), nullable=True),
        sa.Column("valid_from", sa.Date(), nullable=False),
        sa.Column("valid_to", sa.Date(), nullable=True),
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
            "role IN ('site_manager', 'site_supervisor')", name=op.f("ck_site_assignments_role")
        ),
        sa.CheckConstraint(
            "status IN ('active', 'revoked')", name=op.f("ck_site_assignments_status")
        ),
        sa.CheckConstraint(
            "valid_to IS NULL OR valid_to >= valid_from", name=op.f("ck_site_assignments_validity")
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            name=op.f("fk_site_assignments_account_id_accounts"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["delegated_by_account"],
            ["accounts.id"],
            name=op.f("fk_site_assignments_delegated_by_account_accounts"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_site_assignments_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_site_assignments_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["work_site_id", "organization_id"],
            ["work_sites.id", "work_sites.organization_id"],
            name="fk_site_assignments_work_site_id_work_sites",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_site_assignments")),
    )
    op.create_index(
        "ix_site_assignments_account_id", "site_assignments", ["account_id"], unique=False
    )
    op.create_index(
        "ix_site_assignments_organization_id", "site_assignments", ["organization_id"], unique=False
    )
    op.create_index(
        "ix_site_assignments_project_id", "site_assignments", ["project_id"], unique=False
    )
    op.create_index(
        "uq_site_assignments_active",
        "site_assignments",
        [
            "account_id",
            "project_id",
            sa.literal_column(
                "coalesce(work_site_id, '00000000-0000-0000-0000-000000000000'::uuid)"
            ),
            "role",
        ],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_table(
        "site_locations",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("work_site_id", sa.Uuid(), nullable=False),
        sa.Column("tower", sa.String(length=60), nullable=True),
        sa.Column("floor", sa.String(length=60), nullable=True),
        sa.Column("zone", sa.String(length=60), nullable=True),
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
            "tower IS NOT NULL OR floor IS NOT NULL OR zone IS NOT NULL",
            name=op.f("ck_site_locations_place"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_site_locations_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["work_site_id", "organization_id"],
            ["work_sites.id", "work_sites.organization_id"],
            name="fk_site_locations_work_site_id_work_sites",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_site_locations")),
        sa.UniqueConstraint("id", "organization_id", name="uq_site_locations_id_organization_id"),
    )
    op.create_index(
        "ix_site_locations_organization_id", "site_locations", ["organization_id"], unique=False
    )
    op.create_index(
        "ix_site_locations_work_site_id", "site_locations", ["work_site_id"], unique=False
    )
    op.create_index(
        "uq_site_locations_place",
        "site_locations",
        [
            "work_site_id",
            sa.literal_column("coalesce(tower, '')"),
            sa.literal_column("coalesce(floor, '')"),
            sa.literal_column("coalesce(zone, '')"),
        ],
        unique=True,
    )
    op.create_table(
        "worker_attendance",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("attendance_code", sa.String(length=30), nullable=False),
        sa.Column("work_date", sa.Date(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("work_site_id", sa.Uuid(), nullable=False),
        sa.Column("location_id", sa.Uuid(), nullable=True),
        sa.Column("contractor_id", sa.Uuid(), nullable=False),
        sa.Column("work_order_id", sa.Uuid(), nullable=False),
        sa.Column("worker_id", sa.Uuid(), nullable=False),
        sa.Column("trade_id", sa.Uuid(), nullable=False),
        sa.Column("activity_id", sa.Uuid(), nullable=True),
        sa.Column("shift_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("check_in_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("check_out_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("break_minutes", sa.Integer(), nullable=True),
        sa.Column(
            "regular_hours",
            sa.Numeric(precision=5, scale=2),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "overtime_hours",
            sa.Numeric(precision=5, scale=2),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("overtime_state", sa.String(length=12), server_default="none", nullable=False),
        sa.Column(
            "payable_days",
            sa.Numeric(precision=3, scale=1),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("daily_rate", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("overtime_rate", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("total_wage", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("source", sa.String(length=12), server_default="manual", nullable=False),
        sa.Column("remarks", sa.Text(), nullable=True),
        sa.Column("evidence_key", sa.String(length=120), nullable=True),
        sa.Column("recorded_by", sa.Uuid(), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("client_ref", sa.Uuid(), nullable=True),
        sa.Column("state", sa.String(length=16), server_default="recorded", nullable=False),
        sa.Column("muster_roll_id", sa.Uuid(), nullable=True),
        sa.Column("verified_by", sa.Uuid(), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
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
            "overtime_state IN ('none', 'approved', 'pending_hr', 'verified')",
            name=op.f("ck_worker_attendance_overtime_state"),
        ),
        sa.CheckConstraint(
            "source IN ('manual', 'biometric', 'qr')", name=op.f("ck_worker_attendance_source")
        ),
        sa.CheckConstraint(
            "state IN ('recorded', 'submitted', 'hr_verified', 'locked')",
            name=op.f("ck_worker_attendance_state"),
        ),
        sa.CheckConstraint(
            "status IN ('present', 'absent', 'half_day')", name=op.f("ck_worker_attendance_status")
        ),
        sa.CheckConstraint(
            "check_out_at IS NULL OR check_in_at IS NULL OR check_out_at > check_in_at",
            name=op.f("ck_worker_attendance_time_order"),
        ),
        sa.CheckConstraint(
            "overtime_hours >= 0 AND regular_hours >= 0", name=op.f("ck_worker_attendance_hours")
        ),
        sa.CheckConstraint(
            "payable_days IN (0, 0.5, 1)", name=op.f("ck_worker_attendance_payable_days")
        ),
        sa.ForeignKeyConstraint(
            ["activity_id", "organization_id"],
            ["construction_activities.id", "construction_activities.organization_id"],
            name="fk_worker_attendance_activity_id_construction_activities",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["contractor_id", "organization_id"],
            ["labour_contractors.id", "labour_contractors.organization_id"],
            name="fk_worker_attendance_contractor_id_labour_contractors",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["location_id", "organization_id"],
            ["site_locations.id", "site_locations.organization_id"],
            name="fk_worker_attendance_location_id_site_locations",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["muster_roll_id", "organization_id"],
            ["muster_rolls.id", "muster_rolls.organization_id"],
            name="fk_worker_attendance_muster_roll_id_muster_rolls",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_worker_attendance_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_worker_attendance_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["shift_id", "organization_id"],
            ["hrms_shifts.id", "hrms_shifts.organization_id"],
            name="fk_worker_attendance_shift_id_hrms_shifts",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["trade_id", "organization_id"],
            ["trades.id", "trades.organization_id"],
            name="fk_worker_attendance_trade_id_trades",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["work_order_id", "organization_id"],
            ["contractor_work_orders.id", "contractor_work_orders.organization_id"],
            name="fk_worker_attendance_work_order_id_contractor_work_orders",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["work_site_id", "organization_id"],
            ["work_sites.id", "work_sites.organization_id"],
            name="fk_worker_attendance_work_site_id_work_sites",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["worker_id", "organization_id"],
            ["contractor_workers.id", "contractor_workers.organization_id"],
            name="fk_worker_attendance_worker_id_contractor_workers",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_attendance")),
        sa.UniqueConstraint(
            "id", "organization_id", name="uq_worker_attendance_id_organization_id"
        ),
        sa.UniqueConstraint(
            "organization_id", "attendance_code", name="uq_worker_attendance_org_code"
        ),
        sa.UniqueConstraint(
            "organization_id",
            "worker_id",
            "work_date",
            "shift_id",
            name="uq_worker_attendance_worker_day_shift",
        ),
    )
    op.create_index(
        "ix_worker_attendance_contractor_date",
        "worker_attendance",
        ["contractor_id", "work_date"],
        unique=False,
    )
    op.create_index(
        "ix_worker_attendance_muster_roll_id", "worker_attendance", ["muster_roll_id"], unique=False
    )
    op.create_index(
        "ix_worker_attendance_org_date",
        "worker_attendance",
        ["organization_id", "work_date"],
        unique=False,
    )
    op.create_index(
        "ix_worker_attendance_project_date",
        "worker_attendance",
        ["project_id", "work_date"],
        unique=False,
    )
    op.create_index(
        "ix_worker_attendance_worker_date",
        "worker_attendance",
        ["worker_id", "work_date"],
        unique=False,
    )
    op.create_index(
        "uq_worker_attendance_client_ref",
        "worker_attendance",
        ["organization_id", "client_ref"],
        unique=True,
        postgresql_where=sa.text("client_ref IS NOT NULL"),
    )
    op.create_table(
        "attendance_correction_requests",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("target_attendance_id", sa.Uuid(), nullable=True),
        sa.Column("target_record_id", sa.Uuid(), nullable=True),
        sa.Column("raised_by", sa.Uuid(), nullable=False),
        sa.Column("raised_as", sa.String(length=20), nullable=False),
        sa.Column("proposed_changes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("evidence_key", sa.String(length=120), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="pending", nullable=False),
        sa.Column("decided_by", sa.Uuid(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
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
            "raised_as IN ('site_manager', 'contractor_dispute', 'employee')",
            name=op.f("ck_attendance_correction_requests_raised_as"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected')",
            name=op.f("ck_attendance_correction_requests_status"),
        ),
        sa.CheckConstraint(
            "num_nonnulls(target_attendance_id, target_record_id) = 1",
            name=op.f("ck_attendance_correction_requests_one_target"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_attendance_correction_requests_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["target_attendance_id", "organization_id"],
            ["worker_attendance.id", "worker_attendance.organization_id"],
            name="fk_attendance_corrections_attendance_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["target_record_id"],
            ["attendance_records.id"],
            name="fk_attendance_corrections_target_record_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_attendance_correction_requests")),
        sa.UniqueConstraint(
            "id", "organization_id", name="uq_attendance_correction_requests_id_org"
        ),
    )
    op.create_index(
        "ix_attendance_correction_requests_organization_id",
        "attendance_correction_requests",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_attendance_correction_requests_status",
        "attendance_correction_requests",
        ["organization_id", "status"],
        unique=False,
    )
    op.create_table(
        "muster_roll_lines",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("muster_roll_id", sa.Uuid(), nullable=False),
        sa.Column("attendance_id", sa.Uuid(), nullable=False),
        sa.Column("worker_id", sa.Uuid(), nullable=False),
        sa.Column("worker_code", sa.String(length=30), nullable=False),
        sa.Column("worker_name", sa.String(length=150), nullable=False),
        sa.Column("trade_name", sa.String(length=100), nullable=True),
        sa.Column("activity_name", sa.String(length=150), nullable=True),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("payable_days", sa.Numeric(precision=3, scale=1), nullable=False),
        sa.Column("check_in_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("check_out_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("regular_hours", sa.Numeric(precision=5, scale=2), nullable=False),
        sa.Column("overtime_hours", sa.Numeric(precision=5, scale=2), nullable=False),
        sa.Column("daily_rate", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("overtime_rate", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("regular_amount", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("overtime_amount", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("total_amount", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["attendance_id", "organization_id"],
            ["worker_attendance.id", "worker_attendance.organization_id"],
            name="fk_muster_roll_lines_attendance_id_worker_attendance",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["muster_roll_id", "organization_id"],
            ["muster_rolls.id", "muster_rolls.organization_id"],
            name="fk_muster_roll_lines_muster_roll_id_muster_rolls",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_muster_roll_lines_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_muster_roll_lines")),
        sa.UniqueConstraint(
            "organization_id", "attendance_id", name="uq_muster_roll_lines_attendance"
        ),
    )
    op.create_index(
        "ix_muster_roll_lines_muster_roll_id", "muster_roll_lines", ["muster_roll_id"], unique=False
    )
    op.create_index(
        "ix_muster_roll_lines_organization_id",
        "muster_roll_lines",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "worker_attendance_changes",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("attendance_id", sa.Uuid(), nullable=False),
        sa.Column("field", sa.String(length=40), nullable=False),
        sa.Column("previous_value", sa.Text(), nullable=True),
        sa.Column("new_value", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("changed_by", sa.Uuid(), nullable=False),
        sa.Column(
            "changed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("correction_request_id", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["attendance_id", "organization_id"],
            ["worker_attendance.id", "worker_attendance.organization_id"],
            name="fk_worker_attendance_changes_attendance_id_worker_attendance",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["correction_request_id", "organization_id"],
            ["attendance_correction_requests.id", "attendance_correction_requests.organization_id"],
            name="fk_worker_attendance_changes_correction_request_id_requests",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_worker_attendance_changes_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_worker_attendance_changes")),
    )
    op.create_index(
        "ix_worker_attendance_changes_attendance_id",
        "worker_attendance_changes",
        ["attendance_id"],
        unique=False,
    )
    op.create_index(
        "ix_worker_attendance_changes_organization_id",
        "worker_attendance_changes",
        ["organization_id"],
        unique=False,
    )
    op.add_column(
        "muster_rolls",
        sa.Column("source", sa.String(length=20), server_default="legacy_manual", nullable=False),
    )
    op.add_column(
        "muster_rolls",
        sa.Column("status", sa.String(length=20), server_default="locked", nullable=False),
    )
    op.add_column("muster_rolls", sa.Column("contractor_id", sa.Uuid(), nullable=True))
    op.add_column("muster_rolls", sa.Column("work_order_id", sa.Uuid(), nullable=True))
    op.add_column("muster_rolls", sa.Column("shift_id", sa.Uuid(), nullable=True))
    op.add_column(
        "muster_rolls", sa.Column("generated_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("muster_rolls", sa.Column("submitted_by", sa.Uuid(), nullable=True))
    op.add_column(
        "muster_rolls", sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("muster_rolls", sa.Column("verified_by", sa.Uuid(), nullable=True))
    op.add_column(
        "muster_rolls", sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("muster_rolls", sa.Column("locked_by", sa.Uuid(), nullable=True))
    op.add_column("muster_rolls", sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("muster_rolls", sa.Column("return_reason", sa.String(length=300), nullable=True))
    op.add_column(
        "muster_rolls",
        sa.Column("worker_count", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "muster_rolls",
        sa.Column("present_count", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "muster_rolls",
        sa.Column("absent_count", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "muster_rolls",
        sa.Column("half_day_count", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "muster_rolls",
        sa.Column(
            "regular_hours",
            sa.Numeric(precision=9, scale=2),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "muster_rolls",
        sa.Column(
            "total_overtime_hours",
            sa.Numeric(precision=9, scale=2),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "muster_rolls", sa.Column("regular_wages", sa.Numeric(precision=14, scale=2), nullable=True)
    )
    op.add_column(
        "muster_rolls",
        sa.Column("overtime_wages", sa.Numeric(precision=14, scale=2), nullable=True),
    )
    op.add_column(
        "muster_rolls",
        sa.Column("version", sa.SmallInteger(), server_default=sa.text("1"), nullable=False),
    )
    op.alter_column("muster_rolls", "deployment_id", existing_type=sa.UUID(), nullable=True)
    op.alter_column("muster_rolls", "headcount", existing_type=sa.SMALLINT(), nullable=True)
    op.drop_constraint(
        op.f("uq_muster_rolls_deployment_id_work_date"), "muster_rolls", type_="unique"
    )
    op.create_index(
        "uq_muster_rolls_deployment_id_work_date",
        "muster_rolls",
        ["deployment_id", "work_date"],
        unique=True,
        postgresql_where=sa.text("source = 'legacy_manual'"),
    )
    op.create_index(
        "ix_muster_rolls_contractor_date",
        "muster_rolls",
        ["contractor_id", "work_date"],
        unique=False,
    )
    op.create_index(
        "uq_muster_rolls_generated_scope",
        "muster_rolls",
        ["organization_id", "contractor_id", "work_order_id", "work_date", "shift_id"],
        unique=True,
        postgresql_where=sa.text("source = 'generated'"),
    )
    op.create_foreign_key(
        "fk_muster_rolls_contractor_id_labour_contractors",
        "muster_rolls",
        "labour_contractors",
        ["contractor_id", "organization_id"],
        ["id", "organization_id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_muster_rolls_shift_id_hrms_shifts",
        "muster_rolls",
        "hrms_shifts",
        ["shift_id", "organization_id"],
        ["id", "organization_id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_muster_rolls_work_order_id_contractor_work_orders",
        "muster_rolls",
        "contractor_work_orders",
        ["work_order_id", "organization_id"],
        ["id", "organization_id"],
        ondelete="RESTRICT",
    )

    # Replace the old headcount rule (it allowed no null) and add the rules for generated rolls.
    op.drop_constraint(op.f("ck_muster_rolls_headcount"), "muster_rolls", type_="check")
    op.create_check_constraint(
        op.f("ck_muster_rolls_headcount"),
        "muster_rolls",
        "headcount IS NULL OR (headcount > 0 AND headcount <= 5000)",
    )
    op.create_check_constraint(
        op.f("ck_muster_rolls_source"), "muster_rolls", "source IN ('generated', 'legacy_manual')"
    )
    op.create_check_constraint(
        op.f("ck_muster_rolls_status"),
        "muster_rolls",
        "status IN ('draft', 'submitted', 'hr_verified', 'locked', 'returned')",
    )
    op.create_check_constraint(
        op.f("ck_muster_rolls_generated_scope"),
        "muster_rolls",
        "source = 'legacy_manual' OR (contractor_id IS NOT NULL AND work_order_id IS NOT NULL AND shift_id IS NOT NULL)",
    )

    op.execute(
        "ALTER TABLE worker_attendance ADD CONSTRAINT ex_worker_attendance_no_overlap "
        "EXCLUDE USING gist (organization_id WITH =, worker_id WITH =, "
        "tstzrange(check_in_at, check_out_at) WITH &&) "
        "WHERE (check_in_at IS NOT NULL AND check_out_at IS NOT NULL)"
    )

    # Locked attendance is final. A cascading delete (an organization being removed) is allowed.
    op.execute(
        """
        CREATE FUNCTION worker_attendance_locked_guard() RETURNS trigger AS $$
        BEGIN
            IF OLD.state = 'locked' AND pg_trigger_depth() = 1 THEN
                RAISE EXCEPTION 'worker attendance % is locked and cannot be changed', OLD.id
                    USING ERRCODE = 'check_violation';
            END IF;
            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        "CREATE TRIGGER worker_attendance_locked_guard BEFORE UPDATE OR DELETE ON worker_attendance "
        "FOR EACH ROW EXECUTE FUNCTION worker_attendance_locked_guard()"
    )

    # The change history is append only.
    op.execute(
        """
        CREATE FUNCTION worker_attendance_changes_append_only() RETURNS trigger AS $$
        BEGIN
            IF pg_trigger_depth() = 1 THEN
                RAISE EXCEPTION 'worker_attendance_changes is append only'
                    USING ERRCODE = 'check_violation';
            END IF;
            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        "CREATE TRIGGER worker_attendance_changes_append_only BEFORE UPDATE OR DELETE "
        "ON worker_attendance_changes FOR EACH ROW EXECUTE FUNCTION worker_attendance_changes_append_only()"
    )

    for table in NEW_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} "
            "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
        )
    for table in ("muster_rolls", "labour_contractors", "hrms_shifts", "contractor_work_orders"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    # Generated rolls have no headcount or deployment, so they cannot exist in the old shape. Row
    # level security must not hide them from this step.
    op.execute("SET LOCAL row_security = off")
    op.execute("DROP TRIGGER IF EXISTS worker_attendance_locked_guard ON worker_attendance")
    op.execute("UPDATE worker_attendance SET muster_roll_id = NULL")
    op.execute("DELETE FROM muster_rolls WHERE source = 'generated'")
    for table in NEW_TABLES:
        op.execute(f"DROP POLICY IF EXISTS {table}_tenant ON {table}")
    op.execute(
        "DROP TRIGGER IF EXISTS worker_attendance_changes_append_only ON worker_attendance_changes"
    )
    op.execute("DROP FUNCTION IF EXISTS worker_attendance_changes_append_only()")
    op.execute("DROP TRIGGER IF EXISTS worker_attendance_locked_guard ON worker_attendance")
    op.execute("DROP FUNCTION IF EXISTS worker_attendance_locked_guard()")
    op.drop_constraint(op.f("ck_muster_rolls_generated_scope"), "muster_rolls", type_="check")
    op.drop_constraint(op.f("ck_muster_rolls_status"), "muster_rolls", type_="check")
    op.drop_constraint(op.f("ck_muster_rolls_source"), "muster_rolls", type_="check")
    op.drop_constraint(op.f("ck_muster_rolls_headcount"), "muster_rolls", type_="check")
    op.drop_constraint(
        "fk_muster_rolls_work_order_id_contractor_work_orders", "muster_rolls", type_="foreignkey"
    )
    op.drop_constraint("fk_muster_rolls_shift_id_hrms_shifts", "muster_rolls", type_="foreignkey")
    op.drop_constraint(
        "fk_muster_rolls_contractor_id_labour_contractors", "muster_rolls", type_="foreignkey"
    )
    op.drop_index(
        "uq_muster_rolls_generated_scope",
        table_name="muster_rolls",
        postgresql_where=sa.text("source = 'generated'"),
    )
    op.drop_index("ix_muster_rolls_contractor_date", table_name="muster_rolls")
    op.drop_index(
        "uq_muster_rolls_deployment_id_work_date",
        table_name="muster_rolls",
        postgresql_where=sa.text("source = 'legacy_manual'"),
    )
    op.create_unique_constraint(
        op.f("uq_muster_rolls_deployment_id_work_date"),
        "muster_rolls",
        ["deployment_id", "work_date"],
        postgresql_nulls_not_distinct=False,
    )
    op.drop_column("muster_rolls", "version")
    op.drop_column("muster_rolls", "overtime_wages")
    op.drop_column("muster_rolls", "regular_wages")
    op.drop_column("muster_rolls", "total_overtime_hours")
    op.drop_column("muster_rolls", "regular_hours")
    op.drop_column("muster_rolls", "half_day_count")
    op.drop_column("muster_rolls", "absent_count")
    op.drop_column("muster_rolls", "present_count")
    op.drop_column("muster_rolls", "worker_count")
    op.drop_column("muster_rolls", "return_reason")
    op.drop_column("muster_rolls", "locked_at")
    op.drop_column("muster_rolls", "locked_by")
    op.drop_column("muster_rolls", "verified_at")
    op.drop_column("muster_rolls", "verified_by")
    op.drop_column("muster_rolls", "submitted_at")
    op.drop_column("muster_rolls", "submitted_by")
    op.drop_column("muster_rolls", "generated_at")
    op.drop_column("muster_rolls", "shift_id")
    op.drop_column("muster_rolls", "work_order_id")
    op.drop_column("muster_rolls", "contractor_id")
    op.drop_column("muster_rolls", "status")
    op.drop_column("muster_rolls", "source")
    op.drop_index(
        "ix_worker_attendance_changes_organization_id", table_name="worker_attendance_changes"
    )
    op.drop_index(
        "ix_worker_attendance_changes_attendance_id", table_name="worker_attendance_changes"
    )
    op.drop_table("worker_attendance_changes")
    op.drop_index("ix_muster_roll_lines_organization_id", table_name="muster_roll_lines")
    op.drop_index("ix_muster_roll_lines_muster_roll_id", table_name="muster_roll_lines")
    op.drop_table("muster_roll_lines")
    op.drop_index(
        "ix_attendance_correction_requests_status", table_name="attendance_correction_requests"
    )
    op.drop_index(
        "ix_attendance_correction_requests_organization_id",
        table_name="attendance_correction_requests",
    )
    op.drop_table("attendance_correction_requests")
    op.drop_index(
        "uq_worker_attendance_client_ref",
        table_name="worker_attendance",
        postgresql_where=sa.text("client_ref IS NOT NULL"),
    )
    op.drop_index("ix_worker_attendance_worker_date", table_name="worker_attendance")
    op.drop_index("ix_worker_attendance_project_date", table_name="worker_attendance")
    op.drop_index("ix_worker_attendance_org_date", table_name="worker_attendance")
    op.drop_index("ix_worker_attendance_muster_roll_id", table_name="worker_attendance")
    op.drop_index("ix_worker_attendance_contractor_date", table_name="worker_attendance")
    op.drop_table("worker_attendance")
    op.drop_index("uq_site_locations_place", table_name="site_locations")
    op.drop_index("ix_site_locations_work_site_id", table_name="site_locations")
    op.drop_index("ix_site_locations_organization_id", table_name="site_locations")
    op.drop_table("site_locations")
    op.drop_index(
        "uq_site_assignments_active",
        table_name="site_assignments",
        postgresql_where=sa.text("status = 'active'"),
    )
    op.drop_index("ix_site_assignments_project_id", table_name="site_assignments")
    op.drop_index("ix_site_assignments_organization_id", table_name="site_assignments")
    op.drop_index("ix_site_assignments_account_id", table_name="site_assignments")
    op.drop_table("site_assignments")
    op.drop_index("ix_construction_activities_project_id", table_name="construction_activities")
    op.drop_index(
        "ix_construction_activities_organization_id", table_name="construction_activities"
    )
    op.drop_table("construction_activities")
    op.drop_constraint("uq_muster_rolls_id_organization_id", "muster_rolls", type_="unique")
    op.alter_column("muster_rolls", "headcount", existing_type=sa.SMALLINT(), nullable=False)
    op.alter_column("muster_rolls", "deployment_id", existing_type=sa.UUID(), nullable=False)
    op.create_check_constraint(
        op.f("ck_muster_rolls_headcount"), "muster_rolls", "headcount > 0 AND headcount <= 5000"
    )
