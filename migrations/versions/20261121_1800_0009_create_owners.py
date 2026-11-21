"""create owners: customers, buyers, booking details, contracts, documents (and the leads and bookings they link to)

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-21 18:00:00

Design reference: schema/owners.sql and docs/OWNERS_REQUIREMENTS.md. The Leads and Sales modules do
not exist yet, so this migration also creates the two tables Owners links to, ``leads`` and
``bookings``, with the columns and constraints copied from schema/leads.sql and schema/sales.sql.
Only the links to tables that do not exist yet are left out (lead sources, imports, opportunities,
cost sheets); the Leads and Sales migrations add those columns and links with ALTER TABLE.

Every table carries organization_id and every parent link is a composite foreign key that includes
it. Row level security follows schema/auth.sql. The permission keys ``owners:extended`` and
``owners:contract`` are renamed to ``owners:view_extended`` and ``owners:contracts``.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT_TABLES = (
    "leads",
    "bookings",
    "customers",
    "booking_parties",
    "booking_details",
    "contract_templates",
    "contracts",
    "documents",
)

TIMESTAMPS = """
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()"""

DOC_TYPES = (
    "'kyc_pan', 'kyc_aadhaar_masked', 'kyc_address_proof', 'kyc_photo', 'kyc_passport', "
    "'kyc_other', 'agreement_signed', 'sale_deed', 'payment_proof', 'other'"
)

RENAMES = (("owners:extended", "owners:view_extended"), ("owners:contract", "owners:contracts"))


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute(
        "ALTER TABLE units ADD CONSTRAINT uq_units_id_project "
        "UNIQUE (id, project_id, organization_id)"
    )
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT ck_audit_log_category")
    op.execute(
        "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_category "
        "CHECK (category in ('Roles', 'Users', 'Security', 'Inventory', 'Owners'))"
    )
    for old, new in RENAMES:
        op.execute(f"UPDATE role_permissions SET permission = '{new}' WHERE permission = '{old}'")

    # --- leads (schema/leads.sql, the columns Owners needs) ---------------------------------
    op.execute(f"""
        CREATE TABLE leads (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          lead_number bigint NOT NULL,
          first_name varchar(100) NOT NULL DEFAULT '',
          last_name varchar(100) NOT NULL DEFAULT '',
          email citext,
          phone_e164 varchar(20),
          status varchar(30) NOT NULL DEFAULT 'Not Contacted',
          archived_at timestamptz,
          anonymized_at timestamptz,
          version integer NOT NULL DEFAULT 1,{TIMESTAMPS},
          CONSTRAINT pk_leads PRIMARY KEY (id),
          CONSTRAINT ck_leads_has_contact
            CHECK (phone_e164 IS NOT NULL OR email IS NOT NULL OR anonymized_at IS NOT NULL),
          CONSTRAINT uq_leads_organization_id_lead_number UNIQUE (organization_id, lead_number),
          CONSTRAINT uq_leads_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT uq_leads_id_project UNIQUE (id, project_id, organization_id),
          CONSTRAINT fk_leads_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_leads_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
        )""")
    op.execute("CREATE INDEX ix_leads_organization_id ON leads (organization_id)")
    op.execute(
        "CREATE UNIQUE INDEX uq_leads_phone ON leads (project_id, phone_e164) "
        "WHERE phone_e164 IS NOT NULL AND anonymized_at IS NULL"
    )
    op.execute("CREATE INDEX ix_leads_keyset ON leads (project_id, created_at DESC, id DESC)")

    # --- bookings (schema/sales.sql) --------------------------------------------------------
    op.execute(f"""
        CREATE TABLE bookings (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          booking_number bigint NOT NULL,
          unit_id uuid NOT NULL,
          lead_id uuid NOT NULL,
          opportunity_id uuid,
          cost_sheet_id uuid,
          status varchar(10) NOT NULL DEFAULT 'booked',
          booked_on date NOT NULL,
          sales_executive_id uuid,
          buyer_name varchar(200) NOT NULL,
          buyer_phone_e164 varchar(20),
          buyer_email citext,
          base_price numeric(14,2) NOT NULL,
          floor_rise_amount numeric(14,2) NOT NULL DEFAULT 0,
          view_charge_amount numeric(14,2) NOT NULL DEFAULT 0,
          parking_amount numeric(14,2) NOT NULL DEFAULT 0,
          other_charges_amount numeric(14,2) NOT NULL DEFAULT 0,
          discount_amount numeric(14,2) NOT NULL DEFAULT 0,
          agreement_value numeric(14,2) GENERATED ALWAYS AS
            (base_price + floor_rise_amount + view_charge_amount + parking_amount
             + other_charges_amount - discount_amount) STORED,
          token_amount numeric(14,2) NOT NULL DEFAULT 0,
          registered_on date,
          cancelled_at timestamptz,
          cancelled_by uuid,
          cancel_reason varchar(300),
          created_by uuid,
          version integer NOT NULL DEFAULT 1,{TIMESTAMPS},
          CONSTRAINT pk_bookings PRIMARY KEY (id),
          CONSTRAINT ck_bookings_status CHECK (status IN ('booked', 'registered', 'cancelled')),
          CONSTRAINT ck_bookings_base_price CHECK (base_price >= 0),
          CONSTRAINT ck_bookings_floor_rise_amount CHECK (floor_rise_amount >= 0),
          CONSTRAINT ck_bookings_view_charge_amount CHECK (view_charge_amount >= 0),
          CONSTRAINT ck_bookings_parking_amount CHECK (parking_amount >= 0),
          CONSTRAINT ck_bookings_other_charges_amount CHECK (other_charges_amount >= 0),
          CONSTRAINT ck_bookings_discount_amount CHECK (discount_amount >= 0),
          CONSTRAINT ck_bookings_token_amount CHECK (token_amount >= 0),
          CONSTRAINT ck_bookings_agreement_positive CHECK (agreement_value > 0),
          CONSTRAINT ck_bookings_token_within_value CHECK (token_amount <= agreement_value),
          CONSTRAINT ck_bookings_registered CHECK ((status = 'registered') = (registered_on IS NOT NULL)),
          CONSTRAINT ck_bookings_cancelled CHECK (
            (status = 'cancelled') = (cancelled_at IS NOT NULL)
            AND (status <> 'cancelled' OR cancel_reason IS NOT NULL)
          ),
          CONSTRAINT uq_bookings_project_id_booking_number UNIQUE (project_id, booking_number),
          CONSTRAINT uq_bookings_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT uq_bookings_id_project UNIQUE (id, project_id, organization_id),
          CONSTRAINT fk_bookings_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_bookings_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id),
          CONSTRAINT fk_bookings_unit_id_units
            FOREIGN KEY (unit_id, project_id, organization_id)
            REFERENCES units (id, project_id, organization_id),
          CONSTRAINT fk_bookings_lead_id_leads
            FOREIGN KEY (lead_id, project_id, organization_id)
            REFERENCES leads (id, project_id, organization_id),
          CONSTRAINT fk_bookings_sales_executive_id_users
            FOREIGN KEY (sales_executive_id) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_bookings_cancelled_by_users
            FOREIGN KEY (cancelled_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_bookings_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute("CREATE INDEX ix_bookings_organization_id ON bookings (organization_id)")
    op.execute(
        "CREATE UNIQUE INDEX uq_bookings_one_live_per_unit ON bookings (unit_id) "
        "WHERE status <> 'cancelled'"
    )
    op.execute("CREATE INDEX ix_bookings_project_status ON bookings (project_id, status)")
    op.execute("CREATE INDEX ix_bookings_keyset ON bookings (project_id, booked_on DESC, id DESC)")
    op.execute(
        "CREATE INDEX ix_bookings_executive ON bookings (sales_executive_id, booked_on DESC) "
        "WHERE status <> 'cancelled'"
    )
    op.execute("CREATE INDEX ix_bookings_lead ON bookings (lead_id)")

    # --- customers --------------------------------------------------------------------------
    op.execute(f"""
        CREATE TABLE customers (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          full_name varchar(200) NOT NULL,
          email citext,
          phone_e164 varchar(20),
          alternate_phone varchar(20),
          date_of_birth date,
          address_line varchar(300),
          city varchar(100),
          state varchar(100),
          postal_code varchar(20),
          country_code char(2) NOT NULL DEFAULT 'IN',
          is_nri boolean NOT NULL DEFAULT false,
          pan_encrypted bytea,
          pan_key_id smallint,
          pan_hash char(64),
          pan_last4 char(4),
          aadhaar_last4 char(4),
          kyc_status varchar(10) NOT NULL DEFAULT 'pending',
          kyc_reviewed_by uuid,
          kyc_reviewed_at timestamptz,
          kyc_note varchar(300),
          source_lead_id uuid,
          archived_at timestamptz,
          version integer NOT NULL DEFAULT 1,
          created_by uuid,{TIMESTAMPS},
          CONSTRAINT pk_customers PRIMARY KEY (id),
          CONSTRAINT ck_customers_aadhaar_last4 CHECK (aadhaar_last4 ~ '^[0-9]{{4}}$'),
          CONSTRAINT ck_customers_kyc_status
            CHECK (kyc_status IN ('pending', 'submitted', 'verified', 'rejected')),
          CONSTRAINT ck_customers_pan_all_or_none
            CHECK (num_nonnulls(pan_encrypted, pan_key_id, pan_hash, pan_last4) IN (0, 4)),
          CONSTRAINT ck_customers_kyc_review
            CHECK ((kyc_status IN ('verified', 'rejected')) = (kyc_reviewed_at IS NOT NULL)),
          CONSTRAINT ck_customers_has_contact CHECK (phone_e164 IS NOT NULL OR email IS NOT NULL),
          CONSTRAINT uq_customers_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_customers_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_customers_kyc_reviewed_by_users
            FOREIGN KEY (kyc_reviewed_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_customers_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_customers_source_lead_id_leads
            FOREIGN KEY (source_lead_id, organization_id) REFERENCES leads (id, organization_id)
        )""")
    op.execute("CREATE INDEX ix_customers_organization_id ON customers (organization_id)")
    op.execute(
        "CREATE UNIQUE INDEX uq_customers_pan ON customers (organization_id, pan_hash) "
        "WHERE pan_hash IS NOT NULL AND archived_at IS NULL"
    )
    op.execute(
        "CREATE INDEX ix_customers_phone ON customers (organization_id, phone_e164) "
        "WHERE phone_e164 IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX ix_customers_email ON customers (organization_id, email) "
        "WHERE email IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX ix_customers_name_trgm ON customers USING gin (full_name gin_trgm_ops)"
    )
    op.execute(
        "CREATE INDEX ix_customers_kyc ON customers (organization_id, kyc_status) "
        "WHERE archived_at IS NULL"
    )
    op.execute(
        "CREATE INDEX ix_customers_keyset ON customers (organization_id, created_at DESC, id DESC)"
    )

    # --- buyers on a booking ----------------------------------------------------------------
    op.execute("""
        CREATE TABLE booking_parties (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          booking_id uuid NOT NULL,
          customer_id uuid NOT NULL,
          role varchar(10) NOT NULL,
          share_percent numeric(5,2),
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_booking_parties PRIMARY KEY (id),
          CONSTRAINT ck_booking_parties_role CHECK (role IN ('primary', 'co_owner')),
          CONSTRAINT ck_booking_parties_share_percent
            CHECK (share_percent > 0 AND share_percent <= 100),
          CONSTRAINT uq_booking_parties_booking_id_customer_id UNIQUE (booking_id, customer_id),
          CONSTRAINT fk_booking_parties_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_booking_parties_booking_id_bookings
            FOREIGN KEY (booking_id, organization_id) REFERENCES bookings (id, organization_id)
            ON DELETE RESTRICT,
          CONSTRAINT fk_booking_parties_customer_id_customers
            FOREIGN KEY (customer_id, organization_id) REFERENCES customers (id, organization_id)
            ON DELETE RESTRICT
        )""")
    op.execute("CREATE INDEX ix_booking_parties_organization_id ON booking_parties (organization_id)")
    op.execute(
        "CREATE UNIQUE INDEX uq_booking_parties_one_primary ON booking_parties (booking_id) "
        "WHERE role = 'primary'"
    )
    op.execute("CREATE INDEX ix_booking_parties_customer ON booking_parties (customer_id)")
    # Shares on one booking never add up to more than 100. Checked at commit, so rows can be
    # written in any order.
    op.execute("""
        CREATE FUNCTION check_booking_party_shares() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
          target uuid := CASE WHEN TG_OP = 'DELETE' THEN OLD.booking_id ELSE NEW.booking_id END;
          total numeric;
        BEGIN
          SELECT COALESCE(sum(share_percent), 0) INTO total FROM booking_parties
            WHERE booking_id = target;
          IF total > 100 THEN
            RAISE EXCEPTION 'shares on booking % add up to % (more than 100)', target, total;
          END IF;
          RETURN NULL;
        END;
        $$""")
    op.execute("""
        CREATE CONSTRAINT TRIGGER booking_parties_share_total
          AFTER INSERT OR UPDATE OF share_percent OR DELETE ON booking_parties
          DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_booking_party_shares()""")

    # --- extended booking details -----------------------------------------------------------
    op.execute("""
        CREATE TABLE booking_details (
          booking_id uuid NOT NULL,
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          agreement_no varchar(60),
          agreement_date date,
          registration_no varchar(60),
          stamp_duty numeric(14,2),
          loan_status varchar(12) NOT NULL DEFAULT 'not_applied',
          loan_bank varchar(100),
          loan_sanctioned_amount numeric(14,2),
          corpus_fund numeric(14,2),
          maintenance_deposit numeric(14,2),
          relationship_manager_id uuid,
          possession_date date,
          updated_by uuid,
          version integer NOT NULL DEFAULT 1,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_booking_details PRIMARY KEY (booking_id),
          CONSTRAINT ck_booking_details_stamp_duty CHECK (stamp_duty >= 0),
          CONSTRAINT ck_booking_details_loan_status
            CHECK (loan_status IN ('not_applied', 'applied', 'sanctioned', 'disbursed')),
          CONSTRAINT ck_booking_details_loan_sanctioned_amount CHECK (loan_sanctioned_amount > 0),
          CONSTRAINT ck_booking_details_corpus_fund CHECK (corpus_fund >= 0),
          CONSTRAINT ck_booking_details_maintenance_deposit CHECK (maintenance_deposit >= 0),
          CONSTRAINT ck_booking_details_loan_bank
            CHECK (loan_status = 'not_applied' OR loan_bank IS NOT NULL),
          CONSTRAINT ck_booking_details_loan_amount CHECK (
            (loan_status IN ('sanctioned', 'disbursed')) = (loan_sanctioned_amount IS NOT NULL)
          ),
          CONSTRAINT ck_booking_details_agreement
            CHECK (agreement_no IS NULL OR agreement_date IS NOT NULL),
          CONSTRAINT fk_booking_details_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_booking_details_relationship_manager_id_users
            FOREIGN KEY (relationship_manager_id) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_booking_details_updated_by_users
            FOREIGN KEY (updated_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_booking_details_booking_id_bookings
            FOREIGN KEY (booking_id, project_id, organization_id)
            REFERENCES bookings (id, project_id, organization_id) ON DELETE RESTRICT
        )""")
    op.execute("CREATE INDEX ix_booking_details_organization_id ON booking_details (organization_id)")
    op.execute(
        "CREATE UNIQUE INDEX uq_booking_details_agreement_no ON booking_details "
        "(project_id, agreement_no) WHERE agreement_no IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_booking_details_registration_no ON booking_details "
        "(project_id, registration_no) WHERE registration_no IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX ix_booking_details_manager ON booking_details (relationship_manager_id) "
        "WHERE relationship_manager_id IS NOT NULL"
    )

    # --- contract templates -----------------------------------------------------------------
    op.execute("""
        CREATE TABLE contract_templates (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          name varchar(100) NOT NULL,
          version integer NOT NULL,
          body text NOT NULL,
          is_active boolean NOT NULL DEFAULT true,
          created_by uuid,
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_contract_templates PRIMARY KEY (id),
          CONSTRAINT ck_contract_templates_version CHECK (version > 0),
          CONSTRAINT ck_contract_templates_body CHECK (length(body) BETWEEN 1 AND 200000),
          CONSTRAINT uq_contract_templates_project_id_name UNIQUE (project_id, name, version),
          CONSTRAINT uq_contract_templates_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_contract_templates_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_contract_templates_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_contract_templates_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX ix_contract_templates_organization_id ON contract_templates (organization_id)"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_contract_templates_one_active ON contract_templates "
        "(project_id, name) WHERE is_active"
    )
    op.execute("""
        CREATE FUNCTION contract_template_frozen() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.body IS DISTINCT FROM OLD.body OR NEW.name IS DISTINCT FROM OLD.name
             OR NEW.version IS DISTINCT FROM OLD.version
             OR NEW.project_id IS DISTINCT FROM OLD.project_id THEN
            RAISE EXCEPTION 'a contract template version cannot be edited, create a new version';
          END IF;
          RETURN NEW;
        END;
        $$""")
    op.execute("""
        CREATE TRIGGER contract_templates_frozen BEFORE UPDATE ON contract_templates
          FOR EACH ROW EXECUTE FUNCTION contract_template_frozen()""")

    # --- contracts --------------------------------------------------------------------------
    op.execute("""
        CREATE TABLE contracts (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          booking_id uuid NOT NULL,
          template_id uuid NOT NULL,
          generation integer NOT NULL,
          rendered_body text NOT NULL,
          placeholder_values jsonb NOT NULL,
          signed_document_id uuid,
          generated_by uuid,
          generated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_contracts PRIMARY KEY (id),
          CONSTRAINT ck_contracts_generation CHECK (generation > 0),
          CONSTRAINT ck_contracts_values_size
            CHECK (octet_length(placeholder_values::text) <= 16384),
          CONSTRAINT uq_contracts_booking_id_generation UNIQUE (booking_id, generation),
          CONSTRAINT uq_contracts_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_contracts_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_contracts_generated_by_users
            FOREIGN KEY (generated_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_contracts_booking_id_bookings
            FOREIGN KEY (booking_id, project_id, organization_id)
            REFERENCES bookings (id, project_id, organization_id) ON DELETE RESTRICT,
          CONSTRAINT fk_contracts_template_id_contract_templates
            FOREIGN KEY (template_id, organization_id)
            REFERENCES contract_templates (id, organization_id)
        )""")
    op.execute("CREATE INDEX ix_contracts_organization_id ON contracts (organization_id)")
    op.execute("CREATE INDEX ix_contracts_booking ON contracts (booking_id, generation DESC)")

    # --- documents --------------------------------------------------------------------------
    op.execute(f"""
        CREATE TABLE documents (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          customer_id uuid,
          booking_id uuid,
          contract_id uuid,
          doc_type varchar(30) NOT NULL,
          file_name varchar(255) NOT NULL,
          content_type varchar(100) NOT NULL,
          size_bytes integer NOT NULL,
          sha256 char(64) NOT NULL,
          storage_key varchar(300) NOT NULL,
          scan_status varchar(10) NOT NULL DEFAULT 'pending',
          uploaded_by uuid,
          replaced_by uuid,
          deleted_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_documents PRIMARY KEY (id),
          CONSTRAINT ck_documents_doc_type CHECK (doc_type IN ({DOC_TYPES})),
          CONSTRAINT ck_documents_content_type
            CHECK (content_type IN ('application/pdf', 'image/png', 'image/jpeg')),
          CONSTRAINT ck_documents_size_bytes CHECK (size_bytes > 0 AND size_bytes <= 10485760),
          CONSTRAINT ck_documents_scan_status CHECK (scan_status IN ('pending', 'clean', 'infected')),
          CONSTRAINT ck_documents_has_owner CHECK (customer_id IS NOT NULL OR booking_id IS NOT NULL),
          CONSTRAINT ck_documents_kyc_on_customer
            CHECK (doc_type NOT LIKE 'kyc\\_%' OR customer_id IS NOT NULL),
          CONSTRAINT ck_documents_agreement_on_booking
            CHECK (doc_type NOT IN ('agreement_signed', 'sale_deed') OR booking_id IS NOT NULL),
          CONSTRAINT uq_documents_storage_key UNIQUE (storage_key),
          CONSTRAINT uq_documents_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_documents_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_documents_uploaded_by_users
            FOREIGN KEY (uploaded_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_documents_customer_id_customers
            FOREIGN KEY (customer_id, organization_id) REFERENCES customers (id, organization_id)
            ON DELETE RESTRICT,
          CONSTRAINT fk_documents_booking_id_bookings
            FOREIGN KEY (booking_id, organization_id) REFERENCES bookings (id, organization_id)
            ON DELETE RESTRICT,
          CONSTRAINT fk_documents_contract_id_contracts
            FOREIGN KEY (contract_id, organization_id) REFERENCES contracts (id, organization_id)
            ON DELETE RESTRICT,
          CONSTRAINT fk_documents_replaced_by_documents
            FOREIGN KEY (replaced_by, organization_id) REFERENCES documents (id, organization_id)
        )""")
    op.execute("CREATE INDEX ix_documents_organization_id ON documents (organization_id)")
    op.execute(
        "CREATE INDEX ix_documents_customer ON documents (customer_id, created_at DESC) "
        "WHERE customer_id IS NOT NULL AND deleted_at IS NULL"
    )
    op.execute(
        "CREATE INDEX ix_documents_booking ON documents (booking_id, created_at DESC) "
        "WHERE booking_id IS NOT NULL AND deleted_at IS NULL"
    )
    op.execute(
        "CREATE INDEX ix_documents_purge ON documents (deleted_at) WHERE deleted_at IS NOT NULL"
    )

    # A contract's signed scan is a document on the same booking. It is set once, and a generated
    # contract cannot be edited.
    op.execute("""
        ALTER TABLE contracts ADD CONSTRAINT fk_contracts_signed_document
          FOREIGN KEY (signed_document_id, organization_id)
          REFERENCES documents (id, organization_id)""")
    op.execute("""
        CREATE FUNCTION contract_frozen() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.rendered_body IS DISTINCT FROM OLD.rendered_body
             OR NEW.placeholder_values IS DISTINCT FROM OLD.placeholder_values
             OR NEW.booking_id IS DISTINCT FROM OLD.booking_id
             OR NEW.template_id IS DISTINCT FROM OLD.template_id
             OR NEW.generation IS DISTINCT FROM OLD.generation THEN
            RAISE EXCEPTION 'a generated contract cannot be edited, generate a new one';
          END IF;
          IF OLD.signed_document_id IS NOT NULL
             AND NEW.signed_document_id IS DISTINCT FROM OLD.signed_document_id THEN
            RAISE EXCEPTION 'the signed copy of a contract is set once';
          END IF;
          RETURN NEW;
        END;
        $$""")
    op.execute("""
        CREATE TRIGGER contracts_frozen BEFORE UPDATE ON contracts
          FOR EACH ROW EXECUTE FUNCTION contract_frozen()""")

    # --- Row level security: the same pattern as the identity tables ------------------------
    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} USING (organization_id = app_org_id())"
        )


def downgrade() -> None:
    for table in reversed(TENANT_TABLES):
        op.execute(f"DROP POLICY {table}_tenant ON {table}")
    op.execute("DROP TRIGGER contracts_frozen ON contracts")
    op.execute("DROP FUNCTION contract_frozen()")
    op.execute("ALTER TABLE contracts DROP CONSTRAINT fk_contracts_signed_document")
    op.execute("DROP TABLE documents")
    op.execute("DROP TABLE contracts")
    op.execute("DROP TRIGGER contract_templates_frozen ON contract_templates")
    op.execute("DROP FUNCTION contract_template_frozen()")
    op.execute("DROP TABLE contract_templates")
    op.execute("DROP TABLE booking_details")
    op.execute("DROP TRIGGER booking_parties_share_total ON booking_parties")
    op.execute("DROP FUNCTION check_booking_party_shares()")
    op.execute("DROP TABLE booking_parties")
    op.execute("DROP TABLE customers")
    op.execute("DROP TABLE bookings")
    op.execute("DROP TABLE leads")
    for old, new in RENAMES:
        op.execute(f"UPDATE role_permissions SET permission = '{old}' WHERE permission = '{new}'")
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT ck_audit_log_category")
    op.execute(
        "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_category "
        "CHECK (category in ('Roles', 'Users', 'Security', 'Inventory'))"
    )
    op.execute("ALTER TABLE units DROP CONSTRAINT uq_units_id_project")
