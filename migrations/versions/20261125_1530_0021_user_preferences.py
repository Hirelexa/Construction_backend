"""user preferences: one small settings document per person

Revision ID: 0021
Revises: 0020
Create Date: 2026-11-25 15:30:00

The colour theme, the sidebar, list columns and saved filter tabs were kept in each browser. One row
per person now keeps them, so they follow the person to any device. ``data`` is a JSON object of at
most 64 KB. Row level security follows schema/auth.sql: a session sees only its organization's rows.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE user_preferences (
          user_id uuid NOT NULL,
          organization_id uuid NOT NULL,
          data jsonb NOT NULL DEFAULT '{}'::jsonb,
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_user_preferences PRIMARY KEY (user_id),
          CONSTRAINT ck_user_preferences_data_is_object CHECK (jsonb_typeof(data) = 'object'),
          CONSTRAINT ck_user_preferences_data_size CHECK (octet_length(data::text) <= 65536),
          CONSTRAINT fk_user_preferences_user_id_users
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
          CONSTRAINT fk_user_preferences_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE
        )""")
    op.execute("ALTER TABLE user_preferences ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE user_preferences FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY user_preferences_tenant ON user_preferences "
        "USING (organization_id = app_org_id())"
    )


def downgrade() -> None:
    op.execute("DROP POLICY user_preferences_tenant ON user_preferences")
    op.execute("DROP TABLE user_preferences")
