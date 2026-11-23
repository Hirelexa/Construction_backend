-- Finance (payment plans, invoices, payments, expenses, investments, cash flow and P&L inputs, bank reconciliation):
-- target database schema.
--
-- Reference for review (see docs/FINANCE_REQUIREMENTS.md). This file is NOT executed by the app.
-- The source of truth is the Alembic migrations in migrations/versions; when a migration changes
-- this design, update this file in the same commit.
--
-- Depends on schema/auth.sql (organizations, users), schema/sales.sql (bookings), schema/owners.sql (documents),
-- schema/partners.sql (commission_installments), schema/marketing.sql (spend_entries, read only, for the P&L) and the
-- `projects` table with the tenant link described in schema/inventory.sql.
--
-- Money is numeric(14,2) and percentages numeric(5,2), never floating point. Totals that are shown (invoiced,
-- received, pending, overdue, cash in hand, P&L) are NOT stored: they are worked out when read. The only stored
-- running figures are invoices.received_amount and payments.allocated_amount, and the database keeps those exact.
-- These are customer invoices and the project's own books. They are not vendor invoices and not a GST return.
--
-- Built in migration 0015 (see app/modules/finance/models.py). Where the migration differs from this first
-- design, the difference is marked "built:" below. In short: invoices, payments, expenses and investments carry
-- an idempotency key and request hash (one key per organization) instead of using the shared idempotency_keys
-- table, which is not tenant scoped; the digits and hashes are varchar with checks; keyset indexes are ascending
-- (Postgres reads them backwards); every id defaults to gen_random_uuid(); the link on commission_installments is
-- not added yet, because the partner commission installments are not built; and the audit_log category list also
-- keeps Partners and Owners. A booking's schedule is locked at its first invoice, even a void one: an invoice is
-- a record and keeps pointing at its milestone (a service rule, not a database one).

-- ---------------------------------------------------------------------------
-- Numbering
-- ---------------------------------------------------------------------------

-- Invoice and receipt numbers run in a series per project and financial year, taken with one atomic upsert:
--   INSERT ... ON CONFLICT (project_id, kind, series) DO UPDATE SET last_number = finance_counters.last_number + 1
-- Voided numbers are never reused, so the record has no gaps.
CREATE TABLE finance_counters (
  project_id       uuid        NOT NULL,
  organization_id  uuid        NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  kind             varchar(10) NOT NULL CHECK (kind IN ('invoice', 'receipt')),
  series           varchar(10) NOT NULL,                    -- the financial year, '2026-27'
  last_number      bigint      NOT NULL DEFAULT 0 CHECK (last_number >= 0),
  PRIMARY KEY (project_id, kind, series),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE
);

-- ---------------------------------------------------------------------------
-- Payment plans and booking milestones
-- ---------------------------------------------------------------------------

-- A payment plan is a template: the milestones a buyer pays at, as percentages of the agreement value.
CREATE TABLE payment_plans (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  name             varchar(100) NOT NULL,
  is_default       boolean      NOT NULL DEFAULT false,
  is_active        boolean      NOT NULL DEFAULT true,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (project_id, name),
  UNIQUE (id, organization_id),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX uq_payment_plans_one_default ON payment_plans (project_id) WHERE is_default;

CREATE TABLE payment_plan_milestones (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  plan_id          uuid         NOT NULL,
  seq              smallint     NOT NULL CHECK (seq > 0),
  name             varchar(80)  NOT NULL,                   -- 'On booking', 'Foundation complete'
  percent          numeric(5,2) NOT NULL CHECK (percent > 0 AND percent <= 100),
  trigger          varchar(15)  NOT NULL
                   CHECK (trigger IN ('on_booking', 'on_agreement', 'on_registration', 'on_date', 'on_stage')),
  due_in_days      smallint     NOT NULL DEFAULT 7 CHECK (due_in_days >= 0),   -- days after the milestone is completed
  UNIQUE (plan_id, seq),
  UNIQUE (plan_id, name),
  FOREIGN KEY (plan_id, organization_id) REFERENCES payment_plans (id, organization_id) ON DELETE CASCADE
);

CREATE FUNCTION check_payment_plan_percent() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  target uuid;
  total numeric;
BEGIN
  IF TG_TABLE_NAME = 'payment_plans' THEN
    target := NEW.id;
  ELSIF TG_OP = 'DELETE' THEN
    target := OLD.plan_id;
  ELSE
    target := NEW.plan_id;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM payment_plans WHERE id = target) THEN
    RETURN NULL;
  END IF;
  SELECT COALESCE(sum(percent), 0) INTO total FROM payment_plan_milestones WHERE plan_id = target;
  IF total <> 100 THEN
    RAISE EXCEPTION 'payment plan % milestones add up to % instead of 100', target, total;
  END IF;
  RETURN NULL;
END;
$$;
CREATE CONSTRAINT TRIGGER payment_plans_have_milestones AFTER INSERT ON payment_plans
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_payment_plan_percent();
CREATE CONSTRAINT TRIGGER payment_plan_milestones_total AFTER INSERT OR UPDATE OR DELETE ON payment_plan_milestones
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_payment_plan_percent();

