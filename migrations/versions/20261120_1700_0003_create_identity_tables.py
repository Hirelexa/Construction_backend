"""create identity tables (organizations, roles, users, audit log) with row level security

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-20 17:00:00

Design reference: schema/auth.sql and docs/AUTH_REQUIREMENTS.md sections 6 to 8.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT_TABLES = ("organizations", "roles", "users", "audit_log")


def _id() -> sa.Column:  # type: ignore[type-arg]
    return sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False)


def _timestamps() -> list[sa.Column]:  # type: ignore[type-arg]
    return [
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
    ]


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS citext")

    op.create_table(
        "organizations",
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("slug", sa.String(length=80), nullable=False),
        sa.Column("status", sa.String(length=20), server_default="active", nullable=False),
        _id(),
        *_timestamps(),
        sa.CheckConstraint("status in ('active', 'suspended')", name=op.f("ck_organizations_status")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_organizations")),
        sa.UniqueConstraint("slug", name=op.f("uq_organizations_slug")),
    )
    op.create_table(
        "roles",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("description", sa.String(length=300), server_default="", nullable=False),
        sa.Column("is_system", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        _id(),
        *_timestamps(),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_roles_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_roles")),
        sa.UniqueConstraint("organization_id", "name", name=op.f("uq_roles_organization_id")),
    )
    op.create_table(
        "role_permissions",
        sa.Column("role_id", sa.Uuid(), nullable=False),
        sa.Column("permission", sa.String(length=80), nullable=False),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["roles.id"],
            name=op.f("fk_role_permissions_role_id_roles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("role_id", "permission", name=op.f("pk_role_permissions")),
    )
    op.create_table(
        "users",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("role_id", sa.Uuid(), nullable=False),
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
        _id(),
        *_timestamps(),
        sa.CheckConstraint("status in ('active', 'suspended')", name=op.f("ck_users_status")),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_users_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["role_id"], ["roles.id"], name=op.f("fk_users_role_id_roles"), ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
        sa.UniqueConstraint("email", name=op.f("uq_users_email")),
    )
    op.create_index(op.f("ix_users_organization_id"), "users", ["organization_id"])
    op.create_index(op.f("ix_users_role_id"), "users", ["role_id"])
    op.create_table(
        "audit_log",
        sa.Column("organization_id", sa.Uuid(), nullable=True),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column("actor_label", sa.String(length=150), nullable=False),
        sa.Column("category", sa.String(length=20), nullable=False),
        sa.Column("action", sa.String(length=80), nullable=False),
        sa.Column("target_type", sa.String(length=40), nullable=True),
        sa.Column("target_id", sa.Uuid(), nullable=True),
        sa.Column("detail", sa.String(length=500), server_default="", nullable=False),
        sa.Column("ip", sa.String(length=45), nullable=True),
        sa.Column("request_id", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        _id(),
        sa.CheckConstraint(
            "category in ('Roles', 'Users', 'Security')", name=op.f("ck_audit_log_category")
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"], ["users.id"], name=op.f("fk_audit_log_actor_id_users"), ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_audit_log_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_log")),
    )
    op.create_index(
        "ix_audit_log_org_created",
        "audit_log",
        ["organization_id", sa.literal_column("created_at DESC")],
    )

    # --- Append-only audit log, enforced by the database and not by convention.
    op.execute(
        """
        CREATE FUNCTION audit_log_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          RAISE EXCEPTION 'audit_log is append-only';
        END;
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER audit_log_no_update_delete BEFORE UPDATE OR DELETE ON audit_log "
        "FOR EACH ROW EXECUTE FUNCTION audit_log_immutable()"
    )
    op.execute(
        "CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON audit_log "
        "FOR EACH STATEMENT EXECUTE FUNCTION audit_log_immutable()"
    )

    # --- Row level security. The request sets `app.org_id` for its transaction (see app/db/tenancy.py);
    # if a query forgets its organization filter, the database still refuses another tenant's rows.
    # NULLIF guards the empty string a custom setting reports after its transaction has ended.
    op.execute(
        "CREATE FUNCTION app_org_id() RETURNS uuid LANGUAGE sql STABLE AS "
        "$$ SELECT NULLIF(current_setting('app.org_id', true), '')::uuid $$"
    )
    op.execute(
        "CREATE FUNCTION app_login_email() RETURNS citext LANGUAGE sql STABLE AS "
        "$$ SELECT NULLIF(current_setting('app.login_email', true), '')::citext $$"
    )
    for table in (*TENANT_TABLES, "role_permissions"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")

    op.execute("CREATE POLICY organizations_tenant ON organizations USING (id = app_org_id())")
    op.execute("CREATE POLICY roles_tenant ON roles USING (organization_id = app_org_id())")
    op.execute("CREATE POLICY users_tenant ON users USING (organization_id = app_org_id())")
    # Login is anonymous, so it cannot know the organization yet. It may read exactly the one row
    # whose email it is logging in, and nothing else.
    op.execute(
        "CREATE POLICY users_login_lookup ON users FOR SELECT USING (email = app_login_email())"
    )
    # A role's permissions are visible exactly when the role is (roles has its own policy).
    op.execute(
        "CREATE POLICY role_permissions_tenant ON role_permissions "
        "USING (EXISTS (SELECT 1 FROM roles r WHERE r.id = role_id))"
    )
    # Audit rows: read only your own organization's; write your own, or an organization-less
    # security event (for example a login attempt for an email that does not exist).
    op.execute(
        "CREATE POLICY audit_log_select ON audit_log FOR SELECT USING (organization_id = app_org_id())"
    )
    op.execute(
        "CREATE POLICY audit_log_insert ON audit_log FOR INSERT "
        "WITH CHECK (organization_id IS NULL OR organization_id = app_org_id())"
    )


def downgrade() -> None:
    for policy, table in (
        ("audit_log_insert", "audit_log"),
        ("audit_log_select", "audit_log"),
        ("role_permissions_tenant", "role_permissions"),
        ("users_login_lookup", "users"),
        ("users_tenant", "users"),
        ("roles_tenant", "roles"),
        ("organizations_tenant", "organizations"),
    ):
        op.execute(f"DROP POLICY {policy} ON {table}")
    op.execute("DROP FUNCTION app_login_email()")
    op.execute("DROP FUNCTION app_org_id()")
    op.execute("DROP TRIGGER audit_log_no_truncate ON audit_log")
    op.execute("DROP TRIGGER audit_log_no_update_delete ON audit_log")
    op.execute("DROP FUNCTION audit_log_immutable()")
    op.drop_index("ix_audit_log_org_created", table_name="audit_log")
    op.drop_table("audit_log")
    op.drop_index(op.f("ix_users_role_id"), table_name="users")
    op.drop_index(op.f("ix_users_organization_id"), table_name="users")
    op.drop_table("users")
    op.drop_table("role_permissions")
    op.drop_table("roles")
    op.drop_table("organizations")
    # The citext extension is deliberately left installed: it is shared database infrastructure,
    # and dropping it would also invalidate the type cached by open connections.
