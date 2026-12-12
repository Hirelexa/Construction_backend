"""safety clearances, worker gate passes and zone safety checklists

* ``worker_safety_clearances``: a worker's induction, medical fitness and PPE on a project.
* ``worker_gate_passes``: scannable QR passes; at most one active pass per worker and project.
* ``site_safety_checklists``: daily tower or zone inspections with corrective owners.
* Worker mobiles become ``+<country code><10 digits>``: a bare 10 digit number is Indian (+91).
* ``hrms:clearance_manage`` goes to the HR Manager, the Site Manager and the HRMS Administrator role
  of every organization.

Row level security like every other HRMS table.

Revision ID: 0086
Revises: 0085
Create Date: 2026-12-10 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0086"
down_revision: str | None = "0085"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("worker_safety_clearances", "worker_gate_passes", "site_safety_checklists")
SITE_MANAGER_BEFORE = (
    "Records daily labour attendance, submits muster rolls, and requests own leave."
)
SITE_MANAGER_AFTER = (
    "Records daily labour attendance, submits muster rolls, approves site team leave "
    "and timesheets, manages site safety, keeps workers safety-cleared, "
    "and requests own leave."
)


def _timestamps() -> list[sa.Column]:  # type: ignore[type-arg]
    return [
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
    ]


def _org_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["organization_id"],
        ["organizations.id"],
        name=op.f(f"fk_{table}_organization_id_organizations"),
        ondelete="CASCADE",
    )


def _child_fk(
    table: str, column: str, parent: str, ondelete: str = "CASCADE"
) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [column, "organization_id"],
        [f"{parent}.id", f"{parent}.organization_id"],
        name=f"fk_{table}_{column}_{parent}",
        ondelete=ondelete,
    )


def upgrade() -> None:
    t = "worker_safety_clearances"
    op.create_table(
        t,
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("worker_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("induction_status", sa.String(length=10), server_default="pending", nullable=False),
        sa.Column("induction_date", sa.Date(), nullable=True),
        sa.Column("medical_fitness", sa.String(length=10), server_default="pending", nullable=False),
        sa.Column("medical_valid_to", sa.Date(), nullable=True),
        sa.Column("ppe_issued", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "ppe_items",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("ppe_issued_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("verified_by", sa.Uuid(), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.CheckConstraint(
            "induction_status IN ('pending', 'passed', 'expired')", name=op.f(f"ck_{t}_induction")
        ),
        sa.CheckConstraint(
            "medical_fitness IN ('pending', 'fit', 'unfit', 'expired')", name=op.f(f"ck_{t}_medical")
        ),
        _org_fk(t),
        _child_fk(t, "worker_id", "contractor_workers"),
        _child_fk(t, "project_id", "projects"),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{t}")),
        sa.UniqueConstraint("worker_id", "project_id", name="uq_worker_safety_clearances_worker"),
    )
    op.create_index(f"ix_{t}_organization_id", t, ["organization_id"])
    op.create_index(f"ix_{t}_project_id", t, ["project_id"])

    t = "worker_gate_passes"
    op.create_table(
        t,
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("worker_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("work_site_id", sa.Uuid(), nullable=True),
        sa.Column("pass_number", sa.String(length=30), nullable=False),
        sa.Column("qr_token", sa.String(length=64), nullable=False),
        sa.Column("valid_from", sa.Date(), nullable=False),
        sa.Column("valid_to", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=12), server_default="active", nullable=False),
        sa.Column("issued_by", sa.Uuid(), nullable=True),
        sa.Column("revoked_by", sa.Uuid(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoke_reason", sa.String(length=300), nullable=True),
        *_timestamps(),
        sa.CheckConstraint(
            "status IN ('active', 'suspended', 'expired', 'revoked')", name=op.f(f"ck_{t}_status")
        ),
        sa.CheckConstraint("valid_to >= valid_from", name=op.f(f"ck_{t}_date_order")),
        _org_fk(t),
        _child_fk(t, "worker_id", "contractor_workers"),
        _child_fk(t, "project_id", "projects"),
        _child_fk(t, "work_site_id", "work_sites", "RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{t}")),
        sa.UniqueConstraint("organization_id", "pass_number", name="uq_worker_gate_passes_number"),
        sa.UniqueConstraint("qr_token", name="uq_worker_gate_passes_qr_token"),
    )
    op.create_index(f"ix_{t}_organization_id", t, ["organization_id"])
    op.create_index(f"ix_{t}_worker_id", t, ["worker_id"])
    op.create_index(
        "uq_worker_gate_passes_active",
        t,
        ["worker_id", "project_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )

    t = "site_safety_checklists"
    op.create_table(
        t,
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("work_site_id", sa.Uuid(), nullable=False),
        sa.Column("location_id", sa.Uuid(), nullable=True),
        sa.Column("check_date", sa.Date(), nullable=False),
        sa.Column("checklist_title", sa.String(length=150), nullable=False),
        sa.Column("items", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("overall_status", sa.String(length=20), nullable=False),
        sa.Column("submitted_by", sa.Uuid(), nullable=True),
        *_timestamps(),
        sa.CheckConstraint(
            "overall_status IN ('pass', 'action_required')", name=op.f(f"ck_{t}_overall")
        ),
        _org_fk(t),
        _child_fk(t, "project_id", "projects"),
        _child_fk(t, "work_site_id", "work_sites"),
        _child_fk(t, "location_id", "site_locations", "RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{t}")),
    )
    op.create_index(f"ix_{t}_organization_id", t, ["organization_id"])
    op.create_index("ix_site_safety_checklists_site_date", t, ["work_site_id", "check_date"])

    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} "
            "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
        )

    for table in ("module_role_permissions", "module_roles", "contractor_workers"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute(
        "UPDATE contractor_workers w SET mobile = '+91' || w.mobile "
        "WHERE w.mobile ~ '^[0-9]{10}$' AND NOT EXISTS ("
        "  SELECT 1 FROM contractor_workers o "
        "  WHERE o.organization_id = w.organization_id AND o.mobile = '+91' || w.mobile)"
    )
    op.execute(
        "INSERT INTO module_role_permissions (role_id, permission) "
        "SELECT id, 'hrms:clearance_manage' FROM module_roles WHERE module_id = 'hrms' "
        "AND (key IN ('hr_manager', 'site_manager') OR (key IS NULL AND name = 'Administrator')) "
        "ON CONFLICT DO NOTHING"
    )
    op.execute(
        f"UPDATE module_roles SET description = '{SITE_MANAGER_AFTER}' "
        f"WHERE module_id = 'hrms' AND key = 'site_manager' AND description = '{SITE_MANAGER_BEFORE}'"
    )
    for table in ("module_role_permissions", "module_roles", "contractor_workers"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    # Worker mobiles keep their country code: it is the same number, written in full.
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute("DELETE FROM module_role_permissions WHERE permission = 'hrms:clearance_manage'")
    op.execute(
        f"UPDATE module_roles SET description = '{SITE_MANAGER_BEFORE}' "
        f"WHERE module_id = 'hrms' AND key = 'site_manager' AND description = '{SITE_MANAGER_AFTER}'"
    )
    for table in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    for table in reversed(TABLES):
        op.execute(f"DROP POLICY IF EXISTS {table}_tenant ON {table}")
        op.drop_table(table)
