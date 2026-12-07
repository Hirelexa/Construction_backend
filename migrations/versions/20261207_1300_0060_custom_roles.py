"""custom roles: organization admins add their own roles to a module

Pre-defined roles stay in code (app/modules/auth/catalogue.py). A custom role belongs to one
organization and one module and is held as "custom:<id>" in module_memberships.role_key and
invitations.module_roles, so neither of those changes.

Revision ID: 0060
Revises: 0059
Create Date: 2026-12-07 13:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0060"
down_revision: str | None = "0059"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "custom_roles",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("module_id", sa.String(length=40), nullable=False),
        sa.Column("label", sa.String(length=80), nullable=False),
        sa.Column("description", sa.String(length=300), server_default="", nullable=False),
        sa.Column(
            "permissions",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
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
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            ondelete="CASCADE",
            name=op.f("fk_custom_roles_organization_id_organizations"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_custom_roles")),
        sa.UniqueConstraint(
            "organization_id", "module_id", "label", name=op.f("uq_custom_role_label")
        ),
    )
    op.create_index(
        op.f("ix_custom_roles_organization_id"), "custom_roles", ["organization_id"]
    )
    op.execute("ALTER TABLE custom_roles ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE custom_roles FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY custom_roles_tenant ON custom_roles "
        "USING (organization_id = app_org_id()) "
        "WITH CHECK (organization_id = app_org_id())"
    )


def downgrade() -> None:
    # Whoever held a custom role loses it with the table.
    op.execute("DELETE FROM module_memberships WHERE role_key LIKE 'custom:%'")
    op.execute("""
        UPDATE invitations SET module_roles = (
            SELECT coalesce(jsonb_object_agg(e.key, e.value), '{}'::jsonb)
            FROM jsonb_each_text(invitations.module_roles) AS e(key, value)
            WHERE e.value NOT LIKE 'custom:%'
        )
        WHERE EXISTS (
            SELECT 1 FROM jsonb_each_text(invitations.module_roles) AS e(key, value)
            WHERE e.value LIKE 'custom:%'
        )
    """)
    op.execute("DROP POLICY IF EXISTS custom_roles_tenant ON custom_roles")
    op.drop_index(op.f("ix_custom_roles_organization_id"), table_name="custom_roles")
    op.drop_table("custom_roles")
