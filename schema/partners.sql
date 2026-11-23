-- Partners (channel partners and brokers, empanelment, lead attribution, commission): target database schema.
--
-- Reference for review (see docs/PARTNERS_REQUIREMENTS.md). This file is NOT executed by the app.
-- The source of truth is the Alembic migrations in migrations/versions; when a migration changes
-- this design, update this file in the same commit.
--
-- Depends on schema/auth.sql (organizations, users), schema/leads.sql (leads), schema/sales.sql (bookings),
-- schema/owners.sql (documents, booking_details) and the `projects` table with the tenant link described in
-- schema/inventory.sql.
--
-- Personal and bank data: the PAN and the bank account number are stored encrypted by the application, with the
-- last characters kept for display. Money is numeric(14,2) and percentages numeric(5,2), never floating point.
--
-- Implemented so far (migration 0010): partner_counters, partners, commission_rules, commission_rule_tranches,
-- partner_projects. The rest of this file waits for leads, sales, owners and finance.

-- ---------------------------------------------------------------------------
-- Partners
-- ---------------------------------------------------------------------------

-- Partner codes (BON076): the next number is taken with one atomic upsert, per organization:
--   INSERT ... ON CONFLICT (organization_id) DO UPDATE SET last_number = partner_counters.last_number + 1 RETURNING last_number
-- The prefix is an organization setting (`partners.code_prefix`), the number is padded to three digits.
CREATE TABLE partner_counters (
  organization_id  uuid   PRIMARY KEY REFERENCES organizations (id) ON DELETE CASCADE,
  last_number      bigint NOT NULL DEFAULT 0 CHECK (last_number >= 0)
);

-- A partner belongs to the organization and is empanelled for chosen projects (partner_projects).
-- The columns of the Partner List screen are: name, partner code, status, company or firm name, email, mobile.
-- The filters are: status, label, source manager, locality, pincode.
CREATE TABLE partners (
  id                    uuid PRIMARY KEY,
  organization_id       uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  partner_code          varchar(20)  NOT NULL CHECK (partner_code ~ '^[A-Z0-9-]{3,20}$'),
  name                  varchar(200) NOT NULL,                -- the person
  company_name          varchar(200),                         -- NULL for someone working on their own
  phone_e164            varchar(20),                          -- the mobile number
  email                 citext,
  labels                text[]       NOT NULL DEFAULT '{}',
  source_manager_id     uuid REFERENCES users (id) ON DELETE SET NULL,   -- the staff member who manages this partner
  address_line          varchar(300),
  locality              varchar(100),
  city                  varchar(100),
  state                 varchar(100),
  postal_code           varchar(10),                          -- the pincode
  rera_number           varchar(60),
  gst_number            varchar(15)
                        CHECK (gst_number ~ '^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$'),
  pan_encrypted         bytea,
  pan_key_id            smallint,
  pan_hash              char(64),                             -- keyed hash, for duplicate detection
  pan_last4             char(4),
  tds_percent           numeric(5,2) NOT NULL DEFAULT 0 CHECK (tds_percent >= 0 AND tds_percent <= 100),
  bank_name             varchar(100),
  bank_account_holder   varchar(150),
  bank_account_encrypted bytea,
  bank_key_id           smallint,
  bank_account_last4    char(4),
  bank_ifsc             char(11) CHECK (bank_ifsc ~ '^[A-Z]{4}0[A-Z0-9]{6}$'),
  status                varchar(10)  NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'active', 'suspended', 'terminated')),
  status_reason         varchar(300),
  approved_by           uuid REFERENCES users (id) ON DELETE SET NULL,
  approved_at           timestamptz,
  version               integer      NOT NULL DEFAULT 1,
  created_by            uuid REFERENCES users (id) ON DELETE SET NULL,
  created_at            timestamptz  NOT NULL DEFAULT now(),
  updated_at            timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_partners_pan_all_or_none CHECK (num_nonnulls(pan_encrypted, pan_key_id, pan_hash, pan_last4) IN (0, 4)),
  CONSTRAINT ck_partners_bank_all_or_none CHECK (
    num_nonnulls(bank_account_encrypted, bank_key_id, bank_account_last4, bank_ifsc, bank_account_holder) IN (0, 5)
  ),
  -- A partner cannot be made active without what is needed to pay and to report them. A pending partner can be
  -- terminated without them (a duplicate or abandoned entry).
  CONSTRAINT ck_partners_active_complete CHECK (
    status IN ('pending', 'terminated')
    OR (pan_hash IS NOT NULL AND bank_ifsc IS NOT NULL AND approved_at IS NOT NULL)
  ),
  CONSTRAINT ck_partners_status_reason CHECK (status NOT IN ('suspended', 'terminated') OR status_reason IS NOT NULL),
  CONSTRAINT ck_partners_has_contact CHECK (phone_e164 IS NOT NULL OR email IS NOT NULL),
  UNIQUE (organization_id, partner_code),
  UNIQUE (id, organization_id)
);
CREATE UNIQUE INDEX uq_partners_pan ON partners (organization_id, pan_hash) WHERE pan_hash IS NOT NULL;
CREATE UNIQUE INDEX uq_partners_rera ON partners (organization_id, rera_number) WHERE rera_number IS NOT NULL;
CREATE INDEX ix_partners_status ON partners (organization_id, status);
-- The search box on the list: name, company, partner code. Not created yet (see the requirements): the list is
-- small and the search is a bounded ILIKE per organization.
-- CREATE INDEX ix_partners_search_trgm ON partners USING gin
--   ((name || ' ' || COALESCE(company_name, '') || ' ' || partner_code) gin_trgm_ops);
CREATE INDEX ix_partners_labels ON partners USING gin (labels);
CREATE INDEX ix_partners_source_manager ON partners (organization_id, source_manager_id) WHERE source_manager_id IS NOT NULL;
CREATE INDEX ix_partners_locality ON partners (organization_id, locality) WHERE locality IS NOT NULL;
CREATE INDEX ix_partners_postal_code ON partners (organization_id, postal_code) WHERE postal_code IS NOT NULL;