-- A booking's own schedule: a copy of a plan, with amounts worked out from the booking's agreement value. A later
-- change to the plan never changes a booking's schedule.
CREATE TABLE booking_milestones (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  booking_id       uuid         NOT NULL,
  seq              smallint     NOT NULL CHECK (seq > 0),
  name             varchar(80)  NOT NULL,
  percent          numeric(5,2) NOT NULL CHECK (percent > 0 AND percent <= 100),
  amount           numeric(14,2) NOT NULL CHECK (amount > 0),
  trigger          varchar(15)  NOT NULL
                   CHECK (trigger IN ('on_booking', 'on_agreement', 'on_registration', 'on_date', 'on_stage')),
  due_in_days      smallint     NOT NULL DEFAULT 7 CHECK (due_in_days >= 0),
  due_date         date,                                    -- fixed date, for on_date milestones
  completed_at     timestamptz,                             -- completing a milestone raises its invoice
  completed_by     uuid REFERENCES users (id) ON DELETE SET NULL,
  UNIQUE (booking_id, seq),
  UNIQUE (id, booking_id, organization_id),
  FOREIGN KEY (booking_id, project_id, organization_id) REFERENCES bookings (id, project_id, organization_id)
    ON DELETE RESTRICT
);
CREATE INDEX ix_booking_milestones_due ON booking_milestones (project_id, due_date) WHERE completed_at IS NULL;

-- The milestones of a live booking add up to its agreement value exactly. Checked at commit, from both sides, so
-- repricing a booking has to rewrite its schedule in the same transaction.
CREATE FUNCTION check_booking_milestone_total() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  target uuid;
  agreed numeric;
  state varchar;
  total numeric;
  cnt integer;
BEGIN
  IF TG_TABLE_NAME = 'bookings' THEN
    target := NEW.id;
  ELSIF TG_OP = 'DELETE' THEN
    target := OLD.booking_id;
  ELSE
    target := NEW.booking_id;
  END IF;
  SELECT agreement_value, status INTO agreed, state FROM bookings WHERE id = target;
  IF NOT FOUND OR state = 'cancelled' THEN
    RETURN NULL;
  END IF;
  SELECT count(*), COALESCE(sum(amount), 0) INTO cnt, total FROM booking_milestones WHERE booking_id = target;
  IF cnt > 0 AND total <> agreed THEN
    RAISE EXCEPTION 'milestones of booking % add up to % but the agreement value is %', target, total, agreed;
  END IF;
  RETURN NULL;
END;
$$;
CREATE CONSTRAINT TRIGGER booking_milestones_total AFTER INSERT OR UPDATE OR DELETE ON booking_milestones
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_booking_milestone_total();
CREATE CONSTRAINT TRIGGER bookings_milestones_total AFTER UPDATE ON bookings
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_booking_milestone_total();

-- A record that is never edited, only voided or having its running totals updated, is guarded by one function.
-- The trigger arguments are the column names that may change.
CREATE FUNCTION finance_record_frozen() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF (to_jsonb(NEW) - TG_ARGV) IS DISTINCT FROM (to_jsonb(OLD) - TG_ARGV) THEN
    RAISE EXCEPTION '% is a record and cannot be edited, void it and enter a new one', TG_TABLE_NAME;
  END IF;
  RETURN NEW;
END;
$$;

-- ---------------------------------------------------------------------------
-- Invoices
-- ---------------------------------------------------------------------------

-- A demand invoice raised to a buyer. Never edited: a wrong one is voided (with a reason, only while nothing is
-- received against it) and a new one is raised. Paid, pending and overdue are worked out from received_amount and
-- due_date, they are not stored.
CREATE TABLE invoices (
  id                uuid PRIMARY KEY,
  organization_id   uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id        uuid         NOT NULL,
  booking_id        uuid         NOT NULL,
  milestone_id      uuid,                                   -- NULL for an ad hoc invoice
  series            varchar(10)  NOT NULL,
  seq               bigint       NOT NULL CHECK (seq > 0),
  invoice_number    varchar(40)  NOT NULL,
  -- built: a repeated Idempotency-Key returns this invoice; the same key with another body is a 409.
  idempotency_key   varchar(100),
  request_hash      varchar(64),
  billed_to_name    varchar(200) NOT NULL,                  -- copied from the booking, so the paper never changes
  billed_to_address varchar(500),
  agreement_value   numeric(14,2) NOT NULL CHECK (agreement_value > 0),
  milestone_name    varchar(80),
  share_percent     numeric(5,2) CHECK (share_percent > 0 AND share_percent <= 100),
  taxable_amount    numeric(14,2) NOT NULL CHECK (taxable_amount > 0),
  tax_percent       numeric(5,2) NOT NULL DEFAULT 0 CHECK (tax_percent >= 0 AND tax_percent <= 100),
  tax_amount        numeric(14,2) GENERATED ALWAYS AS (round(taxable_amount * tax_percent / 100, 2)) STORED,
  total_amount      numeric(14,2) GENERATED ALWAYS AS (taxable_amount + round(taxable_amount * tax_percent / 100, 2)) STORED,
  received_amount   numeric(14,2) NOT NULL DEFAULT 0,        -- kept exact by the database from payment_allocations
  issued_on         date         NOT NULL,
  due_date          date         NOT NULL,
  voided_at         timestamptz,
  voided_by         uuid REFERENCES users (id) ON DELETE SET NULL,
  void_reason       varchar(300),
  created_by        uuid REFERENCES users (id) ON DELETE SET NULL,
  created_at        timestamptz  NOT NULL DEFAULT now(),
  updated_at        timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_invoices_due_after_issue CHECK (due_date >= issued_on),
  CONSTRAINT ck_invoices_received_range CHECK (received_amount >= 0 AND received_amount <= total_amount),
  CONSTRAINT ck_invoices_void_complete CHECK ((voided_at IS NULL) = (void_reason IS NULL)),
  CONSTRAINT ck_invoices_void_only_unpaid CHECK (voided_at IS NULL OR received_amount = 0),
  UNIQUE (project_id, invoice_number),
  UNIQUE (project_id, series, seq),
  UNIQUE (id, organization_id),
  UNIQUE (id, booking_id, organization_id),
  FOREIGN KEY (booking_id, project_id, organization_id)  REFERENCES bookings (id, project_id, organization_id) ON DELETE RESTRICT,
  -- the milestone belongs to the same booking
  FOREIGN KEY (milestone_id, booking_id, organization_id) REFERENCES booking_milestones (id, booking_id, organization_id)
);
-- A milestone has at most one live invoice. Voiding one lets the milestone be invoiced again.
CREATE UNIQUE INDEX uq_invoices_one_live_per_milestone ON invoices (milestone_id)
  WHERE milestone_id IS NOT NULL AND voided_at IS NULL;
