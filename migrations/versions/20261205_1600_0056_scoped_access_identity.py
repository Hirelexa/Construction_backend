"""scoped access identity, module roles and project memberships

Revision ID: 0053
Revises: 0052
Create Date: 2026-12-05 16:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0056"
down_revision: str | None = "0055"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RLS_BACKFILL_TABLES = ("users", "roles", "role_permissions", "projects")


def upgrade() -> None:
    op.execute(
        "CREATE FUNCTION app_account_id() RETURNS uuid LANGUAGE sql STABLE AS "
        "$$ SELECT NULLIF(current_setting('app.account_id', true), '')::uuid $$"
    )

    # These compatibility copies span tenants; the migration table owner must see rows without
    # request-scoped RLS settings. Restore FORCE before the transaction commits.
    for table in RLS_BACKFILL_TABLES:
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")

    op.create_table(
        "accounts",
        sa.Column("email", postgresql.CITEXT(), nullable=False),
        sa.Column("name", sa.String(length=150), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column(
            "password_changed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("status", sa.String(length=20), server_default="active", nullable=False),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.CheckConstraint("status in ('active', 'suspended')", name=op.f("ck_accounts_status")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_accounts")),
        sa.UniqueConstraint("email", name=op.f("uq_accounts_email")),
    )

    op.add_column("users", sa.Column("account_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_users_account_id_accounts"),
        "users",
        "accounts",
        ["account_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(op.f("ix_users_account_id"), "users", ["account_id"])
    op.create_index(op.f("ix_users_email"), "users", ["email"])
    op.execute(
        "INSERT INTO accounts "
        "(id,email,name,password_hash,password_changed_at,status,"
        "last_login_at,created_at,updated_at) "
        "SELECT id,email,name,password_hash,password_changed_at,status,last_login_at,"
        "created_at,updated_at FROM users"
    )
    op.execute("UPDATE users SET account_id = id")
    op.drop_constraint(op.f("uq_users_email"), "users", type_="unique")
    op.create_unique_constraint(
        op.f("uq_users_account_id_organization_id"),
        "users",
        ["account_id", "organization_id"],
    )
    op.alter_column("users", "account_id", nullable=False)

    op.create_table(
        "organization_memberships",
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("role_id", sa.Uuid(), nullable=False),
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
            "status in ('active', 'suspended')", name=op.f("ck_organization_memberships_status")
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            ondelete="CASCADE",
            name=op.f("fk_organization_memberships_account_id_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            ondelete="CASCADE",
            name=op.f("fk_organization_memberships_organization_id_organizations"),
        ),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["roles.id"],
            ondelete="RESTRICT",
            name=op.f("fk_organization_memberships_role_id_roles"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_organization_memberships")),
        sa.UniqueConstraint(
            "account_id", "organization_id", name=op.f("uq_org_membership_account_org")
        ),
    )
    op.create_index(
        op.f("ix_organization_memberships_account_id"), "organization_memberships", ["account_id"]
    )
    op.create_index(
        op.f("ix_organization_memberships_organization_id"),
        "organization_memberships",
        ["organization_id"],
    )
    op.create_index(
        op.f("ix_organization_memberships_role_id"), "organization_memberships", ["role_id"]
    )
    op.execute(
        "INSERT INTO organization_memberships "
        "(id,account_id,organization_id,role_id,status,created_at,updated_at) "
        "SELECT gen_random_uuid(),account_id,organization_id,role_id,status,created_at,updated_at "
        "FROM users"
    )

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

    op.create_table(
        "module_memberships",
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("module_id", sa.String(length=40), nullable=False),
        sa.Column("role_id", sa.Uuid(), nullable=True),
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
            "status in ('active', 'suspended')", name=op.f("ck_module_memberships_status")
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            ondelete="CASCADE",
            name=op.f("fk_module_memberships_account_id_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            ondelete="CASCADE",
            name=op.f("fk_module_memberships_organization_id_organizations"),
        ),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["module_roles.id"],
            ondelete="SET NULL",
            name=op.f("fk_module_memberships_role_id_module_roles"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_module_memberships")),
        sa.UniqueConstraint(
            "account_id",
            "organization_id",
            "module_id",
            name=op.f("uq_module_membership_account_org_module"),
        ),
    )
    op.create_index(op.f("ix_module_memberships_account_id"), "module_memberships", ["account_id"])
    op.create_index(
        op.f("ix_module_memberships_organization_id"), "module_memberships", ["organization_id"]
    )
    op.create_index(op.f("ix_module_memberships_module_id"), "module_memberships", ["module_id"])
    op.create_index(op.f("ix_module_memberships_role_id"), "module_memberships", ["role_id"])

    # Compatibility backfill: create module roles mirroring existing organization roles.
    op.execute("""
        INSERT INTO module_roles (organization_id,module_id,name,description)
        SELECT r.organization_id, m.module_id, r.name,
               'Compatibility role copied from the organization role during scoped-access migration'
        FROM roles r
        CROSS JOIN (VALUES ('crm'), ('hrms')) AS m(module_id)
        WHERE NOT EXISTS (
          SELECT 1 FROM module_roles mr
          WHERE mr.organization_id=r.organization_id AND mr.module_id=m.module_id AND mr.name=r.name
        )
    """)

    op.execute("""
        INSERT INTO module_role_permissions (role_id,permission)
        SELECT mr.id, rp.permission
        FROM module_roles mr
        JOIN roles r ON r.organization_id=mr.organization_id AND r.name=mr.name
        JOIN role_permissions rp ON rp.role_id=r.id
        WHERE (mr.module_id='hrms' AND rp.permission LIKE 'hrms:%')
           OR (mr.module_id='crm' AND rp.permission NOT LIKE 'hrms:%')
        ON CONFLICT DO NOTHING
    """)

    op.execute("""
        INSERT INTO module_role_permissions (role_id,permission)
        SELECT mr.id, p.permission
        FROM module_roles mr
        JOIN roles r ON r.organization_id=mr.organization_id AND r.name=mr.name
        CROSS JOIN (
          VALUES
          ('crm','dashboard:view'),('crm','marketing:view'),('crm','marketing:spend'),
          ('crm','marketing:campaign'),('crm','marketing:connect'),('crm','sales:view'),
          ('crm','sales:view_all'),('crm','sales:edit'),('crm','sales:convert'),
          ('crm','sales:book'),('crm','sales:delete'),('crm','sales:assign'),
          ('crm','sales:import'),('crm','sales:export'),('crm','sales:sources'),
          ('crm','sales:manage_bookings'),('crm','inventory:view'),('crm','inventory:open'),
          ('crm','inventory:hold'),('crm','inventory:book'),('crm','inventory:manage'),
          ('crm','finance:view'),('crm','finance:invoice'),('crm','finance:payments'),
          ('crm','finance:expenses'),('crm','finance:manage'),('crm','finance:reconcile'),
          ('crm','finance:close_period'),('crm','owners:view'),('crm','owners:view_extended'),
          ('crm','owners:edit'),('crm','owners:verify_kyc'),('crm','owners:reveal_pan'),
          ('crm','owners:contracts'),('crm','owners:manage_templates'),('crm','owners:notify'),
          ('crm','partners:view'),('crm','partners:manage'),('crm','partners:approve'),
          ('crm','partners:commission_approve'),('crm','partners:commission_pay'),
          ('crm','partners:reveal_bank'),
          ('hrms','hrms:view'),('hrms','hrms:manage'),('hrms','hrms:recruit'),
          ('hrms','hrms:attendance'),('hrms','hrms:biometrics'),('hrms','hrms:labour'),
          ('hrms','hrms:safety'),('hrms','hrms:shifts'),('hrms','hrms:leave'),
          ('hrms','hrms:payroll')
        ) AS p(module_id,permission)
        WHERE r.is_system=true AND p.module_id=mr.module_id
        ON CONFLICT DO NOTHING
    """)

    op.execute("""
        INSERT INTO module_memberships (account_id,organization_id,module_id,role_id,status)
        SELECT u.account_id,u.organization_id,mr.module_id,mr.id,u.status
        FROM users u
        JOIN roles r ON r.id=u.role_id
        JOIN module_roles mr ON mr.organization_id=u.organization_id
                            AND mr.name=r.name
        WHERE (mr.module_id='hrms' AND (
          r.is_system=true OR EXISTS (
            SELECT 1 FROM role_permissions rp WHERE rp.role_id=r.id AND rp.permission LIKE 'hrms:%'
          )
        ))
           OR (mr.module_id='crm' AND (
          r.is_system=true OR EXISTS (
            SELECT 1 FROM role_permissions rp
            WHERE rp.role_id=r.id
              AND rp.permission NOT LIKE 'hrms:%'
              AND rp.permission NOT IN ('users:invite','users:manage','roles:manage','audit:view')
          )
        ))
        ON CONFLICT DO NOTHING
    """)

    op.create_table(
        "project_roles",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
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
            name=op.f("fk_project_roles_organization_id_organizations"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            ondelete="CASCADE",
            name=op.f("fk_project_roles_project_id_projects"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_project_roles")),
        sa.UniqueConstraint(
            "organization_id", "project_id", "name", name=op.f("uq_project_role_project_name")
        ),
    )
    op.create_index(op.f("ix_project_roles_organization_id"), "project_roles", ["organization_id"])
    op.create_index(op.f("ix_project_roles_project_id"), "project_roles", ["project_id"])

    op.create_table(
        "project_role_permissions",
        sa.Column("role_id", sa.Uuid(), nullable=False),
        sa.Column("permission", sa.String(length=80), nullable=False),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["project_roles.id"],
            ondelete="CASCADE",
            name=op.f("fk_project_role_permissions_role_id_project_roles"),
        ),
        sa.PrimaryKeyConstraint("role_id", "permission", name=op.f("pk_project_role_permissions")),
    )

    op.create_table(
        "project_memberships",
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("role_id", sa.Uuid(), nullable=False),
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
            "status in ('active', 'suspended')", name=op.f("ck_project_memberships_status")
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            ondelete="CASCADE",
            name=op.f("fk_project_memberships_account_id_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            ondelete="CASCADE",
            name=op.f("fk_project_memberships_organization_id_organizations"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            ondelete="CASCADE",
            name=op.f("fk_project_memberships_project_id_projects"),
        ),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["project_roles.id"],
            ondelete="RESTRICT",
            name=op.f("fk_project_memberships_role_id_project_roles"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_project_memberships")),
        sa.UniqueConstraint(
            "account_id",
            "organization_id",
            "project_id",
            name=op.f("uq_project_membership_account_org_project"),
        ),
        sa.UniqueConstraint("id", "organization_id", name=op.f("uq_project_memberships_id_org")),
    )
    op.create_index(
        op.f("ix_project_memberships_account_id"), "project_memberships", ["account_id"]
    )
    op.create_index(
        op.f("ix_project_memberships_organization_id"), "project_memberships", ["organization_id"]
    )
    op.create_index(
        op.f("ix_project_memberships_project_id"), "project_memberships", ["project_id"]
    )
    op.create_index(op.f("ix_project_memberships_role_id"), "project_memberships", ["role_id"])

    # Compatibility backfill keeps existing project visibility for existing users.
    op.execute("""
        INSERT INTO project_roles (organization_id,project_id,name,description)
        SELECT p.organization_id,p.id,r.name,
               'Compatibility role copied from the organization role during scoped-access migration'
        FROM projects p
        JOIN roles r ON r.organization_id=p.organization_id
    """)
    op.execute("""
        INSERT INTO project_role_permissions (role_id,permission)
        SELECT pr.id,rp.permission
        FROM project_roles pr
        JOIN roles r ON r.organization_id=pr.organization_id AND r.name=pr.name
        JOIN role_permissions rp ON rp.role_id=r.id
        WHERE rp.permission NOT LIKE 'hrms:%'
          AND rp.permission NOT IN ('users:invite','users:manage','roles:manage','audit:view')
        ON CONFLICT DO NOTHING
    """)
    op.execute("""
        INSERT INTO project_role_permissions (role_id,permission)
        SELECT pr.id,p.permission
        FROM project_roles pr
        JOIN roles r ON r.organization_id=pr.organization_id AND r.name=pr.name
        CROSS JOIN (VALUES
          ('dashboard:view'),('marketing:view'),('marketing:spend'),('marketing:campaign'),
          ('marketing:connect'),('sales:view'),('sales:view_all'),('sales:edit'),
          ('sales:convert'),('sales:book'),('sales:delete'),('sales:assign'),('sales:import'),
          ('sales:export'),('sales:sources'),('sales:manage_bookings'),('inventory:view'),
          ('inventory:open'),('inventory:hold'),('inventory:book'),('inventory:manage'),
          ('finance:view'),('finance:invoice'),('finance:payments'),('finance:expenses'),
          ('finance:manage'),('finance:reconcile'),('finance:close_period'),('owners:view'),
          ('owners:view_extended'),('owners:edit'),('owners:verify_kyc'),('owners:reveal_pan'),
          ('owners:contracts'),('owners:manage_templates'),('owners:notify'),
          ('partners:view'),('partners:manage'),('partners:approve'),
          ('partners:commission_approve'),('partners:commission_pay'),('partners:reveal_bank')
        ) AS p(permission)
        WHERE r.is_system=true
        ON CONFLICT DO NOTHING
    """)
    op.execute("""
        INSERT INTO project_memberships (account_id,organization_id,project_id,role_id,status)
        SELECT u.account_id,u.organization_id,p.id,pr.id,u.status
        FROM users u
        JOIN roles r ON r.id=u.role_id
        JOIN projects p ON p.organization_id=u.organization_id
        JOIN project_roles pr ON pr.organization_id=p.organization_id
                             AND pr.project_id=p.id AND pr.name=r.name
        ON CONFLICT DO NOTHING
    """)

    op.add_column("refresh_tokens", sa.Column("account_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_refresh_tokens_account_id_accounts"),
        "refresh_tokens",
        "accounts",
        ["account_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(op.f("ix_refresh_tokens_account_id"), "refresh_tokens", ["account_id"])
    op.execute(
        "UPDATE refresh_tokens rt SET account_id=u.account_id FROM users u WHERE u.id=rt.user_id"
    )

    op.add_column("password_reset_tokens", sa.Column("account_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_password_reset_tokens_account_id_accounts"),
        "password_reset_tokens",
        "accounts",
        ["account_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(
        op.f("ix_password_reset_tokens_account_id"), "password_reset_tokens", ["account_id"]
    )
    op.execute(
        "UPDATE password_reset_tokens prt SET account_id=u.account_id "
        "FROM users u WHERE u.id=prt.user_id"
    )

    for table in RLS_BACKFILL_TABLES:
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")

    op.add_column(
        "invitations",
        sa.Column(
            "target_type", sa.String(length=20), server_default="organization", nullable=False
        ),
    )
    op.add_column("invitations", sa.Column("target_module_id", sa.String(length=40), nullable=True))
    op.add_column("invitations", sa.Column("target_project_id", sa.Uuid(), nullable=True))
    op.add_column("invitations", sa.Column("module_role_id", sa.Uuid(), nullable=True))
    op.add_column("invitations", sa.Column("project_role_id", sa.Uuid(), nullable=True))
    op.create_index(op.f("ix_invitations_target_module_id"), "invitations", ["target_module_id"])
    op.create_index(op.f("ix_invitations_target_project_id"), "invitations", ["target_project_id"])
    op.create_index(op.f("ix_invitations_module_role_id"), "invitations", ["module_role_id"])
    op.create_index(op.f("ix_invitations_project_role_id"), "invitations", ["project_role_id"])
    op.create_foreign_key(
        op.f("fk_invitations_target_project_id_projects"),
        "invitations",
        "projects",
        ["target_project_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        op.f("fk_invitations_module_role_id_module_roles"),
        "invitations",
        "module_roles",
        ["module_role_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        op.f("fk_invitations_project_role_id_project_roles"),
        "invitations",
        "project_roles",
        ["project_role_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.alter_column("invitations", "role_id", existing_type=sa.Uuid(), nullable=True)

    # RLS keeps the new identity and membership tables tenant-bound.
    for table in (
        "accounts",
        "organization_memberships",
        "module_roles",
        "module_role_permissions",
        "module_memberships",
        "project_roles",
        "project_role_permissions",
        "project_memberships",
    ):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")

    op.execute(
        "CREATE POLICY accounts_login ON accounts FOR SELECT USING (email = app_login_email())"
    )
    op.execute(
        "CREATE POLICY accounts_tenant ON accounts FOR ALL "
        "USING (id = app_account_id()) WITH CHECK (id = app_account_id())"
    )
    op.execute(
        "CREATE POLICY accounts_insert ON accounts FOR INSERT "
        "WITH CHECK (email = app_login_email())"
    )
    op.execute(
        "CREATE POLICY organization_memberships_tenant ON organization_memberships "
        "USING (organization_id = app_org_id()) "
        "WITH CHECK (organization_id = app_org_id())"
    )
    op.execute(
        "CREATE POLICY module_roles_tenant ON module_roles "
        "USING (organization_id = app_org_id()) "
        "WITH CHECK (organization_id = app_org_id())"
    )
    op.execute(
        "CREATE POLICY module_role_permissions_tenant ON module_role_permissions "
        "USING (EXISTS (SELECT 1 FROM module_roles r WHERE r.id=role_id))"
    )
    op.execute(
        "CREATE POLICY module_memberships_tenant ON module_memberships "
        "USING (organization_id = app_org_id()) "
        "WITH CHECK (organization_id = app_org_id())"
    )
    op.execute(
        "CREATE POLICY project_roles_tenant ON project_roles "
        "USING (organization_id = app_org_id()) "
        "WITH CHECK (organization_id = app_org_id())"
    )
    op.execute(
        "CREATE POLICY project_role_permissions_tenant ON project_role_permissions "
        "USING (EXISTS (SELECT 1 FROM project_roles r WHERE r.id=role_id))"
    )
    op.execute(
        "CREATE POLICY project_memberships_tenant ON project_memberships "
        "USING (organization_id = app_org_id()) "
        "WITH CHECK (organization_id = app_org_id())"
    )


def downgrade() -> None:
    for policy, table in (
        ("project_memberships_tenant", "project_memberships"),
        ("project_role_permissions_tenant", "project_role_permissions"),
        ("project_roles_tenant", "project_roles"),
        ("module_memberships_tenant", "module_memberships"),
        ("module_role_permissions_tenant", "module_role_permissions"),
        ("module_roles_tenant", "module_roles"),
        ("organization_memberships_tenant", "organization_memberships"),
        ("accounts_tenant", "accounts"),
        ("accounts_insert", "accounts"),
        ("accounts_login", "accounts"),
    ):
        op.execute(f"DROP POLICY {policy} ON {table}")
    op.execute("DROP FUNCTION app_account_id()")
    op.drop_constraint(
        op.f("fk_invitations_module_role_id_module_roles"), "invitations", type_="foreignkey"
    )
    op.drop_constraint(
        op.f("fk_invitations_target_project_id_projects"), "invitations", type_="foreignkey"
    )
    op.drop_constraint(
        op.f("fk_invitations_project_role_id_project_roles"), "invitations", type_="foreignkey"
    )
    op.drop_index(op.f("ix_invitations_project_role_id"), table_name="invitations")
    op.drop_index(op.f("ix_invitations_module_role_id"), table_name="invitations")
    op.drop_index(op.f("ix_invitations_target_project_id"), table_name="invitations")
    op.drop_index(op.f("ix_invitations_target_module_id"), table_name="invitations")
    op.drop_column("invitations", "project_role_id")
    op.drop_column("invitations", "module_role_id")
    op.drop_column("invitations", "target_project_id")
    op.drop_column("invitations", "target_module_id")
    op.drop_column("invitations", "target_type")
    op.drop_table("project_memberships")
    op.drop_table("project_role_permissions")
    op.drop_table("project_roles")
    op.drop_table("module_memberships")
    op.drop_table("module_role_permissions")
    op.drop_table("module_roles")
    op.drop_table("organization_memberships")
    op.drop_constraint(
        op.f("fk_password_reset_tokens_account_id_accounts"),
        "password_reset_tokens",
        type_="foreignkey",
    )
    op.drop_index(op.f("ix_password_reset_tokens_account_id"), table_name="password_reset_tokens")
    op.drop_column("password_reset_tokens", "account_id")
    op.drop_constraint(
        op.f("fk_refresh_tokens_account_id_accounts"), "refresh_tokens", type_="foreignkey"
    )
    op.drop_index(op.f("ix_refresh_tokens_account_id"), table_name="refresh_tokens")
    op.drop_column("refresh_tokens", "account_id")
    op.drop_constraint(op.f("uq_users_account_id_organization_id"), "users", type_="unique")
    op.drop_constraint(op.f("fk_users_account_id_accounts"), "users", type_="foreignkey")
    op.drop_index(op.f("ix_users_email"), table_name="users")
    op.drop_index(op.f("ix_users_account_id"), table_name="users")
    op.create_unique_constraint(op.f("uq_users_email"), "users", ["email"])
    op.drop_column("users", "account_id")
    op.drop_table("accounts")