-- ---------------------------------------------------------------------------
-- Commission rules
-- ---------------------------------------------------------------------------

-- A rule says how much commission is paid on a booking and when. Edits affect only bookings made afterwards,
-- because a commission copies the numbers it was worked out with.
CREATE TABLE commission_rules (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  name             varchar(100) NOT NULL,
  rate_percent     numeric(5,2) NOT NULL CHECK (rate_percent > 0 AND rate_percent <= 100),
  basis            varchar(15)  NOT NULL DEFAULT 'agreement_value' CHECK (basis IN ('agreement_value', 'base_price')),
  gst_percent      numeric(5,2) NOT NULL DEFAULT 0 CHECK (gst_percent >= 0 AND gst_percent <= 100),
  is_default       boolean      NOT NULL DEFAULT false,      -- the rule used when a partner has no rule of their own
  effective_from   date         NOT NULL,
  effective_to     date,                                     -- exclusive; NULL means open ended
  created_by       uuid REFERENCES users (id) ON DELETE SET NULL,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_commission_rules_period CHECK (effective_to IS NULL OR effective_to > effective_from),
  UNIQUE (project_id, name),
  UNIQUE (id, organization_id),
  UNIQUE (id, project_id, organization_id),                 -- lets empanelment pin a rule to its own project
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE
);

-- Two default rules of one project never apply on the same day. A trigger instead of an exclusion constraint, so
-- no btree_gist extension is needed; the advisory lock serialises writers of one project.
CREATE FUNCTION commission_rules_one_default() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NOT NEW.is_default THEN
    RETURN NEW;
  END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('commission_rules:' || NEW.project_id, 0));
  IF EXISTS (
    SELECT 1 FROM commission_rules r
    WHERE r.project_id = NEW.project_id AND r.is_default AND r.id <> NEW.id
      AND daterange(r.effective_from, r.effective_to, '[)') && daterange(NEW.effective_from, NEW.effective_to, '[)')
  ) THEN
    RAISE EXCEPTION 'ex_commission_rules_default_overlap: project % already has a default rule in this period',
      NEW.project_id USING ERRCODE = '23P01';
  END IF;
  RETURN NEW;