CREATE INDEX ix_invoices_booking ON invoices (booking_id, due_date);
CREATE UNIQUE INDEX uq_invoices_idempotency ON invoices (organization_id, idempotency_key)
  WHERE idempotency_key IS NOT NULL;                       -- built
-- built: ascending, read backwards for ORDER BY issued_on DESC, id DESC.
CREATE INDEX ix_invoices_keyset ON invoices (project_id, issued_on, id);
-- Open and overdue lists look only at what is not fully paid.
CREATE INDEX ix_invoices_open ON invoices (project_id, due_date) WHERE voided_at IS NULL AND received_amount < total_amount;

CREATE TRIGGER invoices_frozen BEFORE UPDATE ON invoices
  FOR EACH ROW EXECUTE FUNCTION finance_record_frozen('received_amount', 'voided_at', 'voided_by', 'void_reason', 'updated_at',
                                 'tax_amount', 'total_amount');   -- generated columns are not yet computed in a BEFORE trigger

-- A reminder that was sent for an invoice. Sending is a job that writes this row.
CREATE TABLE invoice_reminders (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  invoice_id       uuid         NOT NULL,
  channel          varchar(10)  NOT NULL CHECK (channel IN ('manual', 'sms', 'email', 'whatsapp')),
  sent_by          uuid REFERENCES users (id) ON DELETE SET NULL,
  sent_at          timestamptz  NOT NULL DEFAULT now(),
  note             varchar(300),
  FOREIGN KEY (invoice_id, organization_id) REFERENCES invoices (id, organization_id) ON DELETE CASCADE
);
CREATE INDEX ix_invoice_reminders_invoice ON invoice_reminders (invoice_id, sent_at DESC);

-- ---------------------------------------------------------------------------
-- Bank accounts (needed by payments, expenses and reconciliation)
-- ---------------------------------------------------------------------------

CREATE TABLE bank_accounts (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  name             varchar(100) NOT NULL,                   -- 'Collections', 'RERA escrow'
  bank_name        varchar(100) NOT NULL,
  account_last4    varchar(4)   NOT NULL CHECK (account_last4 ~ '^[0-9]{4}$'),   -- built: the number itself is never stored
  account_type     varchar(10)  NOT NULL CHECK (account_type IN ('current', 'escrow', 'savings')),
  opening_balance  numeric(14,2) NOT NULL DEFAULT 0,        -- may be negative for an overdraft
  opening_date     date         NOT NULL,
  is_active        boolean      NOT NULL DEFAULT true,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (project_id, name),
  UNIQUE (id, organization_id),
  UNIQUE (id, project_id, organization_id),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE
);

-- ---------------------------------------------------------------------------
-- Payments
-- ---------------------------------------------------------------------------

-- Money received from a buyer against a booking, as a receipt. It can cover several invoices, or none yet (an
-- advance). A bounced or void payment stays as a record.
CREATE TABLE payments (
  id                uuid PRIMARY KEY,
  organization_id   uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id        uuid         NOT NULL,
  booking_id        uuid         NOT NULL,
  receipt_series    varchar(10)  NOT NULL,
  receipt_seq       bigint       NOT NULL CHECK (receipt_seq > 0),
  receipt_number    varchar(40)  NOT NULL,
  idempotency_key   varchar(100),                           -- built, as on invoices
  request_hash      varchar(64),
  payer_name        varchar(200) NOT NULL,
  amount            numeric(14,2) NOT NULL CHECK (amount > 0),
  mode              varchar(15)  NOT NULL
                    CHECK (mode IN ('cash', 'cheque', 'bank_transfer', 'upi', 'card', 'demand_draft', 'home_loan')),
  reference         varchar(100),                           -- cheque number, UTR, transaction id
  instrument_date   date,                                   -- the date on a cheque or draft
  received_on       date         NOT NULL,
  bank_account_id   uuid,                                   -- where it was deposited; NULL for cash in hand
  proof_document_id uuid,
  note              varchar(300),
  status            varchar(10)  NOT NULL DEFAULT 'recorded' CHECK (status IN ('recorded', 'bounced', 'void')),
  status_reason     varchar(300),
  status_changed_by uuid REFERENCES users (id) ON DELETE SET NULL,
  status_changed_at timestamptz,
  allocated_amount  numeric(14,2) NOT NULL DEFAULT 0,       -- kept exact by the database from payment_allocations
  created_by        uuid REFERENCES users (id) ON DELETE SET NULL,
  created_at        timestamptz  NOT NULL DEFAULT now(),
  updated_at        timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_payments_reference CHECK (mode = 'cash' OR reference IS NOT NULL),
  CONSTRAINT ck_payments_instrument_date CHECK (mode NOT IN ('cheque', 'demand_draft') OR instrument_date IS NOT NULL),
  CONSTRAINT ck_payments_allocated_range CHECK (allocated_amount >= 0 AND allocated_amount <= amount),
  CONSTRAINT ck_payments_status_reason CHECK (status = 'recorded' OR status_reason IS NOT NULL),
  UNIQUE (project_id, receipt_number),
  UNIQUE (project_id, receipt_series, receipt_seq),
  UNIQUE (id, organization_id),
  UNIQUE (id, booking_id, organization_id),
  FOREIGN KEY (booking_id, project_id, organization_id)      REFERENCES bookings (id, project_id, organization_id) ON DELETE RESTRICT,
  FOREIGN KEY (bank_account_id, project_id, organization_id) REFERENCES bank_accounts (id, project_id, organization_id),
  FOREIGN KEY (proof_document_id, organization_id)           REFERENCES documents (id, organization_id)
);
-- The same instrument cannot be recorded twice for a project (re-entering a cheque or UTR is the usual mistake).
CREATE UNIQUE INDEX uq_payments_reference ON payments (project_id, mode, reference, amount)
  WHERE reference IS NOT NULL AND status = 'recorded';
