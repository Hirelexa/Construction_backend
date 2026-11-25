"""lead scoring: one scoring model per project (the score itself is worked out when read)

Revision ID: 0029
Revises: 0028
Create Date: 2026-11-26 16:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # A project without a row scores its leads with the built-in defaults.
    op.execute("""
        CREATE TABLE lead_scoring_models (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          weights jsonb NOT NULL,
          high_from smallint NOT NULL DEFAULT 70,
          medium_from smallint NOT NULL DEFAULT 40,
          updated_by uuid,
          version integer NOT NULL DEFAULT 1,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_lead_scoring_models PRIMARY KEY (id),
          CONSTRAINT ck_lead_scoring_models_weights
            CHECK (jsonb_typeof(weights) = 'object' AND octet_length(weights::text) <= 8192),
          CONSTRAINT ck_lead_scoring_models_bands
            CHECK (medium_from > 0 AND medium_from < high_from AND high_from <= 100),
          CONSTRAINT uq_lead_scoring_models_project_id UNIQUE (project_id),
          CONSTRAINT fk_lead_scoring_models_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_scoring_models_project_id_projects
            FOREIGN KEY (project_id, organization_id)
            REFERENCES projects (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_scoring_models_updated_by_users
            FOREIGN KEY (updated_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_lead_scoring_models_organization_id "
        "ON lead_scoring_models (organization_id)"
    )
    op.execute("ALTER TABLE lead_scoring_models ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE lead_scoring_models FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY lead_scoring_models_tenant ON lead_scoring_models "
        "USING (organization_id = app_org_id()) "
        "WITH CHECK (organization_id = app_org_id())"
    )


def downgrade() -> None:
    op.execute("DROP POLICY lead_scoring_models_tenant ON lead_scoring_models")
    op.execute("DROP TABLE lead_scoring_models")
