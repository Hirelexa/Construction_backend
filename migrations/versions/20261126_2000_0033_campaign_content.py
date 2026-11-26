"""campaign content library, tracked link clicks, the AI call result trigger

Revision ID: 0033
Revises: 0032
Create Date: 2026-11-26 20:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0033"
down_revision: str | None = "0032"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("campaign_assets", "outreach_clicks")
OLD_TRIGGERS = (
    "'lead_created', 'no_response', 'call_attempts', 'status_changed', 'score_reached', "
    "'joined_segment', 'site_visit_scheduled', 'site_visit_upcoming', 'site_visit_completed', "
    "'site_visit_missed', 'booking_confirmed'"
)


def upgrade() -> None:
    # The project's content library: a file (PDF, PNG, JPEG, scanned before use) or a link.
    op.execute("""
        CREATE TABLE campaign_assets (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          name citext NOT NULL,
          kind varchar(12) NOT NULL,
          url varchar(500),
          storage_key varchar(80),
          file_name varchar(255),
          content_type varchar(60),
          size_bytes integer,
          sha256 varchar(64),
          scan_status varchar(10) NOT NULL DEFAULT 'clean',
          archived boolean NOT NULL DEFAULT false,
          created_by uuid,
          version integer NOT NULL DEFAULT 1,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_campaign_assets PRIMARY KEY (id),
          CONSTRAINT ck_campaign_assets_name CHECK (char_length(name) BETWEEN 1 AND 120),
          CONSTRAINT ck_campaign_assets_kind CHECK (kind IN
            ('brochure', 'floor_plan', 'image', 'price_list', 'video', 'other')),
          CONSTRAINT ck_campaign_assets_scan_status
            CHECK (scan_status IN ('pending', 'clean', 'infected')),
          CONSTRAINT ck_campaign_assets_file_or_link CHECK ((url IS NULL) <> (storage_key IS NULL)),
          CONSTRAINT ck_campaign_assets_url
            CHECK (url IS NULL OR (char_length(url) <= 500 AND url ~ '^https?://')),
          CONSTRAINT ck_campaign_assets_size CHECK (size_bytes IS NULL OR size_bytes > 0),
          CONSTRAINT uq_campaign_assets_project_id_name UNIQUE (project_id, name),
          CONSTRAINT uq_campaign_assets_id_project UNIQUE (id, project_id, organization_id),
          CONSTRAINT fk_campaign_assets_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_campaign_assets_project_id_projects
            FOREIGN KEY (project_id, organization_id)
            REFERENCES projects (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_campaign_assets_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_campaign_assets_organization_id ON campaign_assets (organization_id)"
    )
    op.execute(
        "CREATE INDEX ix_campaign_assets_pending ON campaign_assets (created_at) "
        "WHERE scan_status = 'pending'"
    )

    # The first open of a tracked link per message and asset.
    op.execute("""
        CREATE TABLE outreach_clicks (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          message_id uuid NOT NULL,
          asset_id uuid NOT NULL,
          lead_id uuid NOT NULL,
          campaign_id uuid,
          automation_id uuid,
          clicked_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_outreach_clicks PRIMARY KEY (id),
          CONSTRAINT uq_outreach_clicks_message_id_asset_id UNIQUE (message_id, asset_id),
          CONSTRAINT fk_outreach_clicks_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_outreach_clicks_message_id_outreach_messages
            FOREIGN KEY (message_id) REFERENCES outreach_messages (id) ON DELETE CASCADE,
          CONSTRAINT fk_outreach_clicks_asset_id_campaign_assets
            FOREIGN KEY (asset_id, project_id, organization_id)
            REFERENCES campaign_assets (id, project_id, organization_id) ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX ix_outreach_clicks_organization_id ON outreach_clicks (organization_id)"
    )
    op.execute("CREATE INDEX ix_outreach_clicks_campaign_id ON outreach_clicks (campaign_id)")
    op.execute("CREATE INDEX ix_outreach_clicks_lead_id ON outreach_clicks (lead_id)")

    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} "
            "USING (organization_id = app_org_id()) "
            "WITH CHECK (organization_id = app_org_id())"
        )

    op.execute("""
        ALTER TABLE message_templates
          ADD COLUMN asset_ids uuid[] NOT NULL DEFAULT '{}'::uuid[],
          ADD CONSTRAINT ck_message_templates_asset_ids CHECK (cardinality(asset_ids) <= 3)
    """)

    op.execute("ALTER TABLE automations DROP CONSTRAINT ck_automations_trigger_type")
    op.execute(
        "ALTER TABLE automations ADD CONSTRAINT ck_automations_trigger_type "
        f"CHECK (trigger_type IN ({OLD_TRIGGERS}, 'ai_call_completed'))"
    )


def downgrade() -> None:
    op.execute("DELETE FROM automations WHERE trigger_type = 'ai_call_completed'")
    op.execute("ALTER TABLE automations DROP CONSTRAINT ck_automations_trigger_type")
    op.execute(
        "ALTER TABLE automations ADD CONSTRAINT ck_automations_trigger_type "
        f"CHECK (trigger_type IN ({OLD_TRIGGERS}))"
    )
    op.execute("""
        ALTER TABLE message_templates
          DROP CONSTRAINT ck_message_templates_asset_ids,
          DROP COLUMN asset_ids
    """)
    for table in reversed(TABLES):
        op.execute(f"DROP POLICY {table}_tenant ON {table}")
        op.execute(f"DROP TABLE {table}")