CREATE INDEX ix_payments_booking ON payments (booking_id, received_on DESC);
CREATE UNIQUE INDEX uq_payments_idempotency ON payments (organization_id, idempotency_key)
  WHERE idempotency_key IS NOT NULL;                       -- built
CREATE INDEX ix_payments_keyset ON payments (project_id, received_on, id);   -- built: ascending
CREATE INDEX ix_payments_unallocated ON payments (booking_id) WHERE status = 'recorded' AND allocated_amount < amount;
CREATE INDEX ix_payments_bank_date ON payments (bank_account_id, received_on) WHERE bank_account_id IS NOT NULL;

CREATE TRIGGER payments_frozen BEFORE UPDATE ON payments
  FOR EACH ROW EXECUTE FUNCTION finance_record_frozen(
    'status', 'status_reason', 'status_changed_by', 'status_changed_at', 'allocated_amount', 'note',
    'proof_document_id', 'updated_at');

-- How much of a payment goes to which invoice, always for the same booking.
CREATE TABLE payment_allocations (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  booking_id       uuid         NOT NULL,
  payment_id       uuid         NOT NULL,
  invoice_id       uuid         NOT NULL,
  amount           numeric(14,2) NOT NULL CHECK (amount > 0),
  created_by       uuid REFERENCES users (id) ON DELETE SET NULL,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  voided_at        timestamptz,
  void_reason      varchar(300),
  CONSTRAINT ck_payment_allocations_void CHECK ((voided_at IS NULL) = (void_reason IS NULL)),
  FOREIGN KEY (payment_id, booking_id, organization_id) REFERENCES payments (id, booking_id, organization_id) ON DELETE RESTRICT,
  FOREIGN KEY (invoice_id, booking_id, organization_id) REFERENCES invoices (id, booking_id, organization_id) ON DELETE RESTRICT
);
CREATE INDEX ix_payment_allocations_invoice ON payment_allocations (invoice_id) WHERE voided_at IS NULL;
CREATE INDEX ix_payment_allocations_payment ON payment_allocations (payment_id) WHERE voided_at IS NULL;

-- An allocation needs a recorded payment and a live invoice.
CREATE FUNCTION payment_allocation_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  pay_status varchar;
  inv_voided timestamptz;
BEGIN
  SELECT status INTO pay_status FROM payments WHERE id = NEW.payment_id;
  SELECT voided_at INTO inv_voided FROM invoices WHERE id = NEW.invoice_id;
  IF pay_status <> 'recorded' THEN
    RAISE EXCEPTION 'payment % is % and cannot be allocated', NEW.payment_id, pay_status;
  END IF;
  IF inv_voided IS NOT NULL THEN
    RAISE EXCEPTION 'invoice % is void', NEW.invoice_id;
  END IF;
  RETURN NEW;
END;
$$;
CREATE TRIGGER payment_allocations_guard BEFORE INSERT ON payment_allocations
  FOR EACH ROW EXECUTE FUNCTION payment_allocation_guard();

-- Keeps invoices.received_amount and payments.allocated_amount equal to the live allocations, in the same
-- statement. Over-allocating fails on the range checks above.
CREATE FUNCTION sync_allocation_totals() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  inv uuid[];
  pay uuid[];
BEGIN
  IF TG_OP = 'INSERT' THEN
    inv := ARRAY[NEW.invoice_id]; pay := ARRAY[NEW.payment_id];
  ELSIF TG_OP = 'DELETE' THEN
    inv := ARRAY[OLD.invoice_id]; pay := ARRAY[OLD.payment_id];
  ELSE
    inv := ARRAY[OLD.invoice_id, NEW.invoice_id]; pay := ARRAY[OLD.payment_id, NEW.payment_id];
  END IF;
  UPDATE invoices i SET received_amount = COALESCE(
      (SELECT sum(a.amount) FROM payment_allocations a WHERE a.invoice_id = i.id AND a.voided_at IS NULL), 0)
    WHERE i.id = ANY (inv);
  UPDATE payments p SET allocated_amount = COALESCE(
      (SELECT sum(a.amount) FROM payment_allocations a WHERE a.payment_id = p.id AND a.voided_at IS NULL), 0)
    WHERE p.id = ANY (pay);
  RETURN NULL;
END;
$$;
CREATE TRIGGER payment_allocations_sync AFTER INSERT OR UPDATE OR DELETE ON payment_allocations
  FOR EACH ROW EXECUTE FUNCTION sync_allocation_totals();

-- A payment cannot be bounced or voided while it still has live allocations. Void them first.
CREATE FUNCTION payment_status_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.status <> 'recorded' AND NEW.allocated_amount > 0 THEN
    RAISE EXCEPTION 'payment % still has % allocated, void the allocations first', NEW.id, NEW.allocated_amount;
  END IF;
  RETURN NEW;
END;
$$;
CREATE TRIGGER payments_status_guard BEFORE UPDATE OF status ON payments
  FOR EACH ROW EXECUTE FUNCTION payment_status_guard();

-- ---------------------------------------------------------------------------
-- Cancellation settlements
-- ---------------------------------------------------------------------------

