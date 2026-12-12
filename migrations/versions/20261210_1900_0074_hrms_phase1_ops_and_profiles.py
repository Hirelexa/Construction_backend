"""hrms phase 1 profiles, leave holidays, adjustments, timesheets, appraisals, and permissions

Revision ID: 0074
Revises: 0073
Create Date: 2026-12-10 19:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0074"
down_revision: str | None = "0073"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_TABLES = ("employee_history", "hrms_holidays", "hrms_leave_adjustments")

ROLE_PERMISSIONS = (
    ("hr_manager", "hrms:team_leave_approve"),
    ("hr_manager", "hrms:timesheet_own"),
    ("hr_manager", "hrms:timesheet_approve"),
    ("hr_manager", "hrms:safety_site"),
    ("hr_manager", "hrms:appraisal_own"),
    ("site_manager", "hrms:team_leave_approve"),
    ("site_manager", "hrms:timesheet_approve"),
    ("site_manager", "hrms:safety_site"),
    ("employee", "hrms:timesheet_own"),
    ("employee", "hrms:appraisal_own"),
)


def upgrade() -> None:
    # 1. employees columns + sealed check constraints
    op.add_column("employees", sa.Column("date_of_birth", sa.Date(), nullable=True))
    op.add_column("employees", sa.Column("gender", sa.String(length=20), nullable=True))
    op.add_column("employees", sa.Column("blood_group", sa.String(length=10), nullable=True))
    op.add_column("employees", sa.Column("personal_email", sa.String(length=200), nullable=True))
    op.add_column("employees", sa.Column("alternate_phone", sa.String(length=30), nullable=True))
    op.add_column("employees", sa.Column("permanent_address", sa.Text(), nullable=True))
    op.add_column("employees", sa.Column("probation_end_date", sa.Date(), nullable=True))
    op.add_column("employees", sa.Column("grade", sa.String(length=40), nullable=True))
    op.add_column("employees", sa.Column("statutory_uan", sa.String(length=20), nullable=True))
    op.add_column("employees", sa.Column("pf_no", sa.String(length=30), nullable=True))
    op.add_column("employees", sa.Column("esic_no", sa.String(length=30), nullable=True))
    op.add_column("employees", sa.Column("bank_name", sa.String(length=120), nullable=True))
    op.add_column("employees", sa.Column("bank_ifsc", sa.String(length=20), nullable=True))
    op.add_column("employees", sa.Column("pan_encrypted", sa.LargeBinary(), nullable=True))
    op.add_column("employees", sa.Column("pan_key_id", sa.SmallInteger(), nullable=True))
    op.add_column("employees", sa.Column("pan_hash", sa.CHAR(length=64), nullable=True))
    op.add_column("employees", sa.Column("pan_last4", sa.String(length=4), nullable=True))
    op.add_column("employees", sa.Column("bank_account_encrypted", sa.LargeBinary(), nullable=True))
    op.add_column("employees", sa.Column("bank_account_key_id", sa.SmallInteger(), nullable=True))
    op.add_column("employees", sa.Column("bank_account_hash", sa.CHAR(length=64), nullable=True))
    op.add_column("employees", sa.Column("bank_account_last4", sa.String(length=4), nullable=True))
    op.create_check_constraint(
        "ck_employees_pan_sealed",
        "employees",
        "num_nonnulls(pan_encrypted, pan_key_id, pan_hash, pan_last4) IN (0, 4)",
    )
    op.create_check_constraint(
        "ck_employees_bank_sealed",
        "employees",
        "num_nonnulls(bank_account_encrypted, bank_account_key_id, "
        "bank_account_hash, bank_account_last4) IN (0, 4)",
    )

    # 2. employee_history
    op.create_table(
        "employee_history",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(length=40), nullable=False),
        sa.Column("field_name", sa.String(length=60), nullable=False),
        sa.Column("previous_value", sa.Text(), nullable=True),
        sa.Column("new_value", sa.Text(), nullable=True),
        sa.Column("effective_date", sa.Date(), nullable=True),
        sa.Column("changed_by", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_employee_history_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["employee_id", "organization_id"],
            ["employees.id", "employees.organization_id"],
            name="fk_employee_history_employee_id_employees",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["changed_by"],
            ["users.id"],
            name=op.f("fk_employee_history_changed_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_employee_history")),
    )
    op.create_index(
        "ix_employee_history_organization_id", "employee_history", ["organization_id"], unique=False
    )
    op.create_index(
        "ix_employee_history_employee",
        "employee_history",
        ["employee_id", sa.text("created_at DESC")],
        unique=False,
    )

    # 3. hrms_leave_policies & hrms_leave_requests
    op.add_column(
        "hrms_leave_policies",
        sa.Column(
            "allow_half_day", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
    )
    op.add_column(
        "hrms_leave_policies",
        sa.Column(
            "allow_carry_forward", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )
    op.add_column(
        "hrms_leave_policies",
        sa.Column("max_carry_forward_days", sa.Numeric(precision=5, scale=1), nullable=True),
    )

    op.add_column(
        "hrms_leave_requests",
        sa.Column("is_half_day", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column(
        "hrms_leave_requests",
        sa.Column("half_day_session", sa.String(length=16), nullable=True),
    )
    op.add_column(
        "hrms_leave_requests",
        sa.Column("handover_to", sa.String(length=120), nullable=True),
    )
    op.add_column(
        "hrms_leave_requests",
        sa.Column("contact_during_leave", sa.String(length=40), nullable=True),
    )
    op.create_check_constraint(
        "ck_hrms_leave_requests_half_day_single_day",
        "hrms_leave_requests",
        "NOT is_half_day OR start_date = end_date",
    )
    op.create_check_constraint(
        "ck_hrms_leave_requests_half_day_session",
        "hrms_leave_requests",
        "half_day_session IS NULL OR half_day_session IN ('first_half', 'second_half')",
    )

    # 4. hrms_holidays
    op.create_table(
        "hrms_holidays",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=True),
        sa.Column("holiday_date", sa.Date(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("is_optional", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("status", sa.String(length=20), server_default="active", nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint("status IN ('active', 'inactive')", name="ck_hrms_holidays_status"),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_hrms_holidays_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_hrms_holidays_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_hrms_holidays")),
    )
    op.create_index(
        "ix_hrms_holidays_organization_id", "hrms_holidays", ["organization_id"], unique=False
    )
    op.create_index(
        "ix_hrms_holidays_org_date",
        "hrms_holidays",
        ["organization_id", "holiday_date"],
        unique=False,
    )

    # 5. hrms_leave_adjustments
    op.create_table(
        "hrms_leave_adjustments",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("policy_id", sa.Uuid(), nullable=False),
        sa.Column("year", sa.SmallInteger(), nullable=False),
        sa.Column(
            "opening_balance",
            sa.Numeric(precision=5, scale=1),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "adjustment_days",
            sa.Numeric(precision=5, scale=1),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("reason", sa.String(length=300), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.CheckConstraint("year >= 2000 AND year <= 2100", name="ck_hrms_leave_adjustments_year"),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_hrms_leave_adjustments_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["employee_id", "organization_id"],
            ["employees.id", "employees.organization_id"],
            name="fk_hrms_leave_adjustments_employee_id_employees",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["policy_id", "organization_id"],
            ["hrms_leave_policies.id", "hrms_leave_policies.organization_id"],
            name="fk_hrms_leave_adjustments_policy_id_hrms_leave_policies",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_hrms_leave_adjustments_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_hrms_leave_adjustments")),
    )
    op.create_index(
        "ix_hrms_leave_adjustments_organization_id",
        "hrms_leave_adjustments",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_hrms_leave_adjustments_emp_policy_year",
        "hrms_leave_adjustments",
        ["employee_id", "policy_id", "year"],
        unique=False,
    )

    # 6. hrms_timesheets & hrms_appraisals
    op.add_column("hrms_timesheets", sa.Column("activity_id", sa.Uuid(), nullable=True))
    op.add_column(
        "hrms_timesheets", sa.Column("rejection_note", sa.String(length=300), nullable=True)
    )
    # PostgreSQL checks both tables when adding the FK; let the owner bypass forced RLS.
    op.execute("ALTER TABLE hrms_timesheets NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE construction_activities NO FORCE ROW LEVEL SECURITY")
    op.create_foreign_key(
        "fk_hrms_timesheets_activity_id_construction_activities",
        "hrms_timesheets",
        "construction_activities",
        ["activity_id", "organization_id"],
        ["id", "organization_id"],
        ondelete="SET NULL",
    )
    op.execute("ALTER TABLE construction_activities FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE hrms_timesheets FORCE ROW LEVEL SECURITY")

    op.add_column(
        "hrms_appraisals",
        sa.Column("self_assessment_notes", sa.String(length=1000), nullable=True),
    )
    op.add_column(
        "hrms_appraisals",
        sa.Column("self_submitted_at", sa.DateTime(timezone=True), nullable=True),
    )

    # 7. RLS on new tables
    for table in NEW_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} "
            "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
        )

    # 8. Backfill the 5 narrow permissions into existing module_role_permissions
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    for role_key, perm in ROLE_PERMISSIONS:
        op.execute(
            "INSERT INTO module_role_permissions (role_id, permission) "
            f"SELECT id, '{perm}' FROM module_roles "
            f"WHERE module_id = 'hrms' AND key = '{role_key}' "
            "ON CONFLICT DO NOTHING"
        )
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    for role_key, perm in ROLE_PERMISSIONS:
        op.execute(
            "DELETE FROM module_role_permissions p USING module_roles r "
            f"WHERE p.role_id = r.id AND r.module_id = 'hrms' AND r.key = '{role_key}' "
            f"AND p.permission = '{perm}'"
        )
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")

    for table in NEW_TABLES:
        op.execute(f"DROP POLICY IF EXISTS {table}_tenant ON {table}")

    op.drop_column("hrms_appraisals", "self_submitted_at")
    op.drop_column("hrms_appraisals", "self_assessment_notes")

    op.drop_constraint(
        "fk_hrms_timesheets_activity_id_construction_activities",
        "hrms_timesheets",
        type_="foreignkey",
    )
    op.drop_column("hrms_timesheets", "rejection_note")
    op.drop_column("hrms_timesheets", "activity_id")

    op.drop_index("ix_hrms_leave_adjustments_emp_policy_year", table_name="hrms_leave_adjustments")
    op.drop_index("ix_hrms_leave_adjustments_organization_id", table_name="hrms_leave_adjustments")
    op.drop_table("hrms_leave_adjustments")

    op.drop_index("ix_hrms_holidays_org_date", table_name="hrms_holidays")
    op.drop_index("ix_hrms_holidays_organization_id", table_name="hrms_holidays")
    op.drop_table("hrms_holidays")

    op.drop_constraint(
        "ck_hrms_leave_requests_half_day_session", "hrms_leave_requests", type_="check"
    )
    op.drop_constraint(
        "ck_hrms_leave_requests_half_day_single_day", "hrms_leave_requests", type_="check"
    )
    op.drop_column("hrms_leave_requests", "contact_during_leave")
    op.drop_column("hrms_leave_requests", "handover_to")
    op.drop_column("hrms_leave_requests", "half_day_session")
    op.drop_column("hrms_leave_requests", "is_half_day")

    op.drop_column("hrms_leave_policies", "max_carry_forward_days")
    op.drop_column("hrms_leave_policies", "allow_carry_forward")
    op.drop_column("hrms_leave_policies", "allow_half_day")

    op.drop_index("ix_employee_history_employee", table_name="employee_history")
    op.drop_index("ix_employee_history_organization_id", table_name="employee_history")
    op.drop_table("employee_history")

    op.drop_constraint("ck_employees_bank_sealed", "employees", type_="check")
    op.drop_constraint("ck_employees_pan_sealed", "employees", type_="check")
    for col in (
        "bank_account_last4",
        "bank_account_hash",
        "bank_account_key_id",
        "bank_account_encrypted",
        "pan_last4",
        "pan_hash",
        "pan_key_id",
        "pan_encrypted",
        "bank_ifsc",
        "bank_name",
        "esic_no",
        "pf_no",
        "statutory_uan",
        "grade",
        "probation_end_date",
        "permanent_address",
        "alternate_phone",
        "personal_email",
        "blood_group",
        "gender",
        "date_of_birth",
    ):
        op.drop_column("employees", col)
