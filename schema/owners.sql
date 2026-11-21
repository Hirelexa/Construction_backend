-- Owners (customers, KYC, booking buyers and extended booking details, documents, contracts): target database schema.
--
-- Reference for review (see docs/OWNERS_REQUIREMENTS.md). This file is NOT executed by the app.
-- The source of truth is the Alembic migrations in migrations/versions; when a migration changes
-- this design, update this file in the same commit.
--
-- Depends on schema/auth.sql (organizations, users), schema/leads.sql (leads), schema/sales.sql (bookings) and the
-- `projects` table with the tenant link described in schema/inventory.sql.
--
-- Built by migrations 0010 and 0011. Migration 0010 also creates the part of `bookings` that Owners needs (Sales is
-- not built yet; see app/modules/sales/models.py) and adds UNIQUE (id, project_id, organization_id) to `leads`
-- (`leads` and `lead_sources` come from migration 0009). It renames the permission keys owners:extended and
-- owners:contract to owners:view_extended and owners:contracts. Migration 0011 adds customers.anonymized_at
-- (erasure) and lets an anonymised customer have neither phone nor email.
--
-- Personal data: the PAN is stored encrypted by the application (never in plain text, never in logs), with a keyed
-- hash for duplicate detection and the last four characters for display. The Aadhaar number is never stored, only
-- its last four digits and the fact that a masked copy was seen. Files are in object storage, only metadata is here.
-- Money is numeric(14,2), never floating point.

-- ---------------------------------------------------------------------------
-- Customers
-- ---------------------------------------------------------------------------

-- A customer is a person (or company) who buys. Owned by the organization, not by one project, because the same
-- person can own flats in several projects.
CREATE TABLE customers (
  id                uuid PRIMARY KEY,
  organization_id   uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  full_name         varchar(200) NOT NULL,
  email             citext,
  phone_e164        varchar(20),
  alternate_phone   varchar(20),
  date_of_birth     date,
  address_line      varchar(300),
  city              varchar(100),
  state             varchar(100),
  postal_code       varchar(20),
  country_code      char(2)      NOT NULL DEFAULT 'IN',
  is_nri            boolean      NOT NULL DEFAULT false,
  pan_encrypted     bytea,                                  -- application-level authenticated encryption
  pan_key_id        smallint,                               -- which key encrypted it, so keys can be rotated
  pan_hash          char(64),                               -- keyed hash (HMAC) for duplicate detection
  pan_last4         char(4),
  aadhaar_last4     char(4) CHECK (aadhaar_last4 ~ '^[0-9]{4}$'),
  kyc_status        varchar(10)  NOT NULL DEFAULT 'pending'
                    CHECK (kyc_status IN ('pending', 'submitted', 'verified', 'rejected')),
  kyc_reviewed_by   uuid REFERENCES users (id) ON DELETE SET NULL,
  kyc_reviewed_at   timestamptz,
  kyc_note          varchar(300),
  source_lead_id    uuid,                                   -- the lead this customer first came from
  archived_at       timestamptz,
  anonymized_at     timestamptz,                            -- erased: personal fields blanked
  version           integer      NOT NULL DEFAULT 1,
  created_by        uuid REFERENCES users (id) ON DELETE SET NULL,
  created_at        timestamptz  NOT NULL DEFAULT now(),
  updated_at        timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_customers_pan_all_or_none CHECK (num_nonnulls(pan_encrypted, pan_key_id, pan_hash, pan_last4) IN (0, 4)),
  CONSTRAINT ck_customers_kyc_review CHECK (
    (kyc_status IN ('verified', 'rejected')) = (kyc_reviewed_at IS NOT NULL)
  ),
  CONSTRAINT ck_customers_has_contact CHECK (phone_e164 IS NOT NULL OR email IS NOT NULL OR anonymized_at IS NOT NULL),
  UNIQUE (id, organization_id),
  FOREIGN KEY (source_lead_id, organization_id) REFERENCES leads (id, organization_id)
);
-- The same PAN is the same person. Two simultaneous creates: one wins and the other gets a conflict.
CREATE UNIQUE INDEX uq_customers_pan ON customers (organization_id, pan_hash)
  WHERE pan_hash IS NOT NULL AND archived_at IS NULL;