-- What happens to the money received on a booking that is cancelled: how much is kept and how much is refunded.
-- A booking with money received cannot be cancelled until this exists. Refunds are expense entries linked here.
CREATE TABLE cancellation_settlements (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  booking_id       uuid         NOT NULL,
  received_amount  numeric(14,2) NOT NULL CHECK (received_amount >= 0),   -- recorded payments at the decision
  forfeited_amount numeric(14,2) NOT NULL DEFAULT 0 CHECK (forfeited_amount >= 0),
  refund_amount    numeric(14,2) GENERATED ALWAYS AS (received_amount - forfeited_amount) STORED,
  reason           varchar(300) NOT NULL,
  decided_by       uuid REFERENCES users (id) ON DELETE SET NULL,
  decided_at       timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_settlement_forfeit CHECK (forfeited_amount <= received_amount),
  UNIQUE (booking_id),
  UNIQUE (id, organization_id),
  FOREIGN KEY (booking_id, project_id, organization_id) REFERENCES bookings (id, project_id, organization_id) ON DELETE RESTRICT
);

-- ---------------------------------------------------------------------------
-- Investments, expenses and project progress
-- ---------------------------------------------------------------------------

-- Money put into the project: equity or a loan. A wrong entry is voided and re-entered.
CREATE TABLE investments (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  kind             varchar(10)  NOT NULL CHECK (kind IN ('equity', 'loan')),
  source_name      varchar(150) NOT NULL,                   -- the investor or lender
  amount           numeric(14,2) NOT NULL CHECK (amount > 0 AND amount <= 100000000000),
  invested_on      date         NOT NULL,
  interest_rate    numeric(5,2) CHECK (interest_rate >= 0 AND interest_rate <= 100),   -- loans only
  note             varchar(300),
  idempotency_key  varchar(100),                            -- built, as on invoices
  request_hash     varchar(64),
  created_by       uuid REFERENCES users (id) ON DELETE SET NULL,
  voided_at        timestamptz,
  voided_by        uuid REFERENCES users (id) ON DELETE SET NULL,
  void_reason      varchar(300),
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_investments_rate_loan_only CHECK (kind = 'loan' OR interest_rate IS NULL),
  CONSTRAINT ck_investments_void CHECK ((voided_at IS NULL) = (void_reason IS NULL)),
  UNIQUE (id, organization_id),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE
);
CREATE INDEX ix_investments_project_date ON investments (project_id, invested_on) WHERE voided_at IS NULL;
CREATE UNIQUE INDEX uq_investments_idempotency ON investments (organization_id, idempotency_key)
  WHERE idempotency_key IS NOT NULL;                       -- built
CREATE TRIGGER investments_frozen BEFORE UPDATE ON investments
  FOR EACH ROW EXECUTE FUNCTION finance_record_frozen('voided_at', 'voided_by', 'void_reason', 'note', 'updated_at');

-- Heads are data, so the P&L and the outflow chart can group by them. Marketing is not a head: marketing cost
-- is read from the spend log, and entering it here would count it twice.
CREATE TABLE expense_heads (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  name             varchar(80)  NOT NULL,
  kind             varchar(10)  NOT NULL DEFAULT 'operating' CHECK (kind IN ('operating', 'commission', 'refund', 'financing')),   -- financing: loan principal repaid, not a cost
  is_system        boolean      NOT NULL DEFAULT false,     -- 'Partner commission' and 'Customer refunds', kept by the system
  is_active        boolean      NOT NULL DEFAULT true,
  sort_order       smallint     NOT NULL DEFAULT 0,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_expense_heads_not_marketing CHECK (lower(btrim(name)) <> 'marketing'),
  UNIQUE (organization_id, name),
  UNIQUE (id, organization_id)
);

-- Money paid out by the project. Not a vendor invoice. A wrong entry is voided and re-entered.
CREATE TABLE expenses (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  head_id          uuid         NOT NULL,
  amount           numeric(14,2) NOT NULL CHECK (amount > 0 AND amount <= 100000000000),
  expense_date     date         NOT NULL,
  payee            varchar(200) NOT NULL,
  origin           varchar(10)  NOT NULL DEFAULT 'manual' CHECK (origin IN ('manual', 'commission', 'refund')),
  settlement_id    uuid,                                    -- set for a refund
  bank_account_id  uuid,                                    -- the account it was paid from; NULL for cash
  reference        varchar(100),
  note             varchar(300),
  proof_document_id uuid,                                   -- built: the column exists; the API takes no scan yet
  idempotency_key  varchar(100),                            -- built, as on invoices
  request_hash     varchar(64),
  created_by       uuid REFERENCES users (id) ON DELETE SET NULL,
  voided_at        timestamptz,
  voided_by        uuid REFERENCES users (id) ON DELETE SET NULL,
  void_reason      varchar(300),
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_expenses_refund_link CHECK ((origin = 'refund') = (settlement_id IS NOT NULL)),
  CONSTRAINT ck_expenses_void CHECK ((voided_at IS NULL) = (void_reason IS NULL)),
  UNIQUE (id, organization_id),
  FOREIGN KEY (project_id, organization_id)         REFERENCES projects (id, organization_id) ON DELETE CASCADE,
  FOREIGN KEY (head_id, organization_id)            REFERENCES expense_heads (id, organization_id),
  FOREIGN KEY (settlement_id, organization_id)      REFERENCES cancellation_settlements (id, organization_id),
  FOREIGN KEY (bank_account_id, project_id, organization_id) REFERENCES bank_accounts (id, project_id, organization_id),
  FOREIGN KEY (proof_document_id, organization_id)  REFERENCES documents (id, organization_id)
);
CREATE INDEX ix_expenses_project_date ON expenses (project_id, expense_date) WHERE voided_at IS NULL;
CREATE INDEX ix_expenses_head ON expenses (project_id, head_id, expense_date) WHERE voided_at IS NULL;
CREATE INDEX ix_expenses_keyset ON expenses (project_id, expense_date, id);   -- built: ascending
CREATE UNIQUE INDEX uq_expenses_idempotency ON expenses (organization_id, idempotency_key)
  WHERE idempotency_key IS NOT NULL;                       -- built
