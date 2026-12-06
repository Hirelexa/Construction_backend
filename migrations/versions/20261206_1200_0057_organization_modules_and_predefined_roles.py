"""organization modules and pre-defined module roles

Each organization has enabled modules (organization_modules). A user's access inside a module is one
pre-defined role key from app/modules/auth/catalogue.py (module_memberships.role_key), so the
per-organization module_roles tables go. Organization roles shrink to Administrator and Member.

Existing data: every organization gets both modules; old organization and module role names are
translated to role keys (see LEGACY below, the same mapping as catalogue.LEGACY_ROLE_MAP).

Revision ID: 0057
Revises: 0056
Create Date: 2026-12-06 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0057"
down_revision: str | None = "0056"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# old role name -> (crm role key, hrms role key); NULL means no access to that module.
LEGACY: dict[str, tuple[str | None, str | None]] = {
    "Administrator": ("crm_admin", "hr_admin"),
    "Project manager": ("crm_admin", "hr_manager"),
    "Sales executive": ("sales_executive", None),
    "Accounts": ("accounts_manager", None),
    "Viewer": ("management", "hr_viewer"),
}


def _legacy_values() -> str:
    def lit(v: str | None) -> str:
        return "NULL" if v is None else f"'{v}'"

    return ", ".join(f"('{name}', {lit(crm)}, {lit(hrms)})" for name, (crm, hrms) in LEGACY.items())


def upgrade() -> None:
    # --- enabled modules ----------------------------------------------------------------------
    op.create_table(
        "organization_modules",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("module_id", sa.String(length=40), nullable=False),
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
            "status in ('active', 'suspended')", name=op.f("ck_organization_modules_status")
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            ondelete="CASCADE",
            name=op.f("fk_organization_modules_organization_id_organizations"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_organization_modules")),
        sa.UniqueConstraint("organization_id", "module_id", name=op.f("uq_organization_module")),
    )
    op.create_index(
        op.f("ix_organization_modules_organization_id"),
        "organization_modules",
        ["organization_id"],
    )
    op.execute("ALTER TABLE organization_modules ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE organization_modules FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY organization_modules_tenant ON organization_modules "
        "USING (organization_id = app_org_id()) "
        "WITH CHECK (organization_id = app_org_id())"
    )
    op.execute(
        "INSERT INTO organization_modules (organization_id, module_id) "
        "SELECT o.id, m.module_id FROM organizations o "
        "CROSS JOIN (VALUES ('crm'), ('hrms')) AS m(module_id)"
    )

    legacy = f"(VALUES {_legacy_values()}) AS legacy(name, crm, hrms)"

    # --- module memberships: role id -> role key ----------------------------------------------
    op.add_column("module_memberships", sa.Column("role_key", sa.String(length=60), nullable=True))
    op.execute(f"""
        UPDATE module_memberships mm
        SET role_key = CASE mm.module_id WHEN 'crm' THEN legacy.crm ELSE legacy.hrms END
        FROM module_roles mr, {legacy}
        WHERE mr.id = mm.role_id AND legacy.name = mr.name
    """)
    # Users with no membership for a module get one from their organization role.
    op.execute(f"""
        INSERT INTO module_memberships (account_id, organization_id, module_id, role_key, status)
        SELECT u.account_id, u.organization_id, m.module_id,
               CASE m.module_id WHEN 'crm' THEN legacy.crm ELSE legacy.hrms END, 'active'
        FROM users u
        JOIN roles r ON r.id = u.role_id
        JOIN {legacy} ON legacy.name = r.name
        CROSS JOIN (VALUES ('crm'), ('hrms')) AS m(module_id)
        WHERE CASE m.module_id WHEN 'crm' THEN legacy.crm ELSE legacy.hrms END IS NOT NULL
          AND NOT EXISTS (
            SELECT 1 FROM module_memberships x
            WHERE x.account_id = u.account_id AND x.organization_id = u.organization_id
              AND x.module_id = m.module_id
          )
    """)
    op.execute("DELETE FROM module_memberships WHERE role_key IS NULL")
    op.alter_column("module_memberships", "role_key", nullable=False)
    op.drop_constraint(
        op.f("fk_module_memberships_role_id_module_roles"), "module_memberships", type_="foreignkey"
    )
    op.drop_index(op.f("ix_module_memberships_role_id"), table_name="module_memberships")
    op.drop_column("module_memberships", "role_id")

    # --- invitations: module role id -> role keys ---------------------------------------------
    op.add_column(
        "invitations",
        sa.Column(
            "module_roles",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.execute(f"""
        UPDATE invitations i
        SET module_roles = jsonb_strip_nulls(jsonb_build_object('crm', legacy.crm,
                                                                'hrms', legacy.hrms))
        FROM roles r, {legacy}
        WHERE r.id = i.role_id AND legacy.name = r.name
    """)
    op.drop_constraint(
        op.f("fk_invitations_module_role_id_module_roles"), "invitations", type_="foreignkey"
    )
    op.drop_index(op.f("ix_invitations_module_role_id"), table_name="invitations")
    op.drop_column("invitations", "module_role_id")

    # --- organization roles: Administrator and Member only -------------------------------------
    op.execute("""
        INSERT INTO roles (organization_id, name, description, is_system)
        SELECT o.id, 'Member', 'Uses the modules their module roles allow.', false
        FROM organizations o
        WHERE NOT EXISTS (SELECT 1 FROM roles r WHERE r.organization_id = o.id AND r.name = 'Member')
    """)
    for table in ("users", "organization_memberships", "invitations"):
        op.execute(f"""
            UPDATE {table} t SET role_id = member.id
            FROM roles old, roles member
            WHERE old.id = t.role_id AND old.is_system = false AND old.name <> 'Member'
              AND member.organization_id = old.organization_id AND member.name = 'Member'
        """)
    op.execute("DELETE FROM role_permissions")
    op.execute("DELETE FROM roles WHERE is_system = false AND name <> 'Member'")
    op.execute(
        "UPDATE roles SET description = "
        "'Organization admin: invites users, assigns module roles, sees the audit log.' "
        "WHERE is_system = true"
    )

    op.drop_table("module_role_permissions")
    op.drop_table("module_roles")


def downgrade() -> None:
    # Schema only: the old per-organization module roles are not rebuilt.
    op.create_table(
        "module_roles",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("module_id", sa.String(length=40), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("description", sa.String(length=300), server_default="", nullable=False),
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
            name=op.f("fk_module_roles_organization_id_organizations"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_module_roles")),
        sa.UniqueConstraint(
            "organization_id", "module_id", "name", name=op.f("uq_module_role_org_module_name")
        ),
    )
    op.create_index(op.f("ix_module_roles_module_id"), "module_roles", ["module_id"])
    op.create_index(op.f("ix_module_roles_organization_id"), "module_roles", ["organization_id"])
    op.create_table(
        "module_role_permissions",
        sa.Column("role_id", sa.Uuid(), nullable=False),
        sa.Column("permission", sa.String(length=80), nullable=False),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["module_roles.id"],
            ondelete="CASCADE",
            name=op.f("fk_module_role_permissions_role_id_module_roles"),
        ),
        sa.PrimaryKeyConstraint("role_id", "permission", name=op.f("pk_module_role_permissions")),
    )
    for table in ("module_roles", "module_role_permissions"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY module_roles_tenant ON module_roles "
        "USING (organization_id = app_org_id()) "
        "WITH CHECK (organization_id = app_org_id())"
    )
    op.execute(
        "CREATE POLICY module_role_permissions_tenant ON module_role_permissions "
        "USING (EXISTS (SELECT 1 FROM module_roles r WHERE r.id=role_id))"
    )

    op.add_column("invitations", sa.Column("module_role_id", sa.Uuid(), nullable=True))
    op.create_index(op.f("ix_invitations_module_role_id"), "invitations", ["module_role_id"])
    op.create_foreign_key(
        op.f("fk_invitations_module_role_id_module_roles"),
        "invitations",
        "module_roles",
        ["module_role_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.drop_column("invitations", "module_roles")

    op.add_column("module_memberships", sa.Column("role_id", sa.Uuid(), nullable=True))
    op.create_index(op.f("ix_module_memberships_role_id"), "module_memberships", ["role_id"])
    op.create_foreign_key(
        op.f("fk_module_memberships_role_id_module_roles"),
        "module_memberships",
        "module_roles",
        ["role_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.drop_column("module_memberships", "role_key")

    op.execute("DROP POLICY organization_modules_tenant ON organization_modules")
    op.drop_index(
        op.f("ix_organization_modules_organization_id"), table_name="organization_modules"
    )
    op.drop_table("organization_modules")
