"""add lead_capture_forms for public QR and web lead capture

Revision ID: 0044
Revises: 0043
Create Date: 2026-12-01 08:45:00

Stores per-project, per-source public capture form links and QR destinations. Public form reads
and submissions look up the row by its unique token under RLS (app.form_token), then bind the
organization before writing the lead and intake event.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0044"
down_revision: str | None = "0043"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE lead_capture_forms (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          source_id uuid NOT NULL,
          name varchar(100) NOT NULL,
          token varchar(64) NOT NULL,
          campaign varchar(200),
          headline varchar(200) NOT NULL DEFAULT '',
          subtitle varchar(500) NOT NULL DEFAULT '',
          is_active boolean NOT NULL DEFAULT true,
          submissions_count integer NOT NULL DEFAULT 0,
          last_submitted_at timestamptz,
          created_by uuid,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_lead_capture_forms PRIMARY KEY (id),
          CONSTRAINT uq_lead_capture_forms_token UNIQUE (token),
          CONSTRAINT ck_lead_capture_forms_name CHECK (char_length(btrim(name)) >= 1),
          CONSTRAINT ck_lead_capture_forms_submissions CHECK (submissions_count >= 0),
          CONSTRAINT fk_lead_capture_forms_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_capture_forms_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_lead_capture_forms_source_id_lead_sources
            FOREIGN KEY (source_id, organization_id) REFERENCES lead_sources (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_lead_capture_forms_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_lead_capture_forms_organization_id "
        "ON lead_capture_forms (organization_id)"
    )
    op.execute(
        "CREATE INDEX ix_lead_capture_forms_org_project "
        "ON lead_capture_forms (organization_id, project_id, source_id)"
    )

    op.execute("ALTER TABLE lead_capture_forms ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE lead_capture_forms FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY lead_capture_forms_tenant ON lead_capture_forms "
        "USING (organization_id = app_org_id()) "
        "WITH CHECK (organization_id = app_org_id())"
    )
    op.execute(
        "CREATE FUNCTION app_form_token() RETURNS text LANGUAGE sql STABLE AS "
        "$$ SELECT NULLIF(current_setting('app.form_token', true), '') $$"
    )
    op.execute(
        "CREATE POLICY lead_capture_forms_token_lookup ON lead_capture_forms FOR SELECT "
        "USING (token = app_form_token())"
    )


def downgrade() -> None:
    op.execute("DROP POLICY lead_capture_forms_token_lookup ON lead_capture_forms")
    op.execute("DROP FUNCTION app_form_token()")
    op.execute("DROP POLICY lead_capture_forms_tenant ON lead_capture_forms")
    op.execute("DROP TABLE lead_capture_forms")
