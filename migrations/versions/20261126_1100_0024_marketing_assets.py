"""add project-scoped marketing assets

Revision ID: 0024_assets
Revises: 0024
Create Date: 2026-11-26 11:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0024_assets"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE marketing_assets (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          file_name varchar(255) NOT NULL,
          content_type varchar(100) NOT NULL,
          size_bytes integer NOT NULL,
          sha256 varchar(64) NOT NULL,
          storage_key varchar(300) NOT NULL,
          uploaded_by uuid,
          deleted_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_marketing_assets PRIMARY KEY (id),
          CONSTRAINT ck_marketing_assets_content_type
            CHECK (content_type IN ('application/pdf', 'image/png', 'image/jpeg')),
          CONSTRAINT ck_marketing_assets_size_bytes
            CHECK (size_bytes > 0 AND size_bytes <= 5242880),
          CONSTRAINT uq_marketing_assets_storage_key UNIQUE (storage_key),
          CONSTRAINT fk_marketing_assets_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_marketing_assets_project_id_projects
            FOREIGN KEY (project_id, organization_id)
            REFERENCES projects (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_marketing_assets_uploaded_by_users
            FOREIGN KEY (uploaded_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_marketing_assets_project_created "
        "ON marketing_assets (project_id, created_at DESC, id DESC) "
        "WHERE deleted_at IS NULL"
    )
    op.execute(
        "CREATE INDEX ix_marketing_assets_purge ON marketing_assets (deleted_at) "
        "WHERE deleted_at IS NOT NULL"
    )
    op.execute("ALTER TABLE marketing_assets ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE marketing_assets FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY marketing_assets_tenant ON marketing_assets "
        "USING (organization_id = app_org_id())"
    )


def downgrade() -> None:
    op.execute("DROP POLICY marketing_assets_tenant ON marketing_assets")
    op.execute("DROP TABLE marketing_assets")
