"""notifications: what each person is told about, with read and cleared state

Revision ID: 0019
Revises: 0018
Create Date: 2026-11-24 12:00:00

One row per recipient and event. ``read_at`` and ``cleared_at`` are set, never unset, and a cleared
row stays for the audit trail until the daily purge removes rows older than 90 days. A row without
a project is organization-wide. ``dedupe_key`` lets a reminder be written once: the unique index
is on (user_id, dedupe_key), and NULL keys are distinct, so rows without a key are never blocked.
Row level security follows schema/auth.sql: a session sees only its organization's rows.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE notifications (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          user_id uuid NOT NULL,
          project_id uuid,
          kind varchar(40) NOT NULL,
          title varchar(160) NOT NULL,
          body varchar(300),
          link varchar(200),
          dedupe_key varchar(120),
          created_at timestamptz NOT NULL DEFAULT now(),
          read_at timestamptz,
          cleared_at timestamptz,
          CONSTRAINT pk_notifications PRIMARY KEY (id),
          CONSTRAINT ck_notifications_link
            CHECK (link IS NULL OR (link LIKE '/%' AND link NOT LIKE '//%')),
          CONSTRAINT uq_notifications_user_id_dedupe_key UNIQUE (user_id, dedupe_key),
          CONSTRAINT fk_notifications_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_notifications_user_id_users
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
          CONSTRAINT fk_notifications_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX ix_notifications_user_created ON notifications "
        "(user_id, created_at DESC, id DESC)"
    )
    op.execute("ALTER TABLE notifications ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE notifications FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY notifications_tenant ON notifications "
        "USING (organization_id = app_org_id())"
    )


def downgrade() -> None:
    op.execute("DROP POLICY notifications_tenant ON notifications")
    op.execute("DROP TABLE notifications")
