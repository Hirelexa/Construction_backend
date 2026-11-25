"""scrub voice-call personal data when a lead is anonymized

Revision ID: 0023
Revises: 0022
Create Date: 2026-11-26 10:30:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION scrub_voice_calls_after_lead_anonymization()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
          IF OLD.anonymized_at IS NULL AND NEW.anonymized_at IS NOT NULL THEN
            UPDATE voice_calls
            SET summary = NULL,
                transcript = NULL,
                qualification = '{}'::jsonb,
                callback_at = NULL,
                site_visit_at = NULL,
                provider_interaction_id = NULL
            WHERE organization_id = NEW.organization_id
              AND project_id = NEW.project_id
              AND lead_id = NEW.id;
          END IF;
          RETURN NEW;
        END
        $$""")
    op.execute("""
        CREATE TRIGGER trg_leads_scrub_voice_calls
        AFTER UPDATE OF anonymized_at ON leads
        FOR EACH ROW
        EXECUTE FUNCTION scrub_voice_calls_after_lead_anonymization()
        """)


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_leads_scrub_voice_calls ON leads")
    op.execute("DROP FUNCTION scrub_voice_calls_after_lead_anonymization()")
