"""create marketing spend, and the lead tables it reads

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-21 18:00:00

Design reference: schema/marketing.sql and docs/MARKETING_REQUIREMENTS.md. Marketing reads the
organization's lead sources and the project's leads, so the foundation of those tables (only the
columns marketing needs: see app/modules/leads/models.py and schema/leads.sql) is created here; the
leads feature adds the rest by later migrations. Every table carries organization_id with composite
foreign keys, and row level security follows schema/auth.sql.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT_TABLES = ("lead_sources", "intake_keys", "leads", "spend_entries", "spend_attachments")

STATUSES = (
    "'Not Contacted', 'Active', 'Interested', 'Requested Callback', "
    "'Junk/Invalid', 'Lost', 'Converted to Opportunity'"
)
CAMPAIGN_KEY = "lower(regexp_replace(btrim(campaign), '\\s+', ' ', 'g'))"
TIMESTAMPS = """
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now()"""


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS citext")
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT ck_audit_log_category")
    op.execute(
        "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_category "
        "CHECK (category in ('Roles', 'Users', 'Security', 'Inventory', 'Marketing'))"
    )
    # Reporting uses the project's calendar days, so every day boundary is the same for leads and spend.
    op.execute("ALTER TABLE projects ADD COLUMN timezone varchar(50) NOT NULL DEFAULT 'Asia/Kolkata'")

    op.execute(f"""
        CREATE TABLE lead_sources (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          name citext NOT NULL,
          kind varchar(20) NOT NULL,
          is_active boolean NOT NULL DEFAULT true,
          sort_order smallint NOT NULL DEFAULT 0,{TIMESTAMPS},
          CONSTRAINT pk_lead_sources PRIMARY KEY (id),
          CONSTRAINT ck_lead_sources_kind CHECK (kind IN ('digital', 'offline', 'built_in')),
          CONSTRAINT uq_lead_sources_organization_id_name UNIQUE (organization_id, name),
          CONSTRAINT uq_lead_sources_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_lead_sources_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_lead_sources_organization_id ON lead_sources (organization_id)")

    op.execute("""
        CREATE TABLE intake_keys (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          source_id uuid NOT NULL,
          name varchar(80) NOT NULL,
          key_prefix varchar(12) NOT NULL,
          key_hash varchar(64) NOT NULL,
          last_used_at timestamptz,
          revoked_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_intake_keys PRIMARY KEY (id),
          CONSTRAINT uq_intake_keys_key_hash UNIQUE (key_hash),
          CONSTRAINT uq_intake_keys_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_intake_keys_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_intake_keys_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_intake_keys_source_id_lead_sources
            FOREIGN KEY (source_id, organization_id) REFERENCES lead_sources (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_intake_keys_organization_id ON intake_keys (organization_id)")
    op.execute("CREATE INDEX ix_intake_keys_project_source ON intake_keys (project_id, source_id)")

    op.execute(f"""
        CREATE TABLE leads (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          lead_number bigint NOT NULL,
          first_name varchar(100) NOT NULL DEFAULT '',
          last_name varchar(100) NOT NULL DEFAULT '',
          phone_e164 varchar(20),
          source_id uuid,
          campaign varchar(200),
          campaign_key varchar(200) GENERATED ALWAYS AS ({CAMPAIGN_KEY}) STORED,
          created_via varchar(10) NOT NULL DEFAULT 'manual',
          status varchar(30) NOT NULL DEFAULT 'Not Contacted',
          qualification_status varchar(30) NOT NULL DEFAULT 'Qualification Pending',
          rating varchar(10),
          site_visit_count integer NOT NULL DEFAULT 0,
          merged_into_id uuid,
          archived_at timestamptz,
          anonymized_at timestamptz,
          version integer NOT NULL DEFAULT 1,{TIMESTAMPS},
          CONSTRAINT pk_leads PRIMARY KEY (id),
          CONSTRAINT ck_leads_status CHECK (status IN ({STATUSES})),
          CONSTRAINT ck_leads_qualification CHECK (qualification_status IN
            ('Qualification Pending', 'Qualified', 'Unqualified')),
          CONSTRAINT ck_leads_rating CHECK (rating IN ('Cold', 'Warm', 'Hot', 'Hold', 'Booked')),
          CONSTRAINT ck_leads_created_via CHECK (created_via IN ('manual', 'import', 'intake')),
          CONSTRAINT ck_leads_site_visit_count CHECK (site_visit_count >= 0),
          CONSTRAINT uq_leads_organization_id_lead_number UNIQUE (organization_id, lead_number),
          CONSTRAINT uq_leads_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_leads_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_leads_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id),
          CONSTRAINT fk_leads_source_id_lead_sources
            FOREIGN KEY (source_id, organization_id) REFERENCES lead_sources (id, organization_id),
          CONSTRAINT fk_leads_merged_into_id_leads
            FOREIGN KEY (merged_into_id, organization_id) REFERENCES leads (id, organization_id)
        )""")
    op.execute("CREATE INDEX ix_leads_organization_id ON leads (organization_id)")
    op.execute("CREATE INDEX ix_leads_source_created ON leads (project_id, source_id, created_at)")
    op.execute(
        "CREATE INDEX ix_leads_project_campaign_key ON leads (project_id, campaign_key) "
        "WHERE campaign_key IS NOT NULL"
    )

    op.execute(f"""
        CREATE TABLE spend_entries (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          source_id uuid NOT NULL,
          spend_date date NOT NULL,
          campaign varchar(200),
          campaign_key varchar(200) GENERATED ALWAYS AS ({CAMPAIGN_KEY}) STORED,
          amount numeric(14,2) NOT NULL,
          origin varchar(10) NOT NULL,
          external_ref varchar(200),
          idempotency_key varchar(100),
          request_hash varchar(64),
          note varchar(500),
          created_by uuid,
          created_by_label varchar(150) NOT NULL,
          voided_at timestamptz,
          voided_by uuid,
          void_reason varchar(300),
          version integer NOT NULL DEFAULT 1,{TIMESTAMPS},
          CONSTRAINT pk_spend_entries PRIMARY KEY (id),
          CONSTRAINT ck_spend_entries_amount CHECK (amount > 0 AND amount <= 1000000000),
          CONSTRAINT ck_spend_entries_origin CHECK (origin IN ('manual', 'invoice', 'synced')),
          CONSTRAINT ck_spend_entries_synced_needs_ref
            CHECK (origin <> 'synced' OR external_ref IS NOT NULL),
          CONSTRAINT ck_spend_entries_void_complete CHECK (
            (voided_at IS NULL AND void_reason IS NULL)
            OR (voided_at IS NOT NULL AND void_reason IS NOT NULL)),
          CONSTRAINT uq_spend_entries_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_spend_entries_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_spend_entries_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_spend_entries_source_id_lead_sources
            FOREIGN KEY (source_id, organization_id) REFERENCES lead_sources (id, organization_id),
          CONSTRAINT fk_spend_entries_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_spend_entries_voided_by_users
            FOREIGN KEY (voided_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute("CREATE INDEX ix_spend_entries_organization_id ON spend_entries (organization_id)")
    op.execute(
        "CREATE UNIQUE INDEX uq_spend_external_ref ON spend_entries "
        "(project_id, source_id, external_ref) WHERE external_ref IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_spend_idempotency ON spend_entries "
        "(organization_id, idempotency_key) WHERE idempotency_key IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX ix_spend_project_source_date ON spend_entries "
        "(project_id, source_id, spend_date) WHERE voided_at IS NULL"
    )
    op.execute(
        "CREATE INDEX ix_spend_project_campaign ON spend_entries "
        "(project_id, campaign_key, spend_date) WHERE voided_at IS NULL AND campaign_key IS NOT NULL"
    )
    op.execute("CREATE INDEX ix_spend_keyset ON spend_entries (project_id, spend_date, id)")

    op.execute("""
        CREATE TABLE spend_attachments (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          spend_entry_id uuid NOT NULL,
          file_name varchar(255) NOT NULL,
          content_type varchar(100) NOT NULL,
          size_bytes integer NOT NULL,
          sha256 varchar(64) NOT NULL,
          storage_key varchar(300) NOT NULL,
          uploaded_by uuid,
          deleted_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_spend_attachments PRIMARY KEY (id),
          CONSTRAINT ck_spend_attachments_content_type
            CHECK (content_type IN ('application/pdf', 'image/png', 'image/jpeg')),
          CONSTRAINT ck_spend_attachments_size_bytes
            CHECK (size_bytes > 0 AND size_bytes <= 5242880),
          CONSTRAINT uq_spend_attachments_storage_key UNIQUE (storage_key),
          CONSTRAINT fk_spend_attachments_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_spend_attachments_spend_entry_id_spend_entries
            FOREIGN KEY (spend_entry_id, organization_id)
            REFERENCES spend_entries (id, organization_id) ON DELETE RESTRICT,
          CONSTRAINT fk_spend_attachments_uploaded_by_users
            FOREIGN KEY (uploaded_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_spend_attachments_organization_id ON spend_attachments (organization_id)"
    )
    op.execute(
        "CREATE INDEX ix_spend_attachments_entry ON spend_attachments (spend_entry_id) "
        "WHERE deleted_at IS NULL"
    )
    op.execute(
        "CREATE INDEX ix_spend_attachments_purge ON spend_attachments (deleted_at) "
        "WHERE deleted_at IS NOT NULL"
    )

    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} USING (organization_id = app_org_id())"
        )


def downgrade() -> None:
    for table in reversed(TENANT_TABLES):
        op.execute(f"DROP POLICY {table}_tenant ON {table}")
    op.execute("DROP TABLE spend_attachments")
    op.execute("DROP TABLE spend_entries")
    op.execute("DROP TABLE leads")
    op.execute("DROP TABLE intake_keys")
    op.execute("DROP TABLE lead_sources")
    op.execute("ALTER TABLE projects DROP COLUMN timezone")
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT ck_audit_log_category")
    op.execute(
        "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_category "
        "CHECK (category in ('Roles', 'Users', 'Security', 'Inventory'))"
    )