CREATE INDEX ix_expenses_settlement ON expenses (settlement_id) WHERE settlement_id IS NOT NULL AND voided_at IS NULL;
CREATE TRIGGER expenses_frozen BEFORE UPDATE ON expenses
  FOR EACH ROW EXECUTE FUNCTION finance_record_frozen('voided_at', 'voided_by', 'void_reason', 'note', 'proof_document_id', 'updated_at');

-- Refunds on one settlement never add up to more than the refund due.
CREATE FUNCTION check_refund_total() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  target uuid;
  due numeric;
  paid numeric;
BEGIN
  IF TG_TABLE_NAME = 'cancellation_settlements' THEN
    target := NEW.id;
  ELSIF TG_OP = 'DELETE' THEN
    target := OLD.settlement_id;
  ELSE
    target := NEW.settlement_id;
  END IF;
  IF target IS NULL THEN
    RETURN NULL;
  END IF;
  SELECT refund_amount INTO due FROM cancellation_settlements WHERE id = target;
  SELECT COALESCE(sum(amount), 0) INTO paid FROM expenses WHERE settlement_id = target AND voided_at IS NULL;
  IF due IS NOT NULL AND paid > due THEN
    RAISE EXCEPTION 'refunds % are more than the refund due % on settlement %', paid, due, target;
  END IF;
  RETURN NULL;
END;
$$;
CREATE CONSTRAINT TRIGGER expenses_refund_total AFTER INSERT OR UPDATE OR DELETE ON expenses
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_refund_total();

-- A commission payment (schema/partners.sql) is also an outflow. Paying an installment creates its expense in the
-- same transaction, and the installment points at it. Existing paid installments are backfilled in the migration.
-- built: NOT APPLIED YET. The partner commission installments are not built, so there is no table to alter. The
-- "Partner commission" expense head exists (kind commission) and the P&L already counts it; this statement and the
-- payout service are added by the migration that builds the installments.
ALTER TABLE commission_installments ADD COLUMN expense_id uuid;
ALTER TABLE commission_installments
  ADD CONSTRAINT fk_installments_expense FOREIGN KEY (expense_id, organization_id) REFERENCES expenses (id, organization_id),
  ADD CONSTRAINT uq_installments_expense UNIQUE (expense_id),
  ADD CONSTRAINT ck_installments_paid_has_expense CHECK ((status = 'paid') = (expense_id IS NOT NULL));

-- How far construction has got, as of a date. This is the input to revenue recognition, so it is recorded, not
-- guessed. Entered by finance, one value per project and date.
CREATE TABLE completion_snapshots (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  as_of            date         NOT NULL,
  percent_complete numeric(5,2) NOT NULL CHECK (percent_complete >= 0 AND percent_complete <= 100),
  note             varchar(300),
  recorded_by      uuid REFERENCES users (id) ON DELETE SET NULL,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (project_id, as_of),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE
);

-- ---------------------------------------------------------------------------
-- Bank statements and reconciliation
-- ---------------------------------------------------------------------------

CREATE TABLE bank_statements (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  bank_account_id  uuid         NOT NULL,
  period_start     date         NOT NULL,
  period_end       date         NOT NULL,
  file_name        varchar(255) NOT NULL,                   -- for display only
  sha256           varchar(64)  NOT NULL,                   -- built: varchar, not char
  line_count       integer      NOT NULL CHECK (line_count >= 0),
  uploaded_by      uuid REFERENCES users (id) ON DELETE SET NULL,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_bank_statements_period CHECK (period_end >= period_start),
  UNIQUE (bank_account_id, sha256),
  UNIQUE (id, organization_id),
  FOREIGN KEY (bank_account_id, organization_id) REFERENCES bank_accounts (id, organization_id) ON DELETE RESTRICT
);

-- One row per transaction on the statement. Exactly one of debit and credit has a value. Uploading an overlapping
-- statement does not duplicate lines: the line hash is unique per account.
CREATE TABLE bank_statement_lines (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  bank_account_id  uuid         NOT NULL,
  statement_id     uuid         NOT NULL,
  txn_date         date         NOT NULL,
  description      varchar(500) NOT NULL,
  reference        varchar(100),
  debit            numeric(14,2) NOT NULL DEFAULT 0 CHECK (debit >= 0),    -- money out of the account
  credit           numeric(14,2) NOT NULL DEFAULT 0 CHECK (credit >= 0),   -- money into the account
  balance          numeric(14,2),
  line_hash        varchar(64)  NOT NULL,                   -- built: varchar, not char
  CONSTRAINT ck_bank_lines_one_side CHECK ((debit > 0) <> (credit > 0)),
  UNIQUE (bank_account_id, line_hash),
  UNIQUE (id, organization_id),
  FOREIGN KEY (statement_id, organization_id)    REFERENCES bank_statements (id, organization_id) ON DELETE RESTRICT,
  FOREIGN KEY (bank_account_id, organization_id) REFERENCES bank_accounts (id, organization_id)
);
CREATE INDEX ix_bank_lines_account_date ON bank_statement_lines (bank_account_id, txn_date);
CREATE INDEX ix_bank_lines_statement ON bank_statement_lines (statement_id);