END;
$$;
CREATE TRIGGER commission_rules_one_default BEFORE INSERT OR UPDATE ON commission_rules
  FOR EACH ROW EXECUTE FUNCTION commission_rules_one_default();

-- When the commission is paid, in parts. A rule's tranches add up to exactly 100 percent.
CREATE TABLE commission_rule_tranches (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  rule_id          uuid         NOT NULL,
  seq              smallint     NOT NULL CHECK (seq > 0),
  label            varchar(80)  NOT NULL,                    -- 'On booking', 'On registration'
  trigger          varchar(20)  NOT NULL CHECK (trigger IN ('booking', 'agreement', 'registration', 'collection_percent')),
  trigger_value    numeric(5,2) CHECK (trigger_value > 0 AND trigger_value <= 100),   -- percent collected
  share_percent    numeric(5,2) NOT NULL CHECK (share_percent > 0 AND share_percent <= 100),
  CONSTRAINT ck_tranche_trigger_value CHECK ((trigger = 'collection_percent') = (trigger_value IS NOT NULL)),
  UNIQUE (rule_id, seq),
  UNIQUE (rule_id, label),
  FOREIGN KEY (rule_id, organization_id) REFERENCES commission_rules (id, organization_id) ON DELETE CASCADE
);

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
    RETURN NULL;                                              -- the rule itself was deleted
  END IF;
  SELECT COALESCE(sum(share_percent), 0) INTO total FROM commission_rule_tranches WHERE rule_id = target;
  IF total <> 100 THEN
    RAISE EXCEPTION 'ck_commission_rule_tranches_total: commission rule % tranches add up to % instead of 100',
      target, total USING ERRCODE = '23514';
  END IF;
  RETURN NULL;
END;
$$;
CREATE CONSTRAINT TRIGGER commission_rules_have_tranches AFTER INSERT ON commission_rules
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_commission_rule_tranches();
CREATE CONSTRAINT TRIGGER commission_tranches_total AFTER INSERT OR UPDATE OR DELETE ON commission_rule_tranches
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_commission_rule_tranches();

-- ---------------------------------------------------------------------------
-- Empanelment
-- ---------------------------------------------------------------------------

-- Which partners may bring leads to which projects, and on which rule. A lead or booking can name a partner only
-- if this row exists, which the database enforces.
CREATE TABLE partner_projects (
  partner_id          uuid         NOT NULL,
  project_id          uuid         NOT NULL,
  organization_id     uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  commission_rule_id  uuid,                                  -- NULL means the project's default rule
  is_active           boolean      NOT NULL DEFAULT true,
  created_by          uuid REFERENCES users (id) ON DELETE SET NULL,
  created_at          timestamptz  NOT NULL DEFAULT now(),
  PRIMARY KEY (partner_id, project_id),
  UNIQUE (partner_id, project_id, organization_id),
  FOREIGN KEY (partner_id, organization_id)         REFERENCES partners (id, organization_id) ON DELETE CASCADE,
  FOREIGN KEY (project_id, organization_id)         REFERENCES projects (id, organization_id) ON DELETE CASCADE,
  -- The rule must be one of this project's rules.
  FOREIGN KEY (commission_rule_id, project_id, organization_id)
    REFERENCES commission_rules (id, project_id, organization_id)
);
CREATE INDEX ix_partner_projects_project ON partner_projects (project_id) WHERE is_active;

-- ---------------------------------------------------------------------------
-- Changes to existing tables
-- ---------------------------------------------------------------------------

