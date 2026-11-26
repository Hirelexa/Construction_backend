"""tenant-scoped Sarvam voice calls for leads

Revision ID: 0022
Revises: 0021
Create Date: 2026-11-26 10:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE voice_calls (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          lead_id uuid NOT NULL,
          initiated_by uuid,
          status varchar(12) NOT NULL DEFAULT 'queued',
          outcome varchar(12),
          disposition varchar(24),
          provider_attempt_id varchar(200),
          provider_interaction_id varchar(200),
          idempotency_key varchar(100),
          request_hash varchar(64),
          consent_confirmed_at timestamptz NOT NULL,
          duration_seconds integer,
          summary varchar(2000),
          transcript text,
          qualification jsonb NOT NULL DEFAULT '{}'::jsonb,
          callback_at timestamptz,
          site_visit_at timestamptz,
          error_reason varchar(300),
          webhook_hash varchar(64),
          webhook_processed_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_voice_calls PRIMARY KEY (id),
          CONSTRAINT ck_voice_calls_status
            CHECK (status IN ('queued', 'ringing', 'completed', 'failed', 'unknown')),
          CONSTRAINT ck_voice_calls_outcome
            CHECK (outcome IS NULL OR outcome IN ('connected', 'no_answer', 'busy', 'failed')),
          CONSTRAINT ck_voice_calls_disposition
            CHECK (disposition IS NULL OR disposition IN
              ('hot_lead', 'warm_lead', 'cold_lead', 'not_interested',
               'callback_requested', 'wrong_person', 'dnc')),
          CONSTRAINT ck_voice_calls_duration
            CHECK (duration_seconds IS NULL OR duration_seconds >= 0),
          CONSTRAINT ck_voice_calls_qualification
            CHECK (jsonb_typeof(qualification) = 'object'
              AND octet_length(qualification::text) <= 8192),
          CONSTRAINT ck_voice_calls_transcript_size
            CHECK (transcript IS NULL OR octet_length(transcript) <= 50000),
          CONSTRAINT fk_voice_calls_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_voice_calls_project_id_projects
            FOREIGN KEY (project_id, organization_id)
            REFERENCES projects (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_voice_calls_lead_id_leads
            FOREIGN KEY (lead_id, project_id, organization_id)
            REFERENCES leads (id, project_id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_voice_calls_initiated_by_users
            FOREIGN KEY (initiated_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE UNIQUE INDEX uq_voice_calls_idempotency "
        "ON voice_calls (organization_id, idempotency_key) WHERE idempotency_key IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_voice_calls_provider_attempt "
        "ON voice_calls (organization_id, provider_attempt_id) "
        "WHERE provider_attempt_id IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_voice_calls_active_lead "
        "ON voice_calls (project_id, lead_id) WHERE status IN ('queued', 'ringing', 'unknown')"
    )
    op.execute(
        "CREATE INDEX ix_voice_calls_lead_created "
        "ON voice_calls (project_id, lead_id, created_at DESC)"
    )
    op.execute("ALTER TABLE voice_calls ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE voice_calls FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY voice_calls_tenant ON voice_calls "
        "USING (organization_id = app_org_id()) "
        "WITH CHECK (organization_id = app_org_id())"
    )

def downgrade() -> None:
    op.execute("DROP POLICY voice_calls_tenant ON voice_calls")
    op.execute("DROP TABLE voice_calls")
