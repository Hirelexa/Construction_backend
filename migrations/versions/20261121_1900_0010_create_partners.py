"""create partners: partners, code counters, commission rules and tranches, empanelment

Revision ID: 0010
Revises: 0009
Create Date: 2026-11-21 19:00:00

Design reference: schema/partners.sql and docs/PARTNERS_REQUIREMENTS.md. This is the first part of
that design: the tables that do not need leads, bookings, documents or finance. Commissions,
installments, attribution and partner documents follow when those modules exist.

Every table carries organization_id and every parent link is a composite foreign key, so a row can
never point at another organization's parent. Row level security follows schema/auth.sql. Two rules
are enforced by triggers because they span rows: a rule's tranches add up to exactly 100 (checked
at commit), and two default rules of one project never cover the same day.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT_TABLES = (
    "partner_counters",
    "partners",
    "commission_rules",
    "commission_rule_tranches",
    "partner_projects",
)

TIMESTAMPS = """
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()"""

TRIGGERS = "'booking', 'agreement', 'registration', 'collection_percent'"


def _categories(*names: str) -> None:
    listed = ", ".join(f"'{n}'" for n in names)
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT ck_audit_log_category")
    op.execute(
        f"ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_category CHECK (category in ({listed}))"
    )


def upgrade() -> None:
    _categories("Roles", "Users", "Security", "Inventory", "Marketing", "Partners")

    # --- partner codes: one atomic counter per organization
    op.execute("""
        CREATE TABLE partner_counters (
          organization_id uuid NOT NULL,
          last_number bigint NOT NULL DEFAULT 0,
          CONSTRAINT pk_partner_counters PRIMARY KEY (organization_id),
          CONSTRAINT ck_partner_counters_last_number CHECK (last_number >= 0),
          CONSTRAINT fk_partner_counters_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE
        )""")

    # --- partners
    op.execute(f"""
        CREATE TABLE partners (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          partner_code varchar(20) NOT NULL,
          name varchar(200) NOT NULL,
          company_name varchar(200),
          phone_e164 varchar(20),
          email citext,
          labels text[] NOT NULL DEFAULT '{{}}',
          source_manager_id uuid,
          address_line varchar(300),
          locality varchar(100),
          city varchar(100),
          state varchar(100),
          postal_code varchar(10),
          rera_number varchar(60),
          gst_number varchar(15),
          pan_encrypted bytea,
          pan_key_id smallint,
          pan_hash char(64),
          pan_last4 char(4),
          tds_percent numeric(5,2) NOT NULL DEFAULT 0,
          bank_name varchar(100),
          bank_account_holder varchar(150),
          bank_account_encrypted bytea,
          bank_key_id smallint,
          bank_account_last4 char(4),
          bank_ifsc char(11),
          status varchar(10) NOT NULL DEFAULT 'pending',
          status_reason varchar(300),
          approved_by uuid,
          approved_at timestamptz,
          version integer NOT NULL DEFAULT 1,
          created_by uuid,{TIMESTAMPS},
          CONSTRAINT pk_partners PRIMARY KEY (id),
          CONSTRAINT ck_partners_partner_code CHECK (partner_code ~ '^[A-Z0-9-]{{3,20}}$'),
          CONSTRAINT ck_partners_gst_number
            CHECK (gst_number ~ '^[0-9]{{2}}[A-Z]{{5}}[0-9]{{4}}[A-Z][1-9A-Z]Z[0-9A-Z]$'),
          CONSTRAINT ck_partners_bank_ifsc CHECK (bank_ifsc ~ '^[A-Z]{{4}}0[A-Z0-9]{{6}}$'),
          CONSTRAINT ck_partners_tds_percent CHECK (tds_percent >= 0 AND tds_percent <= 100),
          CONSTRAINT ck_partners_status
            CHECK (status IN ('pending', 'active', 'suspended', 'terminated')),
          CONSTRAINT ck_partners_pan_all_or_none
            CHECK (num_nonnulls(pan_encrypted, pan_key_id, pan_hash, pan_last4) IN (0, 4)),
          CONSTRAINT ck_partners_bank_all_or_none CHECK (
            num_nonnulls(bank_account_encrypted, bank_key_id, bank_account_last4, bank_ifsc,
                         bank_account_holder) IN (0, 5)
          ),
          CONSTRAINT ck_partners_active_complete CHECK (
            status IN ('pending', 'terminated')
            OR (pan_hash IS NOT NULL AND bank_ifsc IS NOT NULL AND approved_at IS NOT NULL)
          ),
          CONSTRAINT ck_partners_status_reason
            CHECK (status NOT IN ('suspended', 'terminated') OR status_reason IS NOT NULL),
          CONSTRAINT ck_partners_has_contact CHECK (phone_e164 IS NOT NULL OR email IS NOT NULL),
          CONSTRAINT uq_partners_organization_id_partner_code UNIQUE (organization_id, partner_code),
          CONSTRAINT uq_partners_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_partners_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_partners_source_manager_id_users
            FOREIGN KEY (source_manager_id) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_partners_approved_by_users
            FOREIGN KEY (approved_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_partners_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE UNIQUE INDEX uq_partners_pan ON partners (organization_id, pan_hash) "
        "WHERE pan_hash IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_partners_rera ON partners (organization_id, rera_number) "
        "WHERE rera_number IS NOT NULL"
    )
    op.execute("CREATE INDEX ix_partners_status ON partners (organization_id, status)")
    op.execute("CREATE INDEX ix_partners_labels ON partners USING gin (labels)")
    op.execute(
        "CREATE INDEX ix_partners_source_manager ON partners (organization_id, source_manager_id) "
        "WHERE source_manager_id IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX ix_partners_locality ON partners (organization_id, locality) "
        "WHERE locality IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX ix_partners_postal_code ON partners (organization_id, postal_code) "
        "WHERE postal_code IS NOT NULL"
    )

    # --- commission rules
    op.execute(f"""
        CREATE TABLE commission_rules (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          name varchar(100) NOT NULL,
          rate_percent numeric(5,2) NOT NULL,
          basis varchar(15) NOT NULL DEFAULT 'agreement_value',
          gst_percent numeric(5,2) NOT NULL DEFAULT 0,
          is_default boolean NOT NULL DEFAULT false,
          effective_from date NOT NULL,
          effective_to date,
          created_by uuid,{TIMESTAMPS},
          CONSTRAINT pk_commission_rules PRIMARY KEY (id),
          CONSTRAINT ck_commission_rules_rate_percent
            CHECK (rate_percent > 0 AND rate_percent <= 100),
          CONSTRAINT ck_commission_rules_basis CHECK (basis IN ('agreement_value', 'base_price')),
          CONSTRAINT ck_commission_rules_gst_percent CHECK (gst_percent >= 0 AND gst_percent <= 100),
          CONSTRAINT ck_commission_rules_period
            CHECK (effective_to IS NULL OR effective_to > effective_from),
          CONSTRAINT uq_commission_rules_project_id_name UNIQUE (project_id, name),
          CONSTRAINT uq_commission_rules_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT uq_commission_rules_id_project_id_organization_id
            UNIQUE (id, project_id, organization_id),
          CONSTRAINT fk_commission_rules_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_commission_rules_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_commission_rules_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_commission_rules_organization_id ON commission_rules (organization_id)"
    )
    # Two default rules of one project never apply on the same day. A trigger rather than an
    # exclusion constraint, so no btree_gist extension is needed; the advisory lock serialises
    # writers of one project, so two concurrent saves cannot both pass the check.
    op.execute("""
        CREATE FUNCTION commission_rules_one_default() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NOT NEW.is_default THEN
            RETURN NEW;
          END IF;
          PERFORM pg_advisory_xact_lock(hashtextextended('commission_rules:' || NEW.project_id, 0));
          IF EXISTS (
            SELECT 1 FROM commission_rules r
            WHERE r.project_id = NEW.project_id AND r.is_default AND r.id <> NEW.id
              AND daterange(r.effective_from, r.effective_to, '[)')
                  && daterange(NEW.effective_from, NEW.effective_to, '[)')
          ) THEN
            RAISE EXCEPTION 'ex_commission_rules_default_overlap: project % already has a default rule in this period', NEW.project_id
              USING ERRCODE = '23P01';
          END IF;
          RETURN NEW;
        END;
        $$""")
    op.execute(
        "CREATE TRIGGER commission_rules_one_default BEFORE INSERT OR UPDATE ON commission_rules "
        "FOR EACH ROW EXECUTE FUNCTION commission_rules_one_default()"
    )

    op.execute(f"""
        CREATE TABLE commission_rule_tranches (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          rule_id uuid NOT NULL,
          seq smallint NOT NULL,
          label varchar(80) NOT NULL,
          trigger varchar(20) NOT NULL,
          trigger_value numeric(5,2),
          share_percent numeric(5,2) NOT NULL,
          CONSTRAINT pk_commission_rule_tranches PRIMARY KEY (id),
          CONSTRAINT ck_commission_rule_tranches_seq CHECK (seq > 0),
          CONSTRAINT ck_commission_rule_tranches_trigger CHECK (trigger IN ({TRIGGERS})),
          CONSTRAINT ck_commission_rule_tranches_trigger_value
            CHECK (trigger_value > 0 AND trigger_value <= 100),
          CONSTRAINT ck_commission_rule_tranches_share_percent
            CHECK (share_percent > 0 AND share_percent <= 100),
          CONSTRAINT ck_commission_rule_tranches_trigger_value_needed
            CHECK ((trigger = 'collection_percent') = (trigger_value IS NOT NULL)),
          CONSTRAINT uq_commission_rule_tranches_rule_id_seq UNIQUE (rule_id, seq),
          CONSTRAINT uq_commission_rule_tranches_rule_id_label UNIQUE (rule_id, label),
          CONSTRAINT fk_commission_rule_tranches_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_commission_rule_tranches_rule_id_commission_rules
            FOREIGN KEY (rule_id, organization_id) REFERENCES commission_rules (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX ix_commission_rule_tranches_organization_id "
        "ON commission_rule_tranches (organization_id)"
    )
    # A rule's tranches add up to exactly 100 percent, checked at commit (deferred), so a rule can
    # be written as a rule row plus its tranche rows in any order.
    op.execute("""
        CREATE FUNCTION check_commission_rule_tranches() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
          target uuid;
          total numeric;
        BEGIN
          IF TG_TABLE_NAME = 'commission_rules' THEN
            target := NEW.id;
          ELSIF TG_OP = 'DELETE' THEN
            target := OLD.rule_id;
          ELSE
            target := NEW.rule_id;
          END IF;
          IF NOT EXISTS (SELECT 1 FROM commission_rules WHERE id = target) THEN
            RETURN NULL;
          END IF;
          SELECT COALESCE(sum(share_percent), 0) INTO total
            FROM commission_rule_tranches WHERE rule_id = target;
          IF total <> 100 THEN
            RAISE EXCEPTION 'ck_commission_rule_tranches_total: commission rule % tranches add up to % instead of 100', target, total
              USING ERRCODE = '23514';
          END IF;
          RETURN NULL;
        END;
        $$""")
    op.execute(
        "CREATE CONSTRAINT TRIGGER commission_rules_have_tranches AFTER INSERT ON commission_rules "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
        "EXECUTE FUNCTION check_commission_rule_tranches()"
    )
    op.execute(
        "CREATE CONSTRAINT TRIGGER commission_tranches_total "
        "AFTER INSERT OR UPDATE OR DELETE ON commission_rule_tranches "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
        "EXECUTE FUNCTION check_commission_rule_tranches()"
    )

    # --- empanelment
    op.execute("""
        CREATE TABLE partner_projects (
          partner_id uuid NOT NULL,
          project_id uuid NOT NULL,
          organization_id uuid NOT NULL,
          commission_rule_id uuid,
          is_active boolean NOT NULL DEFAULT true,
          created_by uuid,
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_partner_projects PRIMARY KEY (partner_id, project_id),
          CONSTRAINT uq_partner_projects_partner_id_project_id_organization_id
            UNIQUE (partner_id, project_id, organization_id),
          CONSTRAINT fk_partner_projects_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_partner_projects_partner_id_partners
            FOREIGN KEY (partner_id, organization_id) REFERENCES partners (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_partner_projects_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_partner_projects_commission_rule_id_commission_rules
            FOREIGN KEY (commission_rule_id, project_id, organization_id)
            REFERENCES commission_rules (id, project_id, organization_id),
          CONSTRAINT fk_partner_projects_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_partner_projects_project ON partner_projects (project_id) WHERE is_active"
    )
    op.execute(
        "CREATE INDEX ix_partner_projects_organization_id ON partner_projects (organization_id)"
    )

    # --- Row level security: the same pattern as the identity tables.
    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} USING (organization_id = app_org_id())"
        )


def downgrade() -> None:
    for table in reversed(TENANT_TABLES):
        op.execute(f"DROP POLICY {table}_tenant ON {table}")
    op.execute("DROP TABLE partner_projects")
    op.execute("DROP TABLE commission_rule_tranches")
    op.execute("DROP TABLE commission_rules")
    op.execute("DROP FUNCTION check_commission_rule_tranches()")
    op.execute("DROP FUNCTION commission_rules_one_default()")
    op.execute("DROP TABLE partners")
    op.execute("DROP TABLE partner_counters")
    _categories("Roles", "Users", "Security", "Inventory", "Marketing")