-- Attribution. A lead names the partner who brought it, set once when the lead arrives, and changed only by a
-- manager. A booking keeps the partner it was made under.
ALTER TABLE leads
  ADD COLUMN partner_id uuid,
  ADD COLUMN partner_claimed_at timestamptz,
  ADD CONSTRAINT ck_leads_partner_claim CHECK ((partner_id IS NULL) = (partner_claimed_at IS NULL)),
  ADD CONSTRAINT fk_leads_partner FOREIGN KEY (partner_id, project_id, organization_id)
    REFERENCES partner_projects (partner_id, project_id, organization_id);
CREATE INDEX ix_leads_partner ON leads (project_id, partner_id) WHERE partner_id IS NOT NULL;

ALTER TABLE bookings
  ADD COLUMN partner_id uuid,
  ADD CONSTRAINT fk_bookings_partner FOREIGN KEY (partner_id, project_id, organization_id)
    REFERENCES partner_projects (partner_id, project_id, organization_id);
CREATE INDEX ix_bookings_partner ON bookings (project_id, partner_id) WHERE partner_id IS NOT NULL;

-- Partner papers (PAN card, RERA certificate, GST certificate, signed partner agreement, bank proof) use the same
-- document store as customers.
ALTER TABLE documents ADD COLUMN partner_id uuid;
ALTER TABLE documents
  ADD CONSTRAINT fk_documents_partner FOREIGN KEY (partner_id, organization_id)
  REFERENCES partners (id, organization_id) ON DELETE RESTRICT;
ALTER TABLE documents DROP CONSTRAINT ck_documents_has_owner;
ALTER TABLE documents
  ADD CONSTRAINT ck_documents_has_owner CHECK (customer_id IS NOT NULL OR booking_id IS NOT NULL OR partner_id IS NOT NULL);
ALTER TABLE documents DROP CONSTRAINT documents_doc_type_check;
ALTER TABLE documents
  ADD CONSTRAINT documents_doc_type_check CHECK (doc_type IN (
    'kyc_pan', 'kyc_aadhaar_masked', 'kyc_address_proof', 'kyc_photo', 'kyc_passport', 'kyc_other',
    'agreement_signed', 'sale_deed', 'payment_proof', 'other',
    'partner_pan', 'partner_rera', 'partner_gst', 'partner_agreement', 'partner_bank_proof'
  ));
ALTER TABLE documents
  ADD CONSTRAINT ck_documents_partner_on_partner CHECK (doc_type NOT LIKE 'partner\_%' OR partner_id IS NOT NULL);
CREATE INDEX ix_documents_partner ON documents (partner_id, created_at DESC) WHERE partner_id IS NOT NULL AND deleted_at IS NULL;

-- ---------------------------------------------------------------------------
-- Commissions
-- ---------------------------------------------------------------------------

-- One commission per booking. The rule's numbers are copied here, so changing the rule later never changes what
-- was agreed. The amounts are computed by the database from the copied numbers.
CREATE TABLE commissions (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  booking_id       uuid         NOT NULL,
  partner_id       uuid         NOT NULL,
  rule_id          uuid         NOT NULL,
  rate_percent     numeric(5,2) NOT NULL CHECK (rate_percent > 0 AND rate_percent <= 100),
  basis            varchar(15)  NOT NULL CHECK (basis IN ('agreement_value', 'base_price')),
  gst_percent      numeric(5,2) NOT NULL CHECK (gst_percent >= 0 AND gst_percent <= 100),
  tds_percent      numeric(5,2) NOT NULL CHECK (tds_percent >= 0 AND tds_percent <= 100),
  base_amount      numeric(14,2) NOT NULL CHECK (base_amount > 0),     -- the booking amount the rate applies to
  gross_amount     numeric(14,2) GENERATED ALWAYS AS (round(base_amount * rate_percent / 100, 2)) STORED,
  gst_amount       numeric(14,2) GENERATED ALWAYS AS (round(round(base_amount * rate_percent / 100, 2) * gst_percent / 100, 2)) STORED,
  tds_amount       numeric(14,2) GENERATED ALWAYS AS (round(round(base_amount * rate_percent / 100, 2) * tds_percent / 100, 2)) STORED,
  status           varchar(10)  NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'cancelled')),
  cancelled_at     timestamptz,
  cancel_reason    varchar(300),
  version          integer      NOT NULL DEFAULT 1,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_commissions_cancelled CHECK ((status = 'cancelled') = (cancelled_at IS NOT NULL)),
  UNIQUE (booking_id),
  UNIQUE (id, organization_id),
  FOREIGN KEY (booking_id, project_id, organization_id)  REFERENCES bookings (id, project_id, organization_id) ON DELETE RESTRICT,
  FOREIGN KEY (partner_id, project_id, organization_id)  REFERENCES partner_projects (partner_id, project_id, organization_id),
  FOREIGN KEY (rule_id, organization_id)                 REFERENCES commission_rules (id, organization_id) ON DELETE RESTRICT
);
CREATE INDEX ix_commissions_partner ON commissions (partner_id, created_at DESC);
CREATE INDEX ix_commissions_project_status ON commissions (project_id, status);

