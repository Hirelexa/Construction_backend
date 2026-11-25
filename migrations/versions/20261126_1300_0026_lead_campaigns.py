"""lead campaigns: planned and tracked (nothing is sent from the app)

Revision ID: 0026
Revises: 0025
Create Date: 2026-11-26 13:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("lead_campaigns", "lead_campaign_audiences", "lead_campaign_members")
CHANNELS = (
    "'whatsapp', 'email', 'sms', 'ai_calling', 'phone_call', 'site_visit_event', 'google_ads', "
    "'meta_ads', 'property_portals', 'website', 'exhibition', 'print', 'other'"
)


def upgrade() -> None:
    # Campaign audiences point at a segment of the same project, like they do at a list.
    op.execute(
        "ALTER TABLE lead_segments ADD CONSTRAINT uq_lead_segments_id_project "
        "UNIQUE (id, project_id, organization_id)"
    )
    op.execute(f"""
        CREATE TABLE lead_campaigns (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          name citext NOT NULL,
          kind varchar(12) NOT NULL,
          status varchar(12) NOT NULL DEFAULT 'draft',
          objective varchar(300) NOT NULL DEFAULT '',
          channels varchar(20)[] NOT NULL,
          owner_id uuid,
          budget numeric(14, 2),
          start_date date,
          end_date date,
          message text NOT NULL DEFAULT '',
          tracking_name varchar(200),
          tracking_key varchar(200) GENERATED ALWAYS AS
            (lower(regexp_replace(btrim(tracking_name), '\\s+', ' ', 'g'))) STORED,
          skip_converted boolean NOT NULL DEFAULT true,
          skip_lost boolean NOT NULL DEFAULT true,
          sent integer,
          delivered integer,
          responded integer,
          actual_spend numeric(14, 2),
          started_at timestamptz,
          completed_at timestamptz,
          created_by uuid,
          version integer NOT NULL DEFAULT 1,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_lead_campaigns PRIMARY KEY (id),
          CONSTRAINT ck_lead_campaigns_name CHECK (char_length(name) BETWEEN 1 AND 120),
          CONSTRAINT ck_lead_campaigns_kind CHECK (kind IN ('engagement', 'acquisition')),
          CONSTRAINT ck_lead_campaigns_status
            CHECK (status IN ('draft', 'scheduled', 'running', 'completed', 'cancelled')),
          CONSTRAINT ck_lead_campaigns_channels CHECK (
            cardinality(channels) BETWEEN 1 AND 6
            AND channels <@ ARRAY[{CHANNELS}]::varchar(20)[]),
          CONSTRAINT ck_lead_campaigns_budget
            CHECK (budget IS NULL OR (budget > 0 AND budget <= 10000000000)),
          CONSTRAINT ck_lead_campaigns_actual_spend
            CHECK (actual_spend IS NULL OR (actual_spend >= 0 AND actual_spend <= 10000000000)),
          CONSTRAINT ck_lead_campaigns_dates
            CHECK (start_date IS NULL OR end_date IS NULL OR end_date >= start_date),
          CONSTRAINT ck_lead_campaigns_message CHECK (char_length(message) <= 4000),
          CONSTRAINT ck_lead_campaigns_recorded CHECK (
            (sent IS NULL OR sent >= 0) AND (delivered IS NULL OR delivered >= 0)
            AND (responded IS NULL OR responded >= 0)),
          CONSTRAINT uq_lead_campaigns_project_id_name UNIQUE (project_id, name),
          CONSTRAINT uq_lead_campaigns_id_project UNIQUE (id, project_id, organization_id),
          CONSTRAINT fk_lead_campaigns_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_campaigns_project_id_projects
            FOREIGN KEY (project_id, organization_id)
            REFERENCES projects (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_campaigns_owner_id_users
            FOREIGN KEY (owner_id) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_lead_campaigns_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute("CREATE INDEX ix_lead_campaigns_organization_id ON lead_campaigns (organization_id)")
    op.execute(
        "CREATE INDEX ix_lead_campaigns_project_created "
        "ON lead_campaigns (project_id, created_at DESC)"
    )

    # Which lists and segments make up an engagement campaign's audience, and which are left out.
    op.execute("""
        CREATE TABLE lead_campaign_audiences (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          campaign_id uuid NOT NULL,
          list_id uuid,
          segment_id uuid,
          include boolean NOT NULL,
          CONSTRAINT pk_lead_campaign_audiences PRIMARY KEY (id),
          CONSTRAINT ck_lead_campaign_audiences_one_source
            CHECK (num_nonnulls(list_id, segment_id) = 1),
          CONSTRAINT fk_lead_campaign_audiences_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_campaign_audiences_campaign_id_lead_campaigns
            FOREIGN KEY (campaign_id, project_id, organization_id)
            REFERENCES lead_campaigns (id, project_id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_campaign_audiences_list_id_lead_lists
            FOREIGN KEY (list_id, project_id, organization_id)
            REFERENCES lead_lists (id, project_id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_campaign_audiences_segment_id_lead_segments
            FOREIGN KEY (segment_id, project_id, organization_id)
            REFERENCES lead_segments (id, project_id, organization_id) ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX ix_lead_campaign_audiences_organization_id "
        "ON lead_campaign_audiences (organization_id)"
    )
    # A source appears once per campaign: included or excluded, never both, never twice.
    op.execute(
        "CREATE UNIQUE INDEX uq_lead_campaign_audiences_list ON lead_campaign_audiences "
        "(campaign_id, list_id) WHERE list_id IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_lead_campaign_audiences_segment ON lead_campaign_audiences "
        "(campaign_id, segment_id) WHERE segment_id IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX ix_lead_campaign_audiences_list_id ON lead_campaign_audiences (list_id) "
        "WHERE list_id IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX ix_lead_campaign_audiences_segment_id ON lead_campaign_audiences "
        "(segment_id) WHERE segment_id IS NOT NULL"
    )

    # The people a campaign reached, fixed when it started, with where each lead stood then.
    op.execute("""
        CREATE TABLE lead_campaign_members (
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          campaign_id uuid NOT NULL,
          lead_id uuid NOT NULL,
          status_at_start varchar(30) NOT NULL,
          qualified_at_start boolean NOT NULL,
          site_visits_at_start integer NOT NULL,
          added_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_lead_campaign_members PRIMARY KEY (campaign_id, lead_id),
          CONSTRAINT fk_lead_campaign_members_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_campaign_members_campaign_id_lead_campaigns
            FOREIGN KEY (campaign_id, project_id, organization_id)
            REFERENCES lead_campaigns (id, project_id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_campaign_members_lead_id_leads
            FOREIGN KEY (lead_id, project_id, organization_id)
            REFERENCES leads (id, project_id, organization_id) ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX ix_lead_campaign_members_organization_id "
        "ON lead_campaign_members (organization_id)"
    )
    op.execute("CREATE INDEX ix_lead_campaign_members_lead_id ON lead_campaign_members (lead_id)")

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
    op.execute("ALTER TABLE lead_segments DROP CONSTRAINT uq_lead_segments_id_project")