-- Interest credited and charges debited by the bank, recorded from a statement line. They feed cash flow and P&L.
CREATE TABLE bank_adjustments (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  bank_account_id  uuid         NOT NULL,
  kind             varchar(10)  NOT NULL CHECK (kind IN ('interest', 'charges')),
  amount           numeric(14,2) NOT NULL CHECK (amount > 0),
  adj_date         date         NOT NULL,
  note             varchar(300),
  created_by       uuid REFERENCES users (id) ON DELETE SET NULL,
  voided_at        timestamptz,
  voided_by        uuid REFERENCES users (id) ON DELETE SET NULL,
  void_reason      varchar(300),
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_bank_adjustments_void CHECK ((voided_at IS NULL) = (void_reason IS NULL)),
  UNIQUE (id, organization_id),
  FOREIGN KEY (bank_account_id, organization_id) REFERENCES bank_accounts (id, organization_id)
);
CREATE INDEX ix_bank_adjustments_account_date ON bank_adjustments (bank_account_id, adj_date) WHERE voided_at IS NULL;
CREATE TRIGGER bank_adjustments_frozen BEFORE UPDATE ON bank_adjustments
  FOR EACH ROW EXECUTE FUNCTION finance_record_frozen('voided_at', 'voided_by', 'void_reason', 'note', 'updated_at');

-- A match pairs one bank line with one book entry: a payment, an expense, or an adjustment. `suggested` is the
-- system's guess, `confirmed` is a person's decision, `rejected` records "not a match" so it is not suggested again.
CREATE TABLE reconciliation_matches (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  bank_line_id     uuid         NOT NULL,
  kind             varchar(10)  NOT NULL CHECK (kind IN ('payment', 'expense', 'adjustment')),
  payment_id       uuid,
  expense_id       uuid,
  adjustment_id    uuid,
  status           varchar(10)  NOT NULL CHECK (status IN ('suggested', 'confirmed', 'rejected')),
  confidence       smallint     CHECK (confidence BETWEEN 0 AND 100),   -- for a suggestion
  decided_by       uuid REFERENCES users (id) ON DELETE SET NULL,
  decided_at       timestamptz,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_matches_one_target CHECK (
    num_nonnulls(payment_id, expense_id, adjustment_id) = 1
    AND (kind = 'payment') = (payment_id IS NOT NULL)
    AND (kind = 'expense') = (expense_id IS NOT NULL)
    AND (kind = 'adjustment') = (adjustment_id IS NOT NULL)
  ),
  CONSTRAINT ck_matches_decided CHECK ((status = 'suggested') = (decided_at IS NULL)),
  FOREIGN KEY (bank_line_id, organization_id)  REFERENCES bank_statement_lines (id, organization_id) ON DELETE RESTRICT,
  FOREIGN KEY (payment_id, organization_id)    REFERENCES payments (id, organization_id),
  FOREIGN KEY (expense_id, organization_id)    REFERENCES expenses (id, organization_id),
  FOREIGN KEY (adjustment_id, organization_id) REFERENCES bank_adjustments (id, organization_id)
);
-- A line, and each book entry, is confirmed at most once. The same suggestion is not stored twice.
CREATE UNIQUE INDEX uq_matches_line_confirmed ON reconciliation_matches (bank_line_id) WHERE status = 'confirmed';
CREATE UNIQUE INDEX uq_matches_payment_confirmed ON reconciliation_matches (payment_id) WHERE status = 'confirmed' AND payment_id IS NOT NULL;
CREATE UNIQUE INDEX uq_matches_expense_confirmed ON reconciliation_matches (expense_id) WHERE status = 'confirmed' AND expense_id IS NOT NULL;
CREATE UNIQUE INDEX uq_matches_adjustment_confirmed ON reconciliation_matches (adjustment_id) WHERE status = 'confirmed' AND adjustment_id IS NOT NULL;
CREATE UNIQUE INDEX uq_matches_pair ON reconciliation_matches (bank_line_id, payment_id, expense_id, adjustment_id) NULLS NOT DISTINCT;
CREATE INDEX ix_matches_suggested ON reconciliation_matches (bank_line_id) WHERE status = 'suggested';

-- A confirmed match must be the same amount, on the same side, in the same account, as the bank line.
CREATE FUNCTION check_reconciliation_match() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  l bank_statement_lines%ROWTYPE;
  amt numeric;
  acct uuid;
  side varchar;
BEGIN
  IF NEW.status <> 'confirmed' THEN
    RETURN NEW;
  END IF;
  SELECT * INTO l FROM bank_statement_lines WHERE id = NEW.bank_line_id;
  IF NEW.kind = 'payment' THEN
    SELECT amount, bank_account_id, 'credit' INTO amt, acct, side FROM payments WHERE id = NEW.payment_id AND status = 'recorded';
  ELSIF NEW.kind = 'expense' THEN
    SELECT amount, bank_account_id, 'debit' INTO amt, acct, side FROM expenses WHERE id = NEW.expense_id AND voided_at IS NULL;
  ELSE
    SELECT amount, bank_account_id, CASE kind WHEN 'interest' THEN 'credit' ELSE 'debit' END
      INTO amt, acct, side FROM bank_adjustments WHERE id = NEW.adjustment_id AND voided_at IS NULL;
  END IF;
  IF amt IS NULL THEN
    RAISE EXCEPTION 'the book entry of match % is missing, void or not recorded', NEW.id;
  END IF;
  IF acct IS DISTINCT FROM l.bank_account_id THEN
    RAISE EXCEPTION 'the book entry and the bank line are in different accounts';
  END IF;
  IF (side = 'credit' AND l.credit <> amt) OR (side = 'debit' AND l.debit <> amt) THEN
    RAISE EXCEPTION 'amount % does not equal the bank line (% in, % out)', amt, l.credit, l.debit;
  END IF;
  RETURN NEW;