-- A payable part of a commission. Money fields are the commission's amounts split by the tranche, with the last
-- part taking the rounding remainder, so the parts add up exactly (checked at commit).
-- Paying one is recorded as an expense by the finance feature, which adds expense_id to this table.
CREATE TABLE commission_installments (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  commission_id    uuid         NOT NULL,
  seq              smallint     NOT NULL CHECK (seq > 0),
  label            varchar(80)  NOT NULL,
  trigger          varchar(20)  NOT NULL CHECK (trigger IN ('booking', 'agreement', 'registration', 'collection_percent')),
  trigger_value    numeric(5,2),
  share_percent    numeric(5,2) NOT NULL CHECK (share_percent > 0 AND share_percent <= 100),
  gross_amount     numeric(14,2) NOT NULL CHECK (gross_amount >= 0),
  gst_amount       numeric(14,2) NOT NULL DEFAULT 0 CHECK (gst_amount >= 0),
  tds_amount       numeric(14,2) NOT NULL DEFAULT 0 CHECK (tds_amount >= 0),
  net_amount       numeric(14,2) GENERATED ALWAYS AS (gross_amount + gst_amount - tds_amount) STORED,
  status           varchar(10)  NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending', 'eligible', 'approved', 'paid', 'void')),
  eligible_at      timestamptz,
  approved_by      uuid REFERENCES users (id) ON DELETE SET NULL,
  approved_at      timestamptz,
  paid_by          uuid REFERENCES users (id) ON DELETE SET NULL,
  paid_at          timestamptz,
  payment_reference varchar(100),
  void_reason      varchar(300),
  -- when the booking was cancelled after this was paid: is the money recovered from the partner?
  recovery_status  varchar(10) CHECK (recovery_status IN ('due', 'recovered', 'waived')),
  recovery_note    varchar(300),
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_installments_eligible CHECK ((status IN ('eligible', 'approved', 'paid')) = (eligible_at IS NOT NULL)),
  CONSTRAINT ck_installments_approved CHECK ((status IN ('approved', 'paid')) = (approved_at IS NOT NULL)),
  CONSTRAINT ck_installments_paid CHECK ((status = 'paid') = (paid_at IS NOT NULL AND payment_reference IS NOT NULL)),
  CONSTRAINT ck_installments_void CHECK ((status = 'void') = (void_reason IS NOT NULL)),
  -- The person who approves a payout is never the person who pays it.
  CONSTRAINT ck_installments_two_people CHECK (paid_by IS NULL OR approved_by IS NULL OR paid_by <> approved_by),
  CONSTRAINT ck_installments_recovery_only_paid CHECK (recovery_status IS NULL OR status = 'paid'),
  CONSTRAINT ck_installments_tax_within_gross CHECK (tds_amount <= gross_amount + gst_amount),
  UNIQUE (commission_id, seq),
  UNIQUE (id, organization_id),
  FOREIGN KEY (commission_id, organization_id) REFERENCES commissions (id, organization_id) ON DELETE RESTRICT
);
CREATE INDEX ix_installments_commission ON commission_installments (commission_id, seq);
-- The payout queue: what is waiting for approval or payment.
CREATE INDEX ix_installments_queue ON commission_installments (status, eligible_at) WHERE status IN ('eligible', 'approved');
CREATE INDEX ix_installments_pending ON commission_installments (trigger, status) WHERE status = 'pending';

