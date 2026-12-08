"""module entitlement: which modules a company has

Revision ID: 0057
Revises: 0056
Create Date: 2026-12-08 13:00:00

The registry of modules is code (``app/modules/auth/modules.py``), so a new module needs no schema
change. Only the per-company switch is data: ``organization_modules``. Every existing organization
gets ``crm`` and ``hrms`` active, which is what it has today. ``module_roles`` gains a stable
``key`` (``hr_manager``) and ``is_default``.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0057"
down_revision: str | None = "0056"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "organization_modules",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("module_id", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=20), server_default="active", nullable=False),
        sa.Column(
            "enabled_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("enabled_by", sa.Uuid(), nullable=True),
        sa.Column("suspended_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status in ('active', 'suspended')", name=op.f("ck_organization_modules_status")
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_organization_modules_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "organization_id", "module_id", name=op.f("pk_organization_modules")
        ),
    )
    op.add_column("module_roles", sa.Column("key", sa.String(length=60), nullable=True))
    op.add_column(
        "module_roles",
        sa.Column("is_default", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.create_index(
        "uq_module_roles_org_module_key",
        "module_roles",
        ["organization_id", "module_id", "key"],
        unique=True,
        postgresql_where=sa.text("key IS NOT NULL"),
    )

    op.execute("ALTER TABLE organization_modules ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE organization_modules FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY organization_modules_tenant ON organization_modules "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )

    # Migration-owner backfill must bypass forced tenant policies on both tables.
    op.execute("ALTER TABLE organizations NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE organization_modules NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    op.execute(
        "INSERT INTO organization_modules (organization_id, module_id) "
        "SELECT o.id, m.module_id FROM organizations o "
        "CROSS JOIN (VALUES ('crm'), ('hrms')) AS m(module_id) ON CONFLICT DO NOTHING"
    )
    op.execute("ALTER TABLE organizations FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE organization_modules FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.drop_index(
        "uq_module_roles_org_module_key",
        table_name="module_roles",
        postgresql_where=sa.text("key IS NOT NULL"),
    )
    op.drop_column("module_roles", "is_default")
    op.drop_column("module_roles", "key")
    op.drop_table("organization_modules")
