"""create leads: sources, leads, duplicates, activities, intake keys, imports, round robin

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-22 09:00:00

Design reference: schema/leads.sql and docs/LEADS_REQUIREMENTS.md. Every table carries
organization_id and every parent link is a composite foreign key (parent_id, organization_id), so a
row can never point at another organization's parent. Row level security follows schema/auth.sql.
The public intake endpoint finds its key by hash before the organization is known, so intake_keys
also has a policy that exposes exactly the key whose hash the request holds.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT_TABLES = (
    "lead_sources",
    "lead_sub_sources",
    "lead_assignment_rules",
    "lead_assignment_members",
    "intake_keys",
    "lead_counters",
    "lead_imports",
    "leads",
    "lead_favourites",
    "lead_duplicates",
    "lead_intake_events",
    "lead_activities",
)
# Tables that carry organization_id with its own index (lead_counters has it as the key).
ORG_INDEXED = tuple(t for t in TENANT_TABLES if t != "lead_counters")

# Permissions added by this feature, given to every existing "Project manager" role (new
# organizations get them from the code's default roles). Administrator resolves in code.
NEW_PERMISSIONS = (
    "sales:view_all",
    "sales:assign",
    "sales:import",
    "sales:export",
    "sales:sources",
)

STATUSES = (
    "'Not Contacted', 'Active', 'Interested', 'Requested Callback', 'Junk/Invalid', 'Lost', "
    "'Converted to Opportunity'"
)
ACTIVITY_TYPES = (
    "'note', 'call', 'follow_up', 'status_change', 'assignment', 'source_change', 'duplicate', "
    "'merge', 'import', 'archive', 'restore'"
)


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT ck_audit_log_category")
    op.execute(
        "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_category "
        "CHECK (category in ('Roles', 'Users', 'Security', 'Inventory', 'Leads'))"
    )

    op.execute("""
        CREATE TABLE lead_sources (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          name citext NOT NULL,
          kind varchar(20) NOT NULL,
          is_active boolean NOT NULL DEFAULT true,
          sort_order smallint NOT NULL DEFAULT 0,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_lead_sources PRIMARY KEY (id),
          CONSTRAINT ck_lead_sources_kind CHECK (kind IN ('digital', 'offline', 'built_in')),
          CONSTRAINT uq_lead_sources_organization_id_name UNIQUE (organization_id, name),
          CONSTRAINT uq_lead_sources_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_lead_sources_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE
        )""")

    op.execute("""
        CREATE TABLE lead_sub_sources (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          source_id uuid NOT NULL,
          name citext NOT NULL,
          is_active boolean NOT NULL DEFAULT true,
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_lead_sub_sources PRIMARY KEY (id),
          CONSTRAINT uq_lead_sub_sources_source_id_name UNIQUE (source_id, name),
          CONSTRAINT uq_lead_sub_sources_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_lead_sub_sources_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_sub_sources_source_id_lead_sources
            FOREIGN KEY (source_id, organization_id) REFERENCES lead_sources (id, organization_id)
            ON DELETE CASCADE
        )""")

    op.execute("""
        CREATE TABLE lead_assignment_rules (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          source_id uuid NOT NULL,
          auto_assign boolean NOT NULL DEFAULT false,
          round_robin_cursor integer NOT NULL DEFAULT 0,
          CONSTRAINT pk_lead_assignment_rules PRIMARY KEY (id),
          CONSTRAINT uq_lead_assignment_rules_project_id_source_id UNIQUE (project_id, source_id),
          CONSTRAINT uq_lead_assignment_rules_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_lead_assignment_rules_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_assignment_rules_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_lead_assignment_rules_source_id_lead_sources
            FOREIGN KEY (source_id, organization_id) REFERENCES lead_sources (id, organization_id)
            ON DELETE CASCADE
        )""")

    op.execute("""
        CREATE TABLE lead_assignment_members (
          organization_id uuid NOT NULL,
          rule_id uuid NOT NULL,
          user_id uuid NOT NULL,
          position smallint NOT NULL DEFAULT 0,
          CONSTRAINT pk_lead_assignment_members PRIMARY KEY (rule_id, user_id),
          CONSTRAINT fk_lead_assignment_members_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_assignment_members_user_id_users
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_assignment_members_rule_id_lead_assignment_rules
            FOREIGN KEY (rule_id, organization_id)
            REFERENCES lead_assignment_rules (id, organization_id) ON DELETE CASCADE
        )""")

    op.execute("""
        CREATE TABLE intake_keys (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          source_id uuid NOT NULL,
          name varchar(80) NOT NULL,
          key_prefix varchar(12) NOT NULL,
          key_hash varchar(64) NOT NULL,
          created_by uuid,
          last_used_at timestamptz,
          revoked_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_intake_keys PRIMARY KEY (id),
          CONSTRAINT uq_intake_keys_key_hash UNIQUE (key_hash),
          CONSTRAINT uq_intake_keys_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_intake_keys_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_intake_keys_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_intake_keys_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_intake_keys_source_id_lead_sources
            FOREIGN KEY (source_id, organization_id) REFERENCES lead_sources (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_intake_keys_project_source ON intake_keys (project_id, source_id)")

    op.execute("""
        CREATE TABLE lead_counters (
          organization_id uuid NOT NULL,
          last_number bigint NOT NULL DEFAULT 0,
          CONSTRAINT pk_lead_counters PRIMARY KEY (organization_id),
          CONSTRAINT fk_lead_counters_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE
        )""")

    op.execute("""
        CREATE TABLE lead_imports (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          uploaded_by uuid,
          file_name varchar(255) NOT NULL,
          source_id uuid,
          status varchar(20) NOT NULL,
          total_rows integer NOT NULL DEFAULT 0,
          created_count integer NOT NULL DEFAULT 0,
          duplicate_count integer NOT NULL DEFAULT 0,
          error_count integer NOT NULL DEFAULT 0,
          created_at timestamptz NOT NULL DEFAULT now(),
          completed_at timestamptz,
          CONSTRAINT pk_lead_imports PRIMARY KEY (id),
          CONSTRAINT ck_lead_imports_status CHECK (status IN ('validated', 'completed', 'failed')),
          CONSTRAINT ck_lead_imports_total_rows CHECK (total_rows <= 5000),
          CONSTRAINT uq_lead_imports_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_lead_imports_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_imports_uploaded_by_users
            FOREIGN KEY (uploaded_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_lead_imports_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id),
          CONSTRAINT fk_lead_imports_source_id_lead_sources
            FOREIGN KEY (source_id, organization_id) REFERENCES lead_sources (id, organization_id)
        )""")
    op.execute("CREATE INDEX ix_lead_imports_project ON lead_imports (project_id, created_at DESC)")

    op.execute("""
        CREATE TABLE lead_import_errors (
          id bigint GENERATED ALWAYS AS IDENTITY,
          import_id uuid NOT NULL,
          row_number integer NOT NULL,
          field varchar(60),
          message varchar(300) NOT NULL,
          CONSTRAINT pk_lead_import_errors PRIMARY KEY (id),
          CONSTRAINT fk_lead_import_errors_import_id_lead_imports
            FOREIGN KEY (import_id) REFERENCES lead_imports (id) ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX ix_lead_import_errors_import ON lead_import_errors (import_id, row_number)"
    )

    op.execute(f"""
        CREATE TABLE leads (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          lead_number bigint NOT NULL,
          first_name varchar(100) NOT NULL DEFAULT '',
          last_name varchar(100) NOT NULL DEFAULT '',
          email citext,
          country_code varchar(6),
          phone_e164 varchar(20),
          secondary_phones text[] NOT NULL DEFAULT '{{}}',
          source_id uuid,
          sub_source_id uuid,
          campaign varchar(200),
          source_updated_at timestamptz NOT NULL DEFAULT now(),
          owner_id uuid,
          assigned_at timestamptz,
          created_by uuid,
          created_via varchar(10) NOT NULL,
          import_id uuid,
          status varchar(30) NOT NULL DEFAULT 'Not Contacted',
          lost_reason varchar(200),
          qualification_status varchar(30) NOT NULL DEFAULT 'Qualification Pending',
          rating varchar(10),
          labels text[] NOT NULL DEFAULT '{{}}',
          description text NOT NULL DEFAULT '',
          referral_name varchar(150),
          cp_accompanied_customer varchar(150),
          ad_info jsonb NOT NULL DEFAULT '{{}}'::jsonb,
          profile jsonb NOT NULL DEFAULT '{{}}'::jsonb,
          age smallint,
          annual_income varchar(40),
          company varchar(150),
          designation varchar(150),
          activity_at timestamptz NOT NULL DEFAULT now(),
          next_follow_up_at timestamptz,
          site_visit_count integer NOT NULL DEFAULT 0,
          re_engaged_count integer NOT NULL DEFAULT 0,
          ivr_missed boolean NOT NULL DEFAULT false,
          email_replied boolean NOT NULL DEFAULT false,
          merged_into_id uuid,
          archived_at timestamptz,
          anonymized_at timestamptz,
          version integer NOT NULL DEFAULT 1,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_leads PRIMARY KEY (id),
          CONSTRAINT ck_leads_has_contact
            CHECK (phone_e164 IS NOT NULL OR email IS NOT NULL OR anonymized_at IS NOT NULL),
          CONSTRAINT ck_leads_lost_reason CHECK (status <> 'Lost' OR lost_reason IS NOT NULL),
          CONSTRAINT ck_leads_status CHECK (status IN ({STATUSES})),
          CONSTRAINT ck_leads_qualification
            CHECK (qualification_status IN ('Qualification Pending', 'Qualified', 'Unqualified')),
          CONSTRAINT ck_leads_rating CHECK (rating IN ('Cold', 'Warm', 'Hot', 'Hold', 'Booked')),
          CONSTRAINT ck_leads_created_via CHECK (created_via IN ('manual', 'import', 'intake')),
          CONSTRAINT ck_leads_ad_info_size CHECK (octet_length(ad_info::text) <= 8192),
          CONSTRAINT ck_leads_profile_size CHECK (octet_length(profile::text) <= 8192),
          CONSTRAINT ck_leads_age CHECK (age BETWEEN 0 AND 130),
          CONSTRAINT ck_leads_site_visit_count CHECK (site_visit_count >= 0),
          CONSTRAINT ck_leads_re_engaged_count CHECK (re_engaged_count >= 0),
          CONSTRAINT uq_leads_organization_id_lead_number UNIQUE (organization_id, lead_number),
          CONSTRAINT uq_leads_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_leads_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_leads_owner_id_users
            FOREIGN KEY (owner_id) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_leads_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_leads_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id),
          CONSTRAINT fk_leads_source_id_lead_sources
            FOREIGN KEY (source_id, organization_id) REFERENCES lead_sources (id, organization_id),
          CONSTRAINT fk_leads_sub_source_id_lead_sub_sources
            FOREIGN KEY (sub_source_id, organization_id)
            REFERENCES lead_sub_sources (id, organization_id),
          CONSTRAINT fk_leads_import_id_lead_imports
            FOREIGN KEY (import_id, organization_id) REFERENCES lead_imports (id, organization_id),
          CONSTRAINT fk_leads_merged_into_id_leads
            FOREIGN KEY (merged_into_id, organization_id) REFERENCES leads (id, organization_id)
        )""")
    # One lead per phone per project, enforced by the database.
    op.execute(
        "CREATE UNIQUE INDEX uq_leads_phone ON leads (project_id, phone_e164) "
        "WHERE phone_e164 IS NOT NULL AND merged_into_id IS NULL AND anonymized_at IS NULL"
    )
    op.execute(
        "CREATE INDEX ix_leads_email ON leads (project_id, email) WHERE email IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX ix_leads_phone_org ON leads (organization_id, phone_e164) "
        "WHERE phone_e164 IS NOT NULL"
    )
    op.execute("CREATE INDEX ix_leads_secondary_phones ON leads USING gin (secondary_phones)")
    op.execute("CREATE INDEX ix_leads_keyset ON leads (project_id, created_at DESC, id DESC)")
    op.execute("CREATE INDEX ix_leads_owner_status ON leads (project_id, owner_id, status)")
    op.execute("CREATE INDEX ix_leads_source_created ON leads (project_id, source_id, created_at)")
    op.execute(
        "CREATE INDEX ix_leads_follow_up ON leads (owner_id, next_follow_up_at) "
        "WHERE next_follow_up_at IS NOT NULL AND archived_at IS NULL"
    )
    op.execute("CREATE INDEX ix_leads_import ON leads (import_id) WHERE import_id IS NOT NULL")
    op.execute(
        "CREATE INDEX ix_leads_name_trgm ON leads "
        "USING gin ((first_name || ' ' || last_name) gin_trgm_ops)"
    )

    op.execute("""
        CREATE TABLE lead_favourites (
          organization_id uuid NOT NULL,
          user_id uuid NOT NULL,
          lead_id uuid NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_lead_favourites PRIMARY KEY (user_id, lead_id),
          CONSTRAINT fk_lead_favourites_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_favourites_user_id_users
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_favourites_lead_id_leads
            FOREIGN KEY (lead_id, organization_id) REFERENCES leads (id, organization_id)
            ON DELETE CASCADE
        )""")

    op.execute("""
        CREATE TABLE lead_duplicates (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          lead_id uuid NOT NULL,
          source_id uuid,
          sub_source_id uuid,
          campaign varchar(200),
          via varchar(10) NOT NULL,
          possible boolean NOT NULL DEFAULT false,
          other_lead_id uuid,
          arrived_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_lead_duplicates PRIMARY KEY (id),
          CONSTRAINT ck_lead_duplicates_via CHECK (via IN ('manual', 'import', 'intake')),
          CONSTRAINT fk_lead_duplicates_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_duplicates_lead_id_leads
            FOREIGN KEY (lead_id, organization_id) REFERENCES leads (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_lead_duplicates_other_lead_id_leads
            FOREIGN KEY (other_lead_id, organization_id) REFERENCES leads (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_lead_duplicates_source_id_lead_sources
            FOREIGN KEY (source_id, organization_id) REFERENCES lead_sources (id, organization_id),
          CONSTRAINT fk_lead_duplicates_sub_source_id_lead_sub_sources
            FOREIGN KEY (sub_source_id, organization_id)
            REFERENCES lead_sub_sources (id, organization_id)
        )""")
    op.execute("CREATE INDEX ix_lead_duplicates_lead ON lead_duplicates (lead_id, arrived_at DESC)")

    op.execute("""
        CREATE TABLE lead_intake_events (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          source_id uuid NOT NULL,
          intake_key_id uuid,
          external_id varchar(200),
          outcome varchar(10) NOT NULL,
          lead_id uuid,
          error varchar(300),
          payload jsonb,
          received_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_lead_intake_events PRIMARY KEY (id),
          CONSTRAINT ck_lead_intake_events_outcome
            CHECK (outcome IN ('created', 'duplicate', 'rejected')),
          CONSTRAINT ck_lead_intake_events_payload_size
            CHECK (octet_length(payload::text) <= 32768),
          CONSTRAINT fk_lead_intake_events_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_intake_events_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id),
          CONSTRAINT fk_lead_intake_events_source_id_lead_sources
            FOREIGN KEY (source_id, organization_id) REFERENCES lead_sources (id, organization_id),
          CONSTRAINT fk_lead_intake_events_intake_key_id_intake_keys
            FOREIGN KEY (intake_key_id, organization_id) REFERENCES intake_keys (id, organization_id),
          CONSTRAINT fk_lead_intake_events_lead_id_leads
            FOREIGN KEY (lead_id, organization_id) REFERENCES leads (id, organization_id)
        )""")
    op.execute(
        "CREATE UNIQUE INDEX uq_lead_intake_external "
        "ON lead_intake_events (project_id, source_id, external_id) "
        "WHERE external_id IS NOT NULL AND outcome <> 'rejected'"
    )
    op.execute(
        "CREATE INDEX ix_lead_intake_events_received ON lead_intake_events (received_at)"
    )
    op.execute(
        "CREATE INDEX ix_lead_intake_events_source "
        "ON lead_intake_events (project_id, source_id, received_at DESC)"
    )

    op.execute(f"""
        CREATE TABLE lead_activities (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          lead_id uuid NOT NULL,
          type varchar(20) NOT NULL,
          actor_id uuid,
          actor_label varchar(150) NOT NULL,
          detail varchar(1000) NOT NULL DEFAULT '',
          created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          CONSTRAINT pk_lead_activities PRIMARY KEY (id),
          CONSTRAINT ck_lead_activities_type CHECK (type IN ({ACTIVITY_TYPES})),
          CONSTRAINT fk_lead_activities_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_lead_activities_actor_id_users
            FOREIGN KEY (actor_id) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_lead_activities_lead_id_leads
            FOREIGN KEY (lead_id, organization_id) REFERENCES leads (id, organization_id)
            ON DELETE RESTRICT
        )""")
    op.execute("CREATE INDEX ix_lead_activities_lead ON lead_activities (lead_id, created_at DESC)")
    op.execute("""
        CREATE FUNCTION lead_activities_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          RAISE EXCEPTION 'lead_activities is append-only';
        END;
        $$""")
    op.execute(
        "CREATE TRIGGER lead_activities_no_update_delete BEFORE UPDATE OR DELETE "
        "ON lead_activities FOR EACH ROW EXECUTE FUNCTION lead_activities_immutable()"
    )

    for table in ORG_INDEXED:
        op.execute(f"CREATE INDEX ix_{table}_organization_id ON {table} (organization_id)")

    # --- Row level security: the same pattern as the other tenant tables.
    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        policy_column = "organization_id"
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} USING ({policy_column} = app_org_id())"
        )
    # An import's error rows follow their import (the subquery is itself filtered by RLS).
    op.execute("ALTER TABLE lead_import_errors ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE lead_import_errors FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY lead_import_errors_tenant ON lead_import_errors USING "
        "(EXISTS (SELECT 1 FROM lead_imports i WHERE i.id = lead_import_errors.import_id))"
    )
    # The public intake endpoint knows only the key it was sent. It may read exactly that key, and
    # binds the organization from the row it finds.
    op.execute(
        "CREATE FUNCTION app_intake_hash() RETURNS text LANGUAGE sql STABLE AS "
        "$$ SELECT NULLIF(current_setting('app.intake_hash', true), '') $$"
    )
    op.execute(
        "CREATE POLICY intake_keys_hash_lookup ON intake_keys FOR SELECT "
        "USING (key_hash = app_intake_hash())"
    )

    # Existing Project manager roles get the new permissions (see NEW_PERMISSIONS).
    values = ", ".join(f"('{p}')" for p in NEW_PERMISSIONS)
    op.execute(
        "INSERT INTO role_permissions (role_id, permission) "
        f"SELECT r.id, p.permission FROM roles r CROSS JOIN (VALUES {values}) AS p (permission) "
        "WHERE r.name = 'Project manager' AND NOT r.is_system ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    values = ", ".join(f"'{p}'" for p in NEW_PERMISSIONS)
    op.execute(f"DELETE FROM role_permissions WHERE permission IN ({values})")
    op.execute("DROP POLICY intake_keys_hash_lookup ON intake_keys")
    op.execute("DROP FUNCTION app_intake_hash()")
    op.execute("DROP POLICY lead_import_errors_tenant ON lead_import_errors")
    for table in reversed(TENANT_TABLES):
        op.execute(f"DROP POLICY {table}_tenant ON {table}")
    op.execute("DROP TRIGGER lead_activities_no_update_delete ON lead_activities")
    op.execute("DROP TABLE lead_activities")
    op.execute("DROP FUNCTION lead_activities_immutable()")
    for table in (
        "lead_intake_events",
        "lead_duplicates",
        "lead_favourites",
        "leads",
        "lead_import_errors",
        "lead_imports",
        "lead_counters",
        "intake_keys",
        "lead_assignment_members",
        "lead_assignment_rules",
        "lead_sub_sources",
        "lead_sources",
    ):
        op.execute(f"DROP TABLE {table}")
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT ck_audit_log_category")
    op.execute(
        "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_category "
        "CHECK (category in ('Roles', 'Users', 'Security', 'Inventory'))"
    )