-- Phone and email are soft matches only (a family can share them), so they are indexed, not unique.
CREATE INDEX ix_customers_phone ON customers (organization_id, phone_e164) WHERE phone_e164 IS NOT NULL;
CREATE INDEX ix_customers_email ON customers (organization_id, email) WHERE email IS NOT NULL;
CREATE INDEX ix_customers_name_trgm ON customers USING gin (full_name gin_trgm_ops);
CREATE INDEX ix_customers_kyc ON customers (organization_id, kyc_status) WHERE archived_at IS NULL;
CREATE INDEX ix_customers_keyset ON customers (organization_id, created_at DESC, id DESC);

-- ---------------------------------------------------------------------------
-- Buyers on a booking
-- ---------------------------------------------------------------------------

-- Who is on the booking: one primary buyer and any joint purchasers. Cancelled bookings keep their buyers, as
-- history. "Units owned" always counts only bookings that are not cancelled.
CREATE TABLE booking_parties (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  booking_id       uuid         NOT NULL,
  customer_id      uuid         NOT NULL,
  role             varchar(10)  NOT NULL CHECK (role IN ('primary', 'co_owner')),
  share_percent    numeric(5,2) CHECK (share_percent > 0 AND share_percent <= 100),
  created_at       timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (booking_id, customer_id),
  FOREIGN KEY (booking_id, organization_id)  REFERENCES bookings (id, organization_id) ON DELETE RESTRICT,
  FOREIGN KEY (customer_id, organization_id) REFERENCES customers (id, organization_id) ON DELETE RESTRICT
);
CREATE UNIQUE INDEX uq_booking_parties_one_primary ON booking_parties (booking_id) WHERE role = 'primary';
CREATE INDEX ix_booking_parties_customer ON booking_parties (customer_id);

-- Shares on one booking never add up to more than 100. Checked at commit so rows can be written in any order.
CREATE FUNCTION check_booking_party_shares() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  target uuid := CASE WHEN TG_OP = 'DELETE' THEN OLD.booking_id ELSE NEW.booking_id END;
  total numeric;
BEGIN
  SELECT COALESCE(sum(share_percent), 0) INTO total FROM booking_parties WHERE booking_id = target;
  IF total > 100 THEN
    RAISE EXCEPTION 'shares on booking % add up to % (more than 100)', target, total;
  END IF;
  RETURN NULL;
END;
$$;
CREATE CONSTRAINT TRIGGER booking_parties_share_total AFTER INSERT OR UPDATE OF share_percent OR DELETE ON booking_parties
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_booking_party_shares();

-- ---------------------------------------------------------------------------
-- Extended booking details (permission controlled)
-- ---------------------------------------------------------------------------

-- One row per booking, created on first edit. Only facts that are not already stored elsewhere live here:
-- the registration date is bookings.registered_on, the buyers are booking_parties, the lead source comes from
-- the lead, and KYC status and parking come from customers and inventory.
CREATE TABLE booking_details (
  booking_id                 uuid         NOT NULL,
  organization_id            uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id                 uuid         NOT NULL,
  agreement_no               varchar(60),
  agreement_date             date,
  registration_no            varchar(60),
  stamp_duty                 numeric(14,2) CHECK (stamp_duty >= 0),
  loan_status                varchar(12)  NOT NULL DEFAULT 'not_applied'
                             CHECK (loan_status IN ('not_applied', 'applied', 'sanctioned', 'disbursed')),
  loan_bank                  varchar(100),
  loan_sanctioned_amount     numeric(14,2) CHECK (loan_sanctioned_amount > 0),
  corpus_fund                numeric(14,2) CHECK (corpus_fund >= 0),
  maintenance_deposit        numeric(14,2) CHECK (maintenance_deposit >= 0),
  relationship_manager_id    uuid REFERENCES users (id) ON DELETE SET NULL,
  possession_date            date,                            -- estimated
  updated_by                 uuid REFERENCES users (id) ON DELETE SET NULL,
  version                    integer      NOT NULL DEFAULT 1,
  created_at                 timestamptz  NOT NULL DEFAULT now(),
  updated_at                 timestamptz  NOT NULL DEFAULT now(),
  PRIMARY KEY (booking_id),
  CONSTRAINT ck_booking_details_loan_bank CHECK (loan_status = 'not_applied' OR loan_bank IS NOT NULL),
  CONSTRAINT ck_booking_details_loan_amount CHECK (
    (loan_status IN ('sanctioned', 'disbursed')) = (loan_sanctioned_amount IS NOT NULL)
  ),
  CONSTRAINT ck_booking_details_agreement CHECK (agreement_no IS NULL OR agreement_date IS NOT NULL),
  FOREIGN KEY (booking_id, project_id, organization_id) REFERENCES bookings (id, project_id, organization_id)
    ON DELETE RESTRICT
);
-- Numbers printed on legal papers are unique within a project.
CREATE UNIQUE INDEX uq_booking_details_agreement_no ON booking_details (project_id, agreement_no)
  WHERE agreement_no IS NOT NULL;
