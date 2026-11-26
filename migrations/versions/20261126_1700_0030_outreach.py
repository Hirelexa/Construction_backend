"""outreach: consent per channel, message templates, and the messages campaigns send

Revision ID: 0030
Revises: 0029
Create Date: 2026-11-26 17:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("message_templates", "lead_consents", "outreach_messages")
CHANNELS = "'whatsapp', 'sms', 'email', 'call'"


def upgrade() -> None:
    # A message template: archived, never deleted, so messages keep pointing at it.
    op.execute("""
        CREATE TABLE message_templates (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          name citext NOT NULL,
          channel varchar(10) NOT NULL,
          subject varchar(200),
          body text NOT NULL,
          provider_template_id varchar(200),
          archived boolean NOT NULL DEFAULT false,
          created_by uuid,
          version integer NOT NULL DEFAULT 1,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_message_templates PRIMARY KEY (id),
          CONSTRAINT ck_message_templates_name CHECK (char_length(name) BETWEEN 1 AND 80),
          CONSTRAINT ck_message_templates_channel CHECK (channel IN ('whatsapp', 'sms', 'email')),
          CONSTRAINT ck_message_templates_subject CHECK (
            (channel = 'email') = (subject IS NOT NULL)
            AND (subject IS NULL OR char_length(subject) BETWEEN 1 AND 200)),
          CONSTRAINT ck_message_templates_body CHECK (char_length(body) BETWEEN 1 AND 4000),
          CONSTRAINT ck_message_templates_provider_template
            CHECK (provider_template_id IS NULL OR channel = 'whatsapp'),
          CONSTRAINT uq_message_templates_project_id_name UNIQUE (project_id, name),
          CONSTRAINT uq_message_templates_id_project UNIQUE (id, project_id, organization_id),
          CONSTRAINT fk_message_templates_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_message_templates_project_id_projects
            FOREIGN KEY (project_id, organization_id)
            REFERENCES projects (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_message_templates_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_message_templates_organization_id ON message_templates (organization_id)"
    )

    # Consent per lead and channel. No row: nobody asked yet.
    op.execute(f"""
        CREATE TABLE lead_consents (
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          lead_id uuid NOT NULL,
          channel varchar(10) NOT NULL,
          status varchar(10) NOT NULL,
          source varchar(20) NOT NULL,
          note varchar(300) NOT NULL DEFAULT '',
          changed_by uuid,
          changed_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_lead_consents PRIMARY KEY (lead_id, channel),
          CONSTRAINT ck_lead_consents_channel CHECK (channel IN ({CHANNELS})),
          CONSTRAINT ck_lead_consents_status CHECK (status IN ('opted_in', 'opted_out')),
          CONSTRAINT ck_lead_consents_source
            CHECK (source IN ('manual', 'form', 'import', 'reply', 'unsubscribe_link')),
          CONSTRAINT ck_lead_consents_note CHECK (char_length(note) <= 300),
          CONSTRAINT fk_lead_consents_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_consents_lead_id_leads
            FOREIGN KEY (lead_id, project_id, organization_id)
            REFERENCES leads (id, project_id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_consents_changed_by_users
            FOREIGN KEY (changed_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute("CREATE INDEX ix_lead_consents_organization_id ON lead_consents (organization_id)")

    # One message to one lead on one channel: queued, sent, delivered, failed, or skipped (why).
    op.execute(f"""
        CREATE TABLE outreach_messages (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          campaign_id uuid,
          automation_id uuid,
          lead_id uuid NOT NULL,
          channel varchar(10) NOT NULL,
          template_id uuid,
          to_address varchar(320),
          subject varchar(200),
          body text,
          status varchar(10) NOT NULL DEFAULT 'queued',
          skip_reason varchar(20),
          provider varchar(20),
          provider_message_id varchar(200),
          error varchar(300),
          attempts smallint NOT NULL DEFAULT 0,
          queued_by uuid,
          queued_at timestamptz NOT NULL DEFAULT now(),
          next_attempt_at timestamptz NOT NULL DEFAULT now(),
          sent_at timestamptz,
          delivered_at timestamptz,
          CONSTRAINT pk_outreach_messages PRIMARY KEY (id),
          CONSTRAINT ck_outreach_messages_channel CHECK (channel IN ({CHANNELS})),
          CONSTRAINT ck_outreach_messages_status
            CHECK (status IN ('queued', 'sent', 'delivered', 'failed', 'skipped')),
          CONSTRAINT ck_outreach_messages_skip_reason CHECK (skip_reason IS NULL OR skip_reason IN
            ('opted_out', 'no_consent', 'no_phone', 'no_email', 'lead_unavailable')),
          CONSTRAINT ck_outreach_messages_skipped
            CHECK ((status = 'skipped') = (skip_reason IS NOT NULL)),
          CONSTRAINT ck_outreach_messages_template
            CHECK ((channel = 'call') = (template_id IS NULL)),
          CONSTRAINT ck_outreach_messages_attempts CHECK (attempts >= 0),
          CONSTRAINT ck_outreach_messages_body CHECK (body IS NULL OR char_length(body) <= 5000),
          CONSTRAINT fk_outreach_messages_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_outreach_messages_project_id_projects
            FOREIGN KEY (project_id, organization_id)
            REFERENCES projects (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_outreach_messages_campaign_id_lead_campaigns
            FOREIGN KEY (campaign_id, project_id, organization_id)
            REFERENCES lead_campaigns (id, project_id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_outreach_messages_lead_id_leads
            FOREIGN KEY (lead_id, project_id, organization_id)
            REFERENCES leads (id, project_id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_outreach_messages_template_id_message_templates
            FOREIGN KEY (template_id, project_id, organization_id)
            REFERENCES message_templates (id, project_id, organization_id),
          CONSTRAINT fk_outreach_messages_queued_by_users
            FOREIGN KEY (queued_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_outreach_messages_organization_id ON outreach_messages (organization_id)"
    )
    # A campaign reaches a lead once per channel, however often "send" is pressed.
    op.execute(
        "CREATE UNIQUE INDEX uq_outreach_messages_campaign_lead_channel "
        "ON outreach_messages (campaign_id, lead_id, channel) WHERE campaign_id IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX ix_outreach_messages_due ON outreach_messages (next_attempt_at) "
        "WHERE status = 'queued'"
    )
    op.execute("CREATE INDEX ix_outreach_messages_lead_id ON outreach_messages (lead_id)")
    op.execute(
        "CREATE INDEX ix_outreach_messages_template_id ON outreach_messages (template_id) "
        "WHERE template_id IS NOT NULL"
    )

    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} "
            "USING (organization_id = app_org_id()) "
            "WITH CHECK (organization_id = app_org_id())"
        )

    # Anonymising a lead erases its contact details and the texts it was sent (they hold its name),
    # and the notes on its consent. The rows and their counts stay.
    op.execute("""
        CREATE FUNCTION scrub_outreach_after_lead_anonymization()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
          IF OLD.anonymized_at IS NULL AND NEW.anonymized_at IS NOT NULL THEN
            UPDATE outreach_messages
            SET to_address = NULL, subject = NULL, body = NULL
            WHERE organization_id = NEW.organization_id
              AND project_id = NEW.project_id
              AND lead_id = NEW.id;
            UPDATE lead_consents
            SET note = ''
            WHERE organization_id = NEW.organization_id
              AND project_id = NEW.project_id
              AND lead_id = NEW.id;
          END IF;
          RETURN NEW;
        END
        $$""")
    op.execute("""
        CREATE TRIGGER trg_leads_scrub_outreach
        AFTER UPDATE OF anonymized_at ON leads
        FOR EACH ROW
        EXECUTE FUNCTION scrub_outreach_after_lead_anonymization()
        """)


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_leads_scrub_outreach ON leads")
    op.execute("DROP FUNCTION scrub_outreach_after_lead_anonymization()")
    for table in reversed(TABLES):
        op.execute(f"DROP POLICY {table}_tenant ON {table}")
        op.execute(f"DROP TABLE {table}")