-- The installments of an active commission add up to its gross, GST and TDS amounts exactly.
CREATE FUNCTION check_commission_installment_totals() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  target uuid;
  c commissions%ROWTYPE;
  g numeric; s numeric; t numeric;
BEGIN
  IF TG_TABLE_NAME = 'commissions' THEN
    target := NEW.id;
  ELSIF TG_OP = 'DELETE' THEN
    target := OLD.commission_id;
  ELSE
    target := NEW.commission_id;
  END IF;
  SELECT * INTO c FROM commissions WHERE id = target;
  IF NOT FOUND OR c.status <> 'active' THEN
    RETURN NULL;
  END IF;
  SELECT COALESCE(sum(gross_amount), 0), COALESCE(sum(gst_amount), 0), COALESCE(sum(tds_amount), 0)
    INTO g, s, t FROM commission_installments WHERE commission_id = target;
  IF g <> c.gross_amount OR s <> c.gst_amount OR t <> c.tds_amount THEN
    RAISE EXCEPTION 'installments of commission % (% / % / %) do not add up to the commission (% / % / %)',
      target, g, s, t, c.gross_amount, c.gst_amount, c.tds_amount;
  END IF;
  RETURN NULL;
END;
$$;
CREATE CONSTRAINT TRIGGER commissions_installments_total AFTER INSERT OR UPDATE ON commissions
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_commission_installment_totals();
CREATE CONSTRAINT TRIGGER commission_installments_total AFTER INSERT OR UPDATE OR DELETE ON commission_installments
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_commission_installment_totals();

-- Append-only record of what happened to a commission.
CREATE TABLE commission_events (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  commission_id    uuid         NOT NULL,
  installment_id   uuid,
  event            varchar(20)  NOT NULL
                   CHECK (event IN ('created', 'recalculated', 'eligible', 'approved', 'paid', 'voided',
                                    'cancelled', 'reattributed', 'recovery')),
  actor_id         uuid REFERENCES users (id) ON DELETE SET NULL,
  actor_label      varchar(150) NOT NULL,                   -- 'system' for automatic eligibility
  detail           jsonb        NOT NULL DEFAULT '{}' CHECK (octet_length(detail::text) <= 4096),
  created_at       timestamptz  NOT NULL DEFAULT now(),
  FOREIGN KEY (commission_id, organization_id) REFERENCES commissions (id, organization_id) ON DELETE RESTRICT,
  FOREIGN KEY (installment_id, organization_id) REFERENCES commission_installments (id, organization_id) ON DELETE RESTRICT
);
CREATE INDEX ix_commission_events ON commission_events (commission_id, created_at DESC);

CREATE FUNCTION partners_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END;
$$;
CREATE TRIGGER commission_events_append_only BEFORE UPDATE OR DELETE ON commission_events
  FOR EACH ROW EXECUTE FUNCTION partners_append_only();

-- ---------------------------------------------------------------------------
-- Row level security (same pattern as schema/auth.sql)
-- ---------------------------------------------------------------------------
-- Enabled with a policy on organization_id = current_setting('app.org_id', true)::uuid for:
-- partner_counters, partners, commission_rules, commission_rule_tranches, partner_projects, commissions, commission_installments,
-- commission_events.
--
-- Also needed in the auth schema: add 'Partners' to audit_log.category's CHECK list.
-- Idempotency for creating a partner and for paying an installment reuses idempotency_keys from schema/auth.sql.