CREATE UNIQUE INDEX uq_booking_details_registration_no ON booking_details (project_id, registration_no)
  WHERE registration_no IS NOT NULL;
CREATE INDEX ix_booking_details_manager ON booking_details (relationship_manager_id)
  WHERE relationship_manager_id IS NOT NULL;

-- ---------------------------------------------------------------------------
-- Contract templates and generated contracts
-- ---------------------------------------------------------------------------

-- A template is plain text with {{placeholders}} from a fixed list kept in code. Editing a template makes a new
-- version, so a contract can always be traced to the exact text it used. Old versions stay.
CREATE TABLE contract_templates (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  name             varchar(100) NOT NULL,
  version          integer      NOT NULL CHECK (version > 0),
  body             text         NOT NULL CHECK (length(body) BETWEEN 1 AND 200000),
  is_active        boolean      NOT NULL DEFAULT true,
  created_by       uuid REFERENCES users (id) ON DELETE SET NULL,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (project_id, name, version),
  UNIQUE (id, organization_id),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE
);
-- One active version per template name.
CREATE UNIQUE INDEX uq_contract_templates_one_active ON contract_templates (project_id, name) WHERE is_active;

-- Only is_active may change after creation.
CREATE FUNCTION contract_template_frozen() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.body IS DISTINCT FROM OLD.body OR NEW.name IS DISTINCT FROM OLD.name OR NEW.version IS DISTINCT FROM OLD.version
     OR NEW.project_id IS DISTINCT FROM OLD.project_id THEN
    RAISE EXCEPTION 'a contract template version cannot be edited, create a new version';
  END IF;
  RETURN NEW;
END;
$$;
CREATE TRIGGER contract_templates_frozen BEFORE UPDATE ON contract_templates
  FOR EACH ROW EXECUTE FUNCTION contract_template_frozen();

-- A contract is generated for a booking from one template version. The text with the values filled in is stored,
-- so the contract never changes if the booking or the template changes later. A regenerated contract is a new
-- generation; the older one stays as a record.
CREATE TABLE contracts (
  id                  uuid PRIMARY KEY,
  organization_id     uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id          uuid         NOT NULL,
  booking_id          uuid         NOT NULL,
  template_id         uuid         NOT NULL,
  generation          integer      NOT NULL CHECK (generation > 0),
  rendered_body       text         NOT NULL,
  placeholder_values  jsonb        NOT NULL CHECK (octet_length(placeholder_values::text) <= 16384),
  signed_document_id  uuid,                                   -- the uploaded scan of the signed paper; set once
  generated_by        uuid REFERENCES users (id) ON DELETE SET NULL,
  generated_at        timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (booking_id, generation),
  UNIQUE (id, organization_id),
  FOREIGN KEY (booking_id, project_id, organization_id) REFERENCES bookings (id, project_id, organization_id) ON DELETE RESTRICT,
  FOREIGN KEY (template_id, organization_id)            REFERENCES contract_templates (id, organization_id)
);
CREATE INDEX ix_contracts_booking ON contracts (booking_id, generation DESC);

-- ---------------------------------------------------------------------------
-- Documents
-- ---------------------------------------------------------------------------

