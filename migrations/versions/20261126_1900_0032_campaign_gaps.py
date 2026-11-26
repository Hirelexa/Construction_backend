"""campaign gaps: planned sends, sending settings, template approval, booked and recently
contacted skips, recurring campaigns and the site visit behind an automation's message

Revision ID: 0032
Revises: 0031
Create Date: 2026-11-26 19:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0032"
down_revision: str | None = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("outreach_settings", "outreach_scheduled_sends")
SKIP_REASONS = (
    "'opted_out', 'no_consent', 'no_phone', 'no_email', 'lead_unavailable', 'cancelled'"
)


def upgrade() -> None:
    # Per project: whether templates need a second person's approval, and what one message or
    # call costs (for the estimate shown before a campaign starts). No row: no approval, no costs.
    op.execute("""
        CREATE TABLE outreach_settings (
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          approval_required boolean NOT NULL DEFAULT false,
          cost_whatsapp numeric(10, 2),
          cost_sms numeric(10, 2),
          cost_email numeric(10, 2),
          cost_call numeric(10, 2),
          version integer NOT NULL DEFAULT 1,
          updated_by uuid,
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_outreach_settings PRIMARY KEY (project_id),
          CONSTRAINT ck_outreach_settings_costs CHECK (
            (cost_whatsapp IS NULL OR cost_whatsapp >= 0)
            AND (cost_sms IS NULL OR cost_sms >= 0)
            AND (cost_email IS NULL OR cost_email >= 0)
            AND (cost_call IS NULL OR cost_call >= 0)),
          CONSTRAINT fk_outreach_settings_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_outreach_settings_project_id_projects
            FOREIGN KEY (project_id, organization_id)
            REFERENCES projects (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_outreach_settings_updated_by_users
            FOREIGN KEY (updated_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_outreach_settings_organization_id ON outreach_settings (organization_id)"
    )

    # A send planned for later on a campaign: the run-campaigns job queues it when it is due.
    op.execute("""
        CREATE TABLE outreach_scheduled_sends (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          campaign_id uuid NOT NULL,
          channel varchar(10) NOT NULL,
          template_id uuid,
          send_at timestamptz NOT NULL,
          status varchar(10) NOT NULL DEFAULT 'planned',
          result varchar(300) NOT NULL DEFAULT '',
          created_by uuid,
          created_at timestamptz NOT NULL DEFAULT now(),
          done_at timestamptz,
          CONSTRAINT pk_outreach_scheduled_sends PRIMARY KEY (id),
          CONSTRAINT ck_outreach_scheduled_sends_channel
            CHECK (channel IN ('whatsapp', 'sms', 'email', 'call')),
          CONSTRAINT ck_outreach_scheduled_sends_status
            CHECK (status IN ('planned', 'done', 'failed', 'cancelled')),
          CONSTRAINT ck_outreach_scheduled_sends_template
            CHECK ((channel = 'call') = (template_id IS NULL)),
          CONSTRAINT ck_outreach_scheduled_sends_result CHECK (char_length(result) <= 300),
          CONSTRAINT fk_outreach_scheduled_sends_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_outreach_scheduled_sends_campaign_id_lead_campaigns
            FOREIGN KEY (campaign_id, project_id, organization_id)
            REFERENCES lead_campaigns (id, project_id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_outreach_scheduled_sends_template_id_message_templates
            FOREIGN KEY (template_id, project_id, organization_id)
            REFERENCES message_templates (id, project_id, organization_id),
          CONSTRAINT fk_outreach_scheduled_sends_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_outreach_scheduled_sends_organization_id "
        "ON outreach_scheduled_sends (organization_id)"
    )
    op.execute(
        "CREATE INDEX ix_outreach_scheduled_sends_campaign_id "
        "ON outreach_scheduled_sends (campaign_id)"
    )
    op.execute(
        "CREATE INDEX ix_outreach_scheduled_sends_due ON outreach_scheduled_sends (send_at) "
        "WHERE status = 'planned'"
    )

    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} "
            "USING (organization_id = app_org_id()) "
            "WITH CHECK (organization_id = app_org_id())"
        )

    # Template approval (maker-checker). Existing templates stay usable: approved.
    op.execute("""
        ALTER TABLE message_templates
          ADD COLUMN approval varchar(10) NOT NULL DEFAULT 'approved',
          ADD COLUMN approval_note varchar(300) NOT NULL DEFAULT '',
          ADD COLUMN approved_by uuid,
          ADD COLUMN approved_at timestamptz,
          ADD COLUMN changed_by uuid,
          ADD CONSTRAINT ck_message_templates_approval
            CHECK (approval IN ('pending', 'approved', 'rejected')),
          ADD CONSTRAINT ck_message_templates_approval_note CHECK (char_length(approval_note) <= 300),
          ADD CONSTRAINT fk_message_templates_approved_by_users
            FOREIGN KEY (approved_by) REFERENCES users (id) ON DELETE SET NULL,
          ADD CONSTRAINT fk_message_templates_changed_by_users
            FOREIGN KEY (changed_by) REFERENCES users (id) ON DELETE SET NULL
        """)

    # Two more reasons a campaign message is skipped: the lead is a customer (booked), or it got
    # a message from another campaign or automation within the campaign's quiet days.
    op.execute("ALTER TABLE outreach_messages DROP CONSTRAINT ck_outreach_messages_skip_reason")
    op.execute(
        "ALTER TABLE outreach_messages ADD CONSTRAINT ck_outreach_messages_skip_reason "
        f"CHECK (skip_reason IS NULL OR skip_reason IN ({SKIP_REASONS}, "
        "'customer', 'recently_contacted'))"
    )
    # The site visit an automation's message is about (its trigger); read through a thin view
    # when the message goes out, so a moved visit shows its new time. A soft reference: site
    # visits are never deleted (they are cancelled), and the visit belongs to the sales module.
    op.execute("ALTER TABLE outreach_messages ADD COLUMN site_visit_id uuid")

    # Campaign audience settings and recurrence.
    op.execute("""
        ALTER TABLE lead_campaigns
          ADD COLUMN skip_booked boolean NOT NULL DEFAULT true,
          ADD COLUMN skip_contacted_days smallint,
          ADD COLUMN repeat_every_days smallint,
          ADD COLUMN repeat_until date,
          ADD COLUMN series_id uuid,
          ADD CONSTRAINT ck_lead_campaigns_skip_contacted_days
            CHECK (skip_contacted_days IS NULL OR skip_contacted_days BETWEEN 1 AND 30),
          ADD CONSTRAINT ck_lead_campaigns_repeat
            CHECK ((repeat_every_days IS NULL OR repeat_every_days BETWEEN 1 AND 90)
                   AND (repeat_until IS NULL OR repeat_every_days IS NOT NULL))
        """)
    op.execute(
        "CREATE INDEX ix_lead_campaigns_series_id ON lead_campaigns (series_id) "
        "WHERE series_id IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX ix_lead_campaigns_series_id")
    op.execute("""
        ALTER TABLE lead_campaigns
          DROP CONSTRAINT ck_lead_campaigns_repeat,
          DROP CONSTRAINT ck_lead_campaigns_skip_contacted_days,
          DROP COLUMN series_id,
          DROP COLUMN repeat_until,
          DROP COLUMN repeat_every_days,
          DROP COLUMN skip_contacted_days,
          DROP COLUMN skip_booked
        """)
    op.execute("ALTER TABLE outreach_messages DROP COLUMN site_visit_id")
    op.execute(
        "UPDATE outreach_messages SET skip_reason = 'lead_unavailable' "
        "WHERE skip_reason IN ('customer', 'recently_contacted')"
    )
    op.execute("ALTER TABLE outreach_messages DROP CONSTRAINT ck_outreach_messages_skip_reason")
    op.execute(
        "ALTER TABLE outreach_messages ADD CONSTRAINT ck_outreach_messages_skip_reason "
        f"CHECK (skip_reason IS NULL OR skip_reason IN ({SKIP_REASONS}))"
    )
    op.execute("""
        ALTER TABLE message_templates
          DROP CONSTRAINT fk_message_templates_changed_by_users,
          DROP CONSTRAINT fk_message_templates_approved_by_users,
          DROP CONSTRAINT ck_message_templates_approval_note,
          DROP CONSTRAINT ck_message_templates_approval,
          DROP COLUMN changed_by,
          DROP COLUMN approved_at,
          DROP COLUMN approved_by,
          DROP COLUMN approval_note,
          DROP COLUMN approval
        """)
    for table in reversed(TABLES):
        op.execute(f"DROP POLICY {table}_tenant ON {table}")
        op.execute(f"DROP TABLE {table}")
