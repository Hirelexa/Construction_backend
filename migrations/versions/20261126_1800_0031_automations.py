"""automations: "when this happens to a lead, do that", and each lead handled once per event

Revision ID: 0031
Revises: 0030
Create Date: 2026-11-26 18:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("automations", "automation_runs")
TRIGGERS = (
    "'lead_created', 'no_response', 'call_attempts', 'status_changed', 'score_reached', "
    "'joined_segment', 'site_visit_scheduled', 'site_visit_upcoming', 'site_visit_completed', "
    "'site_visit_missed', 'booking_confirmed'"
)
OLD_SKIP_REASONS = "'opted_out', 'no_consent', 'no_phone', 'no_email', 'lead_unavailable'"


def upgrade() -> None:
    # One rule of a project. Created switched off; activated_at is when it was last switched on.
    op.execute(f"""
        CREATE TABLE automations (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          name citext NOT NULL,
          description varchar(500) NOT NULL DEFAULT '',
          active boolean NOT NULL DEFAULT false,
          activated_at timestamptz,
          trigger_type varchar(30) NOT NULL,
          trigger_config jsonb NOT NULL DEFAULT '{{}}'::jsonb,
          conditions jsonb,
          actions jsonb NOT NULL,
          include_existing boolean NOT NULL DEFAULT false,
          round_robin_next integer NOT NULL DEFAULT 0,
          last_run_at timestamptz,
          created_by uuid,
          version integer NOT NULL DEFAULT 1,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_automations PRIMARY KEY (id),
          CONSTRAINT ck_automations_name CHECK (char_length(name) BETWEEN 1 AND 80),
          CONSTRAINT ck_automations_description CHECK (char_length(description) <= 500),
          CONSTRAINT ck_automations_trigger_type CHECK (trigger_type IN ({TRIGGERS})),
          CONSTRAINT ck_automations_trigger_config CHECK (
            jsonb_typeof(trigger_config) = 'object'
            AND octet_length(trigger_config::text) <= 2048),
          CONSTRAINT ck_automations_conditions CHECK (conditions IS NULL OR (
            jsonb_typeof(conditions) = 'object' AND octet_length(conditions::text) <= 8192)),
          CONSTRAINT ck_automations_actions CHECK (
            jsonb_typeof(actions) = 'array' AND jsonb_array_length(actions) BETWEEN 1 AND 5
            AND octet_length(actions::text) <= 8192),
          CONSTRAINT ck_automations_activated CHECK (NOT active OR activated_at IS NOT NULL),
          CONSTRAINT ck_automations_round_robin_next CHECK (round_robin_next >= 0),
          CONSTRAINT uq_automations_project_id_name UNIQUE (project_id, name),
          CONSTRAINT uq_automations_id_project UNIQUE (id, project_id, organization_id),
          CONSTRAINT fk_automations_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_automations_project_id_projects
            FOREIGN KEY (project_id, organization_id)
            REFERENCES projects (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_automations_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute("CREATE INDEX ix_automations_organization_id ON automations (organization_id)")
    op.execute("CREATE INDEX ix_automations_active ON automations (id) WHERE active")

    # One lead handled for one trigger event: never twice, however often the runner runs.
    op.execute("""
        CREATE TABLE automation_runs (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          automation_id uuid NOT NULL,
          lead_id uuid NOT NULL,
          trigger_key varchar(160) NOT NULL,
          status varchar(10) NOT NULL,
          outcome jsonb NOT NULL DEFAULT '[]'::jsonb,
          error varchar(300),
          ran_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_automation_runs PRIMARY KEY (id),
          CONSTRAINT ck_automation_runs_status
            CHECK (status IN ('done', 'partial', 'failed', 'skipped', 'baseline')),
          CONSTRAINT ck_automation_runs_outcome CHECK (
            jsonb_typeof(outcome) = 'array' AND octet_length(outcome::text) <= 8192),
          CONSTRAINT uq_automation_runs_automation_lead_key
            UNIQUE (automation_id, lead_id, trigger_key),
          CONSTRAINT fk_automation_runs_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_automation_runs_automation_id_automations
            FOREIGN KEY (automation_id, project_id, organization_id)
            REFERENCES automations (id, project_id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_automation_runs_lead_id_leads
            FOREIGN KEY (lead_id, project_id, organization_id)
            REFERENCES leads (id, project_id, organization_id) ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX ix_automation_runs_organization_id ON automation_runs (organization_id)"
    )
    op.execute(
        "CREATE INDEX ix_automation_runs_history ON automation_runs "
        "(automation_id, ran_at DESC, id DESC) WHERE status <> 'baseline'"
    )
    op.execute("CREATE INDEX ix_automation_runs_lead_id ON automation_runs (lead_id)")

    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} "
            "USING (organization_id = app_org_id()) "
            "WITH CHECK (organization_id = app_org_id())"
        )

    # Messages an automation queued point at it (outreach reserved the column in 0030); deleting
    # the automation keeps them. "Stop messages" marks a queued one skipped with reason cancelled.
    op.execute(
        "ALTER TABLE outreach_messages ADD CONSTRAINT fk_outreach_messages_automation_id_automations "
        "FOREIGN KEY (automation_id) REFERENCES automations (id) ON DELETE SET NULL"
    )
    op.execute(
        "CREATE INDEX ix_outreach_messages_automation_id ON outreach_messages (automation_id) "
        "WHERE automation_id IS NOT NULL"
    )
    op.execute("ALTER TABLE outreach_messages DROP CONSTRAINT ck_outreach_messages_skip_reason")
    op.execute(
        "ALTER TABLE outreach_messages ADD CONSTRAINT ck_outreach_messages_skip_reason "
        f"CHECK (skip_reason IS NULL OR skip_reason IN ({OLD_SKIP_REASONS}, 'cancelled'))"
    )

    # "The status changed to ...": recent status changes, without scanning every activity.
    op.execute(
        "CREATE INDEX ix_lead_activities_status_changes ON lead_activities (created_at) "
        "WHERE type = 'status_change'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX ix_lead_activities_status_changes")
    op.execute(
        "UPDATE outreach_messages SET skip_reason = 'lead_unavailable' "
        "WHERE skip_reason = 'cancelled'"
    )
    op.execute("ALTER TABLE outreach_messages DROP CONSTRAINT ck_outreach_messages_skip_reason")
    op.execute(
        "ALTER TABLE outreach_messages ADD CONSTRAINT ck_outreach_messages_skip_reason "
        f"CHECK (skip_reason IS NULL OR skip_reason IN ({OLD_SKIP_REASONS}))"
    )
    op.execute("DROP INDEX ix_outreach_messages_automation_id")
    op.execute(
        "ALTER TABLE outreach_messages DROP CONSTRAINT fk_outreach_messages_automation_id_automations"
    )
    for table in reversed(TABLES):
        op.execute(f"DROP POLICY {table}_tenant ON {table}")
        op.execute(f"DROP TABLE {table}")
