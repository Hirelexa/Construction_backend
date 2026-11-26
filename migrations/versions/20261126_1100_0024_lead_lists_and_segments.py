"""lead lists (static audiences) and segments (rule-based audiences)

Revision ID: 0024
Revises: 0023
Create Date: 2026-11-26 11:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("lead_lists", "lead_list_members", "lead_segments")


def upgrade() -> None:
    op.execute("""
        CREATE TABLE lead_lists (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          name citext NOT NULL,
          category varchar(20) NOT NULL,
          description varchar(500) NOT NULL DEFAULT '',
          created_by uuid,
          version integer NOT NULL DEFAULT 1,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_lead_lists PRIMARY KEY (id),
          CONSTRAINT ck_lead_lists_category CHECK (category IN
            ('event', 'database', 'project', 'partner', 'sales', 'vip', 'import', 'referral',
             'other')),
          CONSTRAINT ck_lead_lists_name CHECK (char_length(name) BETWEEN 1 AND 80),
          CONSTRAINT uq_lead_lists_project_id_name UNIQUE (project_id, name),
          CONSTRAINT uq_lead_lists_id_project UNIQUE (id, project_id, organization_id),
          CONSTRAINT fk_lead_lists_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_lists_project_id_projects
            FOREIGN KEY (project_id, organization_id)
            REFERENCES projects (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_lists_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute("CREATE INDEX ix_lead_lists_organization_id ON lead_lists (organization_id)")

    # The primary key is the duplicate rule: a lead is in a list at most once.
    op.execute("""
        CREATE TABLE lead_list_members (
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          list_id uuid NOT NULL,
          lead_id uuid NOT NULL,
          added_by uuid,
          added_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_lead_list_members PRIMARY KEY (list_id, lead_id),
          CONSTRAINT fk_lead_list_members_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_list_members_list_id_lead_lists
            FOREIGN KEY (list_id, project_id, organization_id)
            REFERENCES lead_lists (id, project_id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_list_members_lead_id_leads
            FOREIGN KEY (lead_id, project_id, organization_id)
            REFERENCES leads (id, project_id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_list_members_added_by_users
            FOREIGN KEY (added_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_lead_list_members_organization_id ON lead_list_members (organization_id)"
    )
    op.execute("CREATE INDEX ix_lead_list_members_lead_id ON lead_list_members (lead_id)")

    op.execute("""
        CREATE TABLE lead_segments (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          name citext NOT NULL,
          description varchar(500) NOT NULL DEFAULT '',
          rules jsonb NOT NULL,
          created_by uuid,
          version integer NOT NULL DEFAULT 1,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_lead_segments PRIMARY KEY (id),
          CONSTRAINT ck_lead_segments_name CHECK (char_length(name) BETWEEN 1 AND 80),
          CONSTRAINT ck_lead_segments_rules
            CHECK (jsonb_typeof(rules) = 'object' AND octet_length(rules::text) <= 8192),
          CONSTRAINT uq_lead_segments_project_id_name UNIQUE (project_id, name),
          CONSTRAINT fk_lead_segments_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_segments_project_id_projects
            FOREIGN KEY (project_id, organization_id)
            REFERENCES projects (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_segments_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute("CREATE INDEX ix_lead_segments_organization_id ON lead_segments (organization_id)")

    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} "
            "USING (organization_id = app_org_id()) "
            "WITH CHECK (organization_id = app_org_id())"
        )


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP POLICY {table}_tenant ON {table}")
        op.execute(f"DROP TABLE {table}")