-- Metadata for uploaded files (KYC papers, the signed agreement, payment proof). The file is in object storage under
-- a key the server generates. A replacement is a new row and the old row is marked replaced, never overwritten.
CREATE TABLE documents (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  customer_id      uuid,
  booking_id       uuid,
  contract_id      uuid,
  doc_type         varchar(30)  NOT NULL
                   CHECK (doc_type IN ('kyc_pan', 'kyc_aadhaar_masked', 'kyc_address_proof', 'kyc_photo',
                                       'kyc_passport', 'kyc_other', 'agreement_signed', 'sale_deed',
                                       'payment_proof', 'other')),
  file_name        varchar(255) NOT NULL,                  -- for display only, never used as a path
  content_type     varchar(100) NOT NULL
                   CHECK (content_type IN ('application/pdf', 'image/png', 'image/jpeg')),
  size_bytes       integer      NOT NULL CHECK (size_bytes > 0 AND size_bytes <= 10485760),
  sha256           char(64)     NOT NULL,
  storage_key      varchar(300) NOT NULL UNIQUE,           -- generated by the server, never from the upload
  scan_status      varchar(10)  NOT NULL DEFAULT 'pending' CHECK (scan_status IN ('pending', 'clean', 'infected')),
  uploaded_by      uuid REFERENCES users (id) ON DELETE SET NULL,
  replaced_by      uuid,
  deleted_at       timestamptz,                            -- the file is purged later by a bounded job
  created_at       timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_documents_has_owner CHECK (customer_id IS NOT NULL OR booking_id IS NOT NULL),
  CONSTRAINT ck_documents_kyc_on_customer CHECK (doc_type NOT LIKE 'kyc\_%' OR customer_id IS NOT NULL),
  CONSTRAINT ck_documents_agreement_on_booking CHECK (doc_type NOT IN ('agreement_signed', 'sale_deed') OR booking_id IS NOT NULL),
  UNIQUE (id, organization_id),
  FOREIGN KEY (customer_id, organization_id) REFERENCES customers (id, organization_id) ON DELETE RESTRICT,
  FOREIGN KEY (booking_id, organization_id)  REFERENCES bookings (id, organization_id) ON DELETE RESTRICT,
  FOREIGN KEY (contract_id, organization_id) REFERENCES contracts (id, organization_id) ON DELETE RESTRICT,
  FOREIGN KEY (replaced_by, organization_id) REFERENCES documents (id, organization_id)
);
CREATE INDEX ix_documents_customer ON documents (customer_id, created_at DESC) WHERE customer_id IS NOT NULL AND deleted_at IS NULL;
CREATE INDEX ix_documents_booking ON documents (booking_id, created_at DESC) WHERE booking_id IS NOT NULL AND deleted_at IS NULL;
CREATE INDEX ix_documents_purge ON documents (deleted_at) WHERE deleted_at IS NOT NULL;

-- A contract's signed scan is a document on the same booking, and it can be set only once.
ALTER TABLE contracts
  ADD CONSTRAINT fk_contracts_signed_document FOREIGN KEY (signed_document_id, organization_id)
  REFERENCES documents (id, organization_id);

CREATE FUNCTION contract_frozen() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.rendered_body IS DISTINCT FROM OLD.rendered_body OR NEW.placeholder_values IS DISTINCT FROM OLD.placeholder_values
     OR NEW.booking_id IS DISTINCT FROM OLD.booking_id OR NEW.template_id IS DISTINCT FROM OLD.template_id
     OR NEW.generation IS DISTINCT FROM OLD.generation THEN
    RAISE EXCEPTION 'a generated contract cannot be edited, generate a new one';
  END IF;
  IF OLD.signed_document_id IS NOT NULL AND NEW.signed_document_id IS DISTINCT FROM OLD.signed_document_id THEN
    RAISE EXCEPTION 'the signed copy of a contract is set once';
  END IF;
  RETURN NEW;
END;
$$;
CREATE TRIGGER contracts_frozen BEFORE UPDATE ON contracts
  FOR EACH ROW EXECUTE FUNCTION contract_frozen();

-- ---------------------------------------------------------------------------
-- Row level security (same pattern as schema/auth.sql)
-- ---------------------------------------------------------------------------
-- Enabled with a policy on organization_id = current_setting('app.org_id', true)::uuid for:
-- customers, booking_parties, booking_details, contract_templates, contracts, documents.
--
-- Also needed in the auth schema: add 'Owners' to audit_log.category's CHECK list.
-- Idempotency for creating a customer and generating a contract reuses idempotency_keys from schema/auth.sql.
