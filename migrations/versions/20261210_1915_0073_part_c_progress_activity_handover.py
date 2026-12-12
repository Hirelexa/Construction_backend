"""daily physical progress logs, activity allocation defaults, and shift handovers

Revision ID: 0077
Revises: 0076
Create Date: 2026-12-10 19:15:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0077"
down_revision: str | None = "0076"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NIL_UUID = "00000000-0000-0000-0000-000000000000"
NEW_TABLES = ("daily_progress_logs", "site_handovers")


def upgrade() -> None:
    for table in ("worker_allocations", "construction_activities", "site_locations"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")

    op.add_column("worker_allocations", sa.Column("default_activity_id", sa.Uuid(), nullable=True))
    op.add_column("worker_allocations", sa.Column("default_location_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_worker_allocations_default_activity",
        "worker_allocations",
        "construction_activities",
        ["default_activity_id", "organization_id"],
        ["id", "organization_id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_worker_allocations_default_location",
        "worker_allocations",
        "site_locations",
        ["default_location_id", "organization_id"],
        ["id", "organization_id"],
        ondelete="RESTRICT",
    )
    for table in ("worker_allocations", "construction_activities", "site_locations"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")

    op.create_table(
        "daily_progress_logs",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("work_site_id", sa.Uuid(), nullable=False),
        sa.Column("location_id", sa.Uuid(), nullable=True),
        sa.Column("activity_id", sa.Uuid(), nullable=False),
        sa.Column("work_date", sa.Date(), nullable=False),
        sa.Column(
            "planned_qty",
            sa.Numeric(precision=12, scale=3),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "completed_qty",
            sa.Numeric(precision=12, scale=3),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("uom", sa.String(length=20), server_default="unit", nullable=False),
        sa.Column(
            "labour_hours_snapshot",
            sa.Numeric(precision=9, scale=2),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("delay_reason", sa.String(length=300), nullable=True),
        sa.Column("notes", sa.String(length=500), nullable=True),
        sa.Column(
            "photo_keys",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("recorded_by", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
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
        sa.CheckConstraint("planned_qty >= 0", name=op.f("ck_daily_progress_logs_planned_qty")),
        sa.CheckConstraint(
            "completed_qty >= 0", name=op.f("ck_daily_progress_logs_completed_qty")
        ),
        sa.CheckConstraint(
            "labour_hours_snapshot >= 0", name=op.f("ck_daily_progress_logs_labour_hours")
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_daily_progress_logs_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_daily_progress_logs_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["work_site_id", "organization_id"],
            ["work_sites.id", "work_sites.organization_id"],
            name="fk_daily_progress_logs_work_site_id_work_sites",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["location_id", "organization_id"],
            ["site_locations.id", "site_locations.organization_id"],
            name="fk_daily_progress_logs_location_id_site_locations",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["activity_id", "organization_id"],
            ["construction_activities.id", "construction_activities.organization_id"],
            name="fk_daily_progress_logs_activity",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_daily_progress_logs")),
        sa.UniqueConstraint("id", "organization_id", name="uq_daily_progress_logs_id_org"),
    )
    op.create_index(
        "ix_daily_progress_logs_org_date",
        "daily_progress_logs",
        ["organization_id", "work_date"],
        unique=False,
    )
    op.create_index(
        "ix_daily_progress_logs_project_activity",
        "daily_progress_logs",
        ["project_id", "activity_id", "work_date"],
        unique=False,
    )
    op.create_index(
        "uq_daily_progress_logs_entry",
        "daily_progress_logs",
        [
            "organization_id",
            "work_site_id",
            "activity_id",
            sa.text(f"coalesce(location_id, '{NIL_UUID}'::uuid)"),
            "work_date",
        ],
        unique=True,
    )

    op.create_table(
        "site_handovers",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("work_site_id", sa.Uuid(), nullable=False),
        sa.Column("shift_id", sa.Uuid(), nullable=False),
        sa.Column("handover_date", sa.Date(), nullable=False),
        sa.Column("outgoing_account_id", sa.Uuid(), nullable=False),
        sa.Column("incoming_account_id", sa.Uuid(), nullable=True),
        sa.Column("active_activities_summary", sa.Text(), nullable=False),
        sa.Column("manpower_summary", sa.Text(), nullable=True),
        sa.Column("open_issues", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="submitted", nullable=False),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("acknowledgement_note", sa.String(length=300), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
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
            "status IN ('submitted', 'acknowledged')",
            name=op.f("ck_site_handovers_status"),
        ),
        sa.CheckConstraint(
            "incoming_account_id IS NULL OR incoming_account_id <> outgoing_account_id",
            name=op.f("ck_site_handovers_different_supervisors"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_site_handovers_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_site_handovers_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["work_site_id", "organization_id"],
            ["work_sites.id", "work_sites.organization_id"],
            name="fk_site_handovers_work_site_id_work_sites",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["shift_id", "organization_id"],
            ["hrms_shifts.id", "hrms_shifts.organization_id"],
            name="fk_site_handovers_shift_id_hrms_shifts",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_site_handovers")),
        sa.UniqueConstraint("id", "organization_id", name="uq_site_handovers_id_org"),
    )
    op.create_index(
        "ix_site_handovers_org_date",
        "site_handovers",
        ["organization_id", "handover_date"],
        unique=False,
    )
    op.create_index(
        "ix_site_handovers_site_status",
        "site_handovers",
        ["work_site_id", "status"],
        unique=False,
    )
    op.create_index(
        "uq_site_handovers_site_shift_date",
        "site_handovers",
        ["organization_id", "work_site_id", "shift_id", "handover_date"],
        unique=True,
    )

    for table in NEW_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} "
            "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
        )

    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute(
        "INSERT INTO module_role_permissions (role_id, permission) "
        "SELECT id, perm FROM module_roles, "
        "(VALUES ('hr_manager', 'hrms:progress_record'), "
        "('site_manager', 'hrms:progress_record'), "
        "('site_manager', 'hrms:handover_manage')) AS grants(role_key, perm) "
        "WHERE module_id = 'hrms' AND key = grants.role_key "
        "ON CONFLICT DO NOTHING"
    )
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute(
        "DELETE FROM module_role_permissions p USING module_roles r "
        "WHERE p.role_id = r.id AND r.module_id = 'hrms' "
        "AND ((r.key = 'hr_manager' AND p.permission = 'hrms:progress_record') "
        "OR (r.key = 'site_manager' AND p.permission IN ('hrms:progress_record', 'hrms:handover_manage')))"
    )
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")

    for table in NEW_TABLES:
        op.execute(f"DROP POLICY IF EXISTS {table}_tenant ON {table}")

    op.drop_index("uq_site_handovers_site_shift_date", table_name="site_handovers")
    op.drop_index("ix_site_handovers_site_status", table_name="site_handovers")
    op.drop_index("ix_site_handovers_org_date", table_name="site_handovers")
    op.drop_table("site_handovers")

    op.drop_index("uq_daily_progress_logs_entry", table_name="daily_progress_logs")
    op.drop_index("ix_daily_progress_logs_project_activity", table_name="daily_progress_logs")
    op.drop_index("ix_daily_progress_logs_org_date", table_name="daily_progress_logs")
    op.drop_table("daily_progress_logs")

    op.drop_constraint(
        "fk_worker_allocations_default_location",
        "worker_allocations",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_worker_allocations_default_activity",
        "worker_allocations",
        type_="foreignkey",
    )
    op.drop_column("worker_allocations", "default_location_id")
    op.drop_column("worker_allocations", "default_activity_id")