END;
$$;
CREATE TRIGGER reconciliation_matches_check BEFORE INSERT OR UPDATE ON reconciliation_matches
  FOR EACH ROW EXECUTE FUNCTION check_reconciliation_match();

-- ---------------------------------------------------------------------------
-- Closing a month
-- ---------------------------------------------------------------------------

-- Closing a month locks it. Once closed, no payment, expense or adjustment of that account and month, and no match
-- on a line of that month, can be added, changed, voided or removed. Reopening is a separate, audited step.
CREATE TABLE reconciliation_periods (
  id                   uuid PRIMARY KEY,
  organization_id      uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  bank_account_id      uuid         NOT NULL,
  month                date         NOT NULL,                -- the first day of the month
  status               varchar(6)   NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
  closing_book_balance numeric(14,2),
  closing_bank_balance numeric(14,2),
  closed_by            uuid REFERENCES users (id) ON DELETE SET NULL,
  closed_at            timestamptz,
  reopened_by          uuid REFERENCES users (id) ON DELETE SET NULL,
  reopened_at          timestamptz,
  reopen_reason        varchar(300),
  CONSTRAINT ck_recon_month_first_day CHECK (month = date_trunc('month', month)::date),
  CONSTRAINT ck_recon_closed CHECK ((status = 'closed') = (closed_at IS NOT NULL AND closing_book_balance IS NOT NULL
                                                           AND closing_bank_balance IS NOT NULL)),
  CONSTRAINT ck_recon_reopen CHECK ((reopened_at IS NULL) = (reopen_reason IS NULL)),
  UNIQUE (bank_account_id, month),
  FOREIGN KEY (bank_account_id, organization_id) REFERENCES bank_accounts (id, organization_id) ON DELETE RESTRICT
);

CREATE FUNCTION guard_closed_period() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  col text := CASE TG_TABLE_NAME WHEN 'payments' THEN 'received_on' WHEN 'expenses' THEN 'expense_date' ELSE 'adj_date' END;
  to_check jsonb[] := '{}';
  r jsonb;
  acct uuid;
  d date;
BEGIN
  -- the running total on a payment and the touch time may still change in a closed month
  IF TG_OP = 'UPDATE'
     AND (to_jsonb(NEW) - 'allocated_amount' - 'updated_at') IS NOT DISTINCT FROM (to_jsonb(OLD) - 'allocated_amount' - 'updated_at') THEN
    RETURN NEW;
  END IF;
  IF TG_OP <> 'INSERT' THEN
    to_check := to_check || to_jsonb(OLD);
  END IF;
  IF TG_OP <> 'DELETE' THEN
    to_check := to_check || to_jsonb(NEW);
  END IF;
  FOREACH r IN ARRAY to_check LOOP
    acct := (r ->> 'bank_account_id')::uuid;
    d := (r ->> col)::date;
    IF acct IS NOT NULL AND EXISTS (
         SELECT 1 FROM reconciliation_periods
         WHERE bank_account_id = acct AND month = date_trunc('month', d)::date AND status = 'closed') THEN
      RAISE EXCEPTION 'the month of % is closed for this bank account', d;
    END IF;
  END LOOP;
  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  RETURN NEW;
END;
$$;
CREATE TRIGGER payments_period_guard BEFORE INSERT OR UPDATE OR DELETE ON payments
  FOR EACH ROW EXECUTE FUNCTION guard_closed_period();
CREATE TRIGGER expenses_period_guard BEFORE INSERT OR UPDATE OR DELETE ON expenses
  FOR EACH ROW EXECUTE FUNCTION guard_closed_period();
CREATE TRIGGER bank_adjustments_period_guard BEFORE INSERT OR UPDATE OR DELETE ON bank_adjustments
  FOR EACH ROW EXECUTE FUNCTION guard_closed_period();

CREATE FUNCTION guard_closed_period_match() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  line_id uuid := CASE WHEN TG_OP = 'DELETE' THEN OLD.bank_line_id ELSE NEW.bank_line_id END;
  acct uuid;
  d date;
BEGIN
  SELECT bank_account_id, txn_date INTO acct, d FROM bank_statement_lines WHERE id = line_id;
  IF EXISTS (SELECT 1 FROM reconciliation_periods
             WHERE bank_account_id = acct AND month = date_trunc('month', d)::date AND status = 'closed') THEN
    RAISE EXCEPTION 'the month of % is closed for this bank account', d;
  END IF;
  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  RETURN NEW;
END;
$$;
CREATE TRIGGER reconciliation_matches_period_guard BEFORE INSERT OR UPDATE OR DELETE ON reconciliation_matches
  FOR EACH ROW EXECUTE FUNCTION guard_closed_period_match();

-- ---------------------------------------------------------------------------
-- Row level security (same pattern as schema/auth.sql)
-- ---------------------------------------------------------------------------
-- Enabled with a policy on organization_id = current_setting('app.org_id', true)::uuid for:
-- finance_counters, payment_plans, payment_plan_milestones, booking_milestones, invoices, invoice_reminders,
-- bank_accounts, payments, payment_allocations, cancellation_settlements, investments, expense_heads, expenses,
-- completion_snapshots, bank_statements, bank_statement_lines, bank_adjustments, reconciliation_matches,
-- reconciliation_periods.
--
-- Also done in migration 0015: 'Finance' added to audit_log.category's CHECK list (see schema/auth.sql), and the
-- finance permission keys renamed on existing roles (record becomes payments, reports is dropped; expenses,
-- manage and close_period are new).
-- Idempotency for raising an invoice, recording a payment, an expense and an investment is the idempotency_key and
-- request_hash columns above (not the auth idempotency_keys table).
