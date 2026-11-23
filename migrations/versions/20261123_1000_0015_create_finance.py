"""create finance: payment plans, invoices, payments, expenses, investments and bank reconciliation

Revision ID: 0015
Revises: 0014
Create Date: 2026-11-22 09:00:00

Design reference: schema/finance.sql and docs/FINANCE_REQUIREMENTS.md. Every table carries
organization_id and every parent link is a composite foreign key, so a row can never point at another
organization's parent. The rules that must hold whatever the application does are in the database:
milestone and plan totals (checked at commit), generated invoice totals, the running figures
(received and allocated, kept exact from the allocations), records that are never edited, matches that
agree with their bank line, and a closed month that cannot be changed. Row level security follows
schema/auth.sql.

Differences from schema/finance.sql: the partner commission installments do not exist yet, so the
``commission_installments.expense_id`` link is not added; invoices, payments, expenses and investments
carry an idempotency key and request hash (one key per organization) instead of using the shared
``idempotency_keys`` table, which is not tenant scoped; the account digits and hashes are varchar.
Existing roles are moved to the new finance permission keys.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT_TABLES = (
    "finance_counters",
    "payment_plans",
    "payment_plan_milestones",
    "booking_milestones",
    "invoices",
    "invoice_reminders",
    "bank_accounts",
    "payments",
    "payment_allocations",
    "cancellation_settlements",
    "investments",
    "expense_heads",
    "expenses",
    "completion_snapshots",
    "bank_statements",
    "bank_statement_lines",
    "bank_adjustments",
    "reconciliation_matches",
    "reconciliation_periods",
)

TRIGGERS = "'on_booking', 'on_agreement', 'on_registration', 'on_date', 'on_stage'"
TS = """
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now()"""
FINANCE_KEYS = (
    "finance:view",
    "finance:invoice",
    "finance:payments",
    "finance:expenses",
    "finance:manage",
    "finance:reconcile",
    "finance:close_period",
)


def upgrade() -> None:
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT ck_audit_log_category")
    op.execute(
        "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_category CHECK (category in "
        "('Roles', 'Users', 'Security', 'Inventory', 'Marketing', 'Partners', 'Owners', 'Leads', 'Sales', 'Finance'))"
    )

    # --- numbering ---------------------------------------------------------------------------
    op.execute("""
        CREATE TABLE finance_counters (
          project_id uuid NOT NULL,
          organization_id uuid NOT NULL,
          kind varchar(10) NOT NULL,
          series varchar(10) NOT NULL,
          last_number bigint NOT NULL DEFAULT 0,
          CONSTRAINT pk_finance_counters PRIMARY KEY (project_id, kind, series),
          CONSTRAINT ck_finance_counters_kind CHECK (kind IN ('invoice', 'receipt')),
          CONSTRAINT ck_finance_counters_last_number CHECK (last_number >= 0),
          CONSTRAINT fk_finance_counters_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_finance_counters_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_finance_counters_organization_id ON finance_counters (organization_id)")

    # --- payment plans and booking milestones -----------------------------------------------------
    op.execute(f"""
        CREATE TABLE payment_plans (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          name varchar(100) NOT NULL,
          is_default boolean NOT NULL DEFAULT false,
          is_active boolean NOT NULL DEFAULT true,{TS},
          CONSTRAINT pk_payment_plans PRIMARY KEY (id),
          CONSTRAINT uq_payment_plans_project_id_name UNIQUE (project_id, name),
          CONSTRAINT uq_payment_plans_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_payment_plans_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_payment_plans_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_payment_plans_organization_id ON payment_plans (organization_id)")
    op.execute(
        "CREATE UNIQUE INDEX uq_payment_plans_one_default ON payment_plans (project_id) "
        "WHERE is_default"
    )

    op.execute(f"""
        CREATE TABLE payment_plan_milestones (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          plan_id uuid NOT NULL,
          seq smallint NOT NULL,
          name varchar(80) NOT NULL,
          percent numeric(5,2) NOT NULL,
          trigger varchar(15) NOT NULL,
          due_in_days smallint NOT NULL DEFAULT 7,
          CONSTRAINT pk_payment_plan_milestones PRIMARY KEY (id),
          CONSTRAINT ck_payment_plan_milestones_seq CHECK (seq > 0),
          CONSTRAINT ck_payment_plan_milestones_percent CHECK (percent > 0 AND percent <= 100),
          CONSTRAINT ck_payment_plan_milestones_trigger CHECK (trigger IN ({TRIGGERS})),
          CONSTRAINT ck_payment_plan_milestones_due_in_days CHECK (due_in_days >= 0),
          CONSTRAINT uq_payment_plan_milestones_plan_id_seq UNIQUE (plan_id, seq),
          CONSTRAINT uq_payment_plan_milestones_plan_id_name UNIQUE (plan_id, name),
          CONSTRAINT fk_payment_plan_milestones_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_payment_plan_milestones_plan_id_payment_plans
            FOREIGN KEY (plan_id, organization_id) REFERENCES payment_plans (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX ix_payment_plan_milestones_organization_id "
        "ON payment_plan_milestones (organization_id)"
    )
    op.execute("""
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
          SELECT COALESCE(sum(percent), 0) INTO total FROM payment_plan_milestones
            WHERE plan_id = target;
          IF total <> 100 THEN
            RAISE EXCEPTION 'payment plan % milestones add up to % instead of 100', target, total;
          END IF;
          RETURN NULL;
        END;
        $$""")
    op.execute(
        "CREATE CONSTRAINT TRIGGER payment_plans_have_milestones AFTER INSERT ON payment_plans "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_payment_plan_percent()"
    )
    op.execute(
        "CREATE CONSTRAINT TRIGGER payment_plan_milestones_total "
        "AFTER INSERT OR UPDATE OR DELETE ON payment_plan_milestones "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_payment_plan_percent()"
    )

    op.execute(f"""
        CREATE TABLE booking_milestones (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          booking_id uuid NOT NULL,
          seq smallint NOT NULL,
          name varchar(80) NOT NULL,
          percent numeric(5,2) NOT NULL,
          amount numeric(14,2) NOT NULL,
          trigger varchar(15) NOT NULL,
          due_in_days smallint NOT NULL DEFAULT 7,
          due_date date,
          completed_at timestamptz,
          completed_by uuid,
          CONSTRAINT pk_booking_milestones PRIMARY KEY (id),
          CONSTRAINT ck_booking_milestones_seq CHECK (seq > 0),
          CONSTRAINT ck_booking_milestones_percent CHECK (percent > 0 AND percent <= 100),
          CONSTRAINT ck_booking_milestones_amount CHECK (amount > 0),
          CONSTRAINT ck_booking_milestones_trigger CHECK (trigger IN ({TRIGGERS})),
          CONSTRAINT ck_booking_milestones_due_in_days CHECK (due_in_days >= 0),
          CONSTRAINT uq_booking_milestones_booking_id_seq UNIQUE (booking_id, seq),
          CONSTRAINT uq_booking_milestones_id_booking_id UNIQUE (id, booking_id, organization_id),
          CONSTRAINT fk_booking_milestones_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_booking_milestones_completed_by_users
            FOREIGN KEY (completed_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_booking_milestones_booking_id_bookings
            FOREIGN KEY (booking_id, project_id, organization_id)
            REFERENCES bookings (id, project_id, organization_id) ON DELETE RESTRICT
        )""")
    op.execute(
        "CREATE INDEX ix_booking_milestones_organization_id ON booking_milestones (organization_id)"
    )
    op.execute(
        "CREATE INDEX ix_booking_milestones_due ON booking_milestones (project_id, due_date) "
        "WHERE completed_at IS NULL"
    )
    op.execute("""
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
          SELECT count(*), COALESCE(sum(amount), 0) INTO cnt, total FROM booking_milestones
            WHERE booking_id = target;
          IF cnt > 0 AND total <> agreed THEN
            RAISE EXCEPTION 'milestones of booking % add up to % but the agreement value is %',
              target, total, agreed;
          END IF;
          RETURN NULL;
        END;
        $$""")
    op.execute(
        "CREATE CONSTRAINT TRIGGER booking_milestones_total "
        "AFTER INSERT OR UPDATE OR DELETE ON booking_milestones "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_booking_milestone_total()"
    )
    op.execute(
        "CREATE CONSTRAINT TRIGGER bookings_milestones_total AFTER UPDATE ON bookings "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_booking_milestone_total()"
    )

    # A record that is never edited, only voided or having its running totals updated. The trigger
    # arguments are the columns that may change.
    op.execute("""
        CREATE FUNCTION finance_record_frozen() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF (to_jsonb(NEW) - TG_ARGV) IS DISTINCT FROM (to_jsonb(OLD) - TG_ARGV) THEN
            RAISE EXCEPTION '% is a record and cannot be edited, void it and enter a new one',
              TG_TABLE_NAME;
          END IF;
          RETURN NEW;
        END;
        $$""")

    # --- invoices --------------------------------------------------------------------------------
    op.execute(f"""
        CREATE TABLE invoices (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          booking_id uuid NOT NULL,
          milestone_id uuid,
          series varchar(10) NOT NULL,
          seq bigint NOT NULL,
          invoice_number varchar(40) NOT NULL,
          billed_to_name varchar(200) NOT NULL,
          billed_to_address varchar(500),
          agreement_value numeric(14,2) NOT NULL,
          milestone_name varchar(80),
          share_percent numeric(5,2),
          taxable_amount numeric(14,2) NOT NULL,
          tax_percent numeric(5,2) NOT NULL DEFAULT 0,
          tax_amount numeric(14,2) GENERATED ALWAYS AS
            (round(taxable_amount * tax_percent / 100, 2)) STORED,
          total_amount numeric(14,2) GENERATED ALWAYS AS
            (taxable_amount + round(taxable_amount * tax_percent / 100, 2)) STORED,
          received_amount numeric(14,2) NOT NULL DEFAULT 0,
          issued_on date NOT NULL,
          due_date date NOT NULL,
          idempotency_key varchar(100),
          request_hash varchar(64),
          voided_at timestamptz,
          voided_by uuid,
          void_reason varchar(300),
          created_by uuid,{TS},
          CONSTRAINT pk_invoices PRIMARY KEY (id),
          CONSTRAINT ck_invoices_seq CHECK (seq > 0),
          CONSTRAINT ck_invoices_agreement_value CHECK (agreement_value > 0),
          CONSTRAINT ck_invoices_share_percent CHECK (share_percent > 0 AND share_percent <= 100),
          CONSTRAINT ck_invoices_taxable_amount CHECK (taxable_amount > 0),
          CONSTRAINT ck_invoices_tax_percent CHECK (tax_percent >= 0 AND tax_percent <= 100),
          CONSTRAINT ck_invoices_due_after_issue CHECK (due_date >= issued_on),
          CONSTRAINT ck_invoices_received_range
            CHECK (received_amount >= 0 AND received_amount <= total_amount),
          CONSTRAINT ck_invoices_void_complete CHECK ((voided_at IS NULL) = (void_reason IS NULL)),
          CONSTRAINT ck_invoices_void_only_unpaid CHECK (voided_at IS NULL OR received_amount = 0),
          CONSTRAINT uq_invoices_project_id_invoice_number UNIQUE (project_id, invoice_number),
          CONSTRAINT uq_invoices_project_id_series UNIQUE (project_id, series, seq),
          CONSTRAINT uq_invoices_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT uq_invoices_id_booking_id UNIQUE (id, booking_id, organization_id),
          CONSTRAINT fk_invoices_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_invoices_voided_by_users
            FOREIGN KEY (voided_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_invoices_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_invoices_booking_id_bookings
            FOREIGN KEY (booking_id, project_id, organization_id)
            REFERENCES bookings (id, project_id, organization_id) ON DELETE RESTRICT,
          CONSTRAINT fk_invoices_milestone_id_booking_milestones
            FOREIGN KEY (milestone_id, booking_id, organization_id)
            REFERENCES booking_milestones (id, booking_id, organization_id)
        )""")
    op.execute("CREATE INDEX ix_invoices_organization_id ON invoices (organization_id)")
    op.execute(
        "CREATE UNIQUE INDEX uq_invoices_one_live_per_milestone ON invoices (milestone_id) "
        "WHERE milestone_id IS NOT NULL AND voided_at IS NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_invoices_idempotency ON invoices (organization_id, idempotency_key) "
        "WHERE idempotency_key IS NOT NULL"
    )
    op.execute("CREATE INDEX ix_invoices_booking ON invoices (booking_id, due_date)")
    op.execute("CREATE INDEX ix_invoices_keyset ON invoices (project_id, issued_on, id)")
    op.execute(
        "CREATE INDEX ix_invoices_open ON invoices (project_id, due_date) "
        "WHERE voided_at IS NULL AND received_amount < total_amount"
    )
    op.execute(
        "CREATE TRIGGER invoices_frozen BEFORE UPDATE ON invoices FOR EACH ROW EXECUTE FUNCTION "
        "finance_record_frozen('received_amount', 'voided_at', 'voided_by', 'void_reason', "
        "'updated_at', 'tax_amount', 'total_amount')"
    )

    op.execute("""
        CREATE TABLE invoice_reminders (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          invoice_id uuid NOT NULL,
          channel varchar(10) NOT NULL,
          sent_by uuid,
          sent_at timestamptz NOT NULL DEFAULT now(),
          note varchar(300),
          CONSTRAINT pk_invoice_reminders PRIMARY KEY (id),
          CONSTRAINT ck_invoice_reminders_channel
            CHECK (channel IN ('manual', 'sms', 'email', 'whatsapp')),
          CONSTRAINT fk_invoice_reminders_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_invoice_reminders_sent_by_users
            FOREIGN KEY (sent_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_invoice_reminders_invoice_id_invoices
            FOREIGN KEY (invoice_id, organization_id) REFERENCES invoices (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX ix_invoice_reminders_organization_id ON invoice_reminders (organization_id)"
    )
    op.execute("CREATE INDEX ix_invoice_reminders_invoice ON invoice_reminders (invoice_id, sent_at)")

    # --- bank accounts ----------------------------------------------------------------------------
    op.execute(f"""
        CREATE TABLE bank_accounts (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          name varchar(100) NOT NULL,
          bank_name varchar(100) NOT NULL,
          account_last4 varchar(4) NOT NULL,
          account_type varchar(10) NOT NULL,
          opening_balance numeric(14,2) NOT NULL DEFAULT 0,
          opening_date date NOT NULL,
          is_active boolean NOT NULL DEFAULT true,{TS},
          CONSTRAINT pk_bank_accounts PRIMARY KEY (id),
          CONSTRAINT ck_bank_accounts_last4 CHECK (account_last4 ~ '^[0-9]{{4}}$'),
          CONSTRAINT ck_bank_accounts_type CHECK (account_type IN ('current', 'escrow', 'savings')),
          CONSTRAINT uq_bank_accounts_project_id_name UNIQUE (project_id, name),
          CONSTRAINT uq_bank_accounts_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT uq_bank_accounts_id_project_id UNIQUE (id, project_id, organization_id),
          CONSTRAINT fk_bank_accounts_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_bank_accounts_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_bank_accounts_organization_id ON bank_accounts (organization_id)")

    # --- payments --------------------------------------------------------------------------------
    op.execute(f"""
        CREATE TABLE payments (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          booking_id uuid NOT NULL,
          receipt_series varchar(10) NOT NULL,
          receipt_seq bigint NOT NULL,
          receipt_number varchar(40) NOT NULL,
          payer_name varchar(200) NOT NULL,
          amount numeric(14,2) NOT NULL,
          mode varchar(15) NOT NULL,
          reference varchar(100),
          instrument_date date,
          received_on date NOT NULL,
          bank_account_id uuid,
          proof_document_id uuid,
          note varchar(300),
          status varchar(10) NOT NULL DEFAULT 'recorded',
          status_reason varchar(300),
          status_changed_by uuid,
          status_changed_at timestamptz,
          allocated_amount numeric(14,2) NOT NULL DEFAULT 0,
          idempotency_key varchar(100),
          request_hash varchar(64),
          created_by uuid,{TS},
          CONSTRAINT pk_payments PRIMARY KEY (id),
          CONSTRAINT ck_payments_receipt_seq CHECK (receipt_seq > 0),
          CONSTRAINT ck_payments_amount CHECK (amount > 0),
          CONSTRAINT ck_payments_mode CHECK (mode IN
            ('cash', 'cheque', 'bank_transfer', 'upi', 'card', 'demand_draft', 'home_loan')),
          CONSTRAINT ck_payments_status CHECK (status IN ('recorded', 'bounced', 'void')),
          CONSTRAINT ck_payments_reference CHECK (mode = 'cash' OR reference IS NOT NULL),
          CONSTRAINT ck_payments_instrument_date
            CHECK (mode NOT IN ('cheque', 'demand_draft') OR instrument_date IS NOT NULL),
          CONSTRAINT ck_payments_allocated_range
            CHECK (allocated_amount >= 0 AND allocated_amount <= amount),
          CONSTRAINT ck_payments_status_reason CHECK (status = 'recorded' OR status_reason IS NOT NULL),
          CONSTRAINT uq_payments_project_id_receipt_number UNIQUE (project_id, receipt_number),
          CONSTRAINT uq_payments_project_id_receipt_series UNIQUE (project_id, receipt_series, receipt_seq),
          CONSTRAINT uq_payments_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT uq_payments_id_booking_id UNIQUE (id, booking_id, organization_id),
          CONSTRAINT fk_payments_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_payments_status_changed_by_users
            FOREIGN KEY (status_changed_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_payments_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_payments_booking_id_bookings
            FOREIGN KEY (booking_id, project_id, organization_id)
            REFERENCES bookings (id, project_id, organization_id) ON DELETE RESTRICT,
          CONSTRAINT fk_payments_bank_account_id_bank_accounts
            FOREIGN KEY (bank_account_id, project_id, organization_id)
            REFERENCES bank_accounts (id, project_id, organization_id),
          CONSTRAINT fk_payments_proof_document_id_documents
            FOREIGN KEY (proof_document_id, organization_id) REFERENCES documents (id, organization_id)
        )""")
    op.execute("CREATE INDEX ix_payments_organization_id ON payments (organization_id)")
    op.execute(
        "CREATE UNIQUE INDEX uq_payments_reference ON payments (project_id, mode, reference, amount) "
        "WHERE reference IS NOT NULL AND status = 'recorded'"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_payments_idempotency ON payments (organization_id, idempotency_key) "
        "WHERE idempotency_key IS NOT NULL"
    )
    op.execute("CREATE INDEX ix_payments_booking ON payments (booking_id, received_on)")
    op.execute("CREATE INDEX ix_payments_keyset ON payments (project_id, received_on, id)")
    op.execute(
        "CREATE INDEX ix_payments_unallocated ON payments (booking_id) "
        "WHERE status = 'recorded' AND allocated_amount < amount"
    )
    op.execute(
        "CREATE INDEX ix_payments_bank_date ON payments (bank_account_id, received_on) "
        "WHERE bank_account_id IS NOT NULL"
    )
    op.execute(
        "CREATE TRIGGER payments_frozen BEFORE UPDATE ON payments FOR EACH ROW EXECUTE FUNCTION "
        "finance_record_frozen('status', 'status_reason', 'status_changed_by', 'status_changed_at', "
        "'allocated_amount', 'note', 'proof_document_id', 'updated_at')"
    )

    op.execute("""
        CREATE TABLE payment_allocations (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          booking_id uuid NOT NULL,
          payment_id uuid NOT NULL,
          invoice_id uuid NOT NULL,
          amount numeric(14,2) NOT NULL,
          created_by uuid,
          created_at timestamptz NOT NULL DEFAULT now(),
          voided_at timestamptz,
          void_reason varchar(300),
          CONSTRAINT pk_payment_allocations PRIMARY KEY (id),
          CONSTRAINT ck_payment_allocations_amount CHECK (amount > 0),
          CONSTRAINT ck_payment_allocations_void CHECK ((voided_at IS NULL) = (void_reason IS NULL)),
          CONSTRAINT fk_payment_allocations_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_payment_allocations_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_payment_allocations_payment_id_payments
            FOREIGN KEY (payment_id, booking_id, organization_id)
            REFERENCES payments (id, booking_id, organization_id) ON DELETE RESTRICT,
          CONSTRAINT fk_payment_allocations_invoice_id_invoices
            FOREIGN KEY (invoice_id, booking_id, organization_id)
            REFERENCES invoices (id, booking_id, organization_id) ON DELETE RESTRICT
        )""")
    op.execute(
        "CREATE INDEX ix_payment_allocations_organization_id ON payment_allocations (organization_id)"
    )
    op.execute(
        "CREATE INDEX ix_payment_allocations_invoice ON payment_allocations (invoice_id) "
        "WHERE voided_at IS NULL"
    )
    op.execute(
        "CREATE INDEX ix_payment_allocations_payment ON payment_allocations (payment_id) "
        "WHERE voided_at IS NULL"
    )
    op.execute("""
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
        $$""")
    op.execute(
        "CREATE TRIGGER payment_allocations_guard BEFORE INSERT ON payment_allocations "
        "FOR EACH ROW EXECUTE FUNCTION payment_allocation_guard()"
    )
    op.execute("""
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
            inv := ARRAY[OLD.invoice_id, NEW.invoice_id];
            pay := ARRAY[OLD.payment_id, NEW.payment_id];
          END IF;
          UPDATE invoices i SET received_amount = COALESCE(
              (SELECT sum(a.amount) FROM payment_allocations a
                WHERE a.invoice_id = i.id AND a.voided_at IS NULL), 0)
            WHERE i.id = ANY (inv);
          UPDATE payments p SET allocated_amount = COALESCE(
              (SELECT sum(a.amount) FROM payment_allocations a
                WHERE a.payment_id = p.id AND a.voided_at IS NULL), 0)
            WHERE p.id = ANY (pay);
          RETURN NULL;
        END;
        $$""")
    op.execute(
        "CREATE TRIGGER payment_allocations_sync AFTER INSERT OR UPDATE OR DELETE "
        "ON payment_allocations FOR EACH ROW EXECUTE FUNCTION sync_allocation_totals()"
    )
    op.execute("""
        CREATE FUNCTION payment_status_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.status <> 'recorded' AND NEW.allocated_amount > 0 THEN
            RAISE EXCEPTION 'payment % still has % allocated, void the allocations first',
              NEW.id, NEW.allocated_amount;
          END IF;
          RETURN NEW;
        END;
        $$""")
    op.execute(
        "CREATE TRIGGER payments_status_guard BEFORE UPDATE OF status ON payments "
        "FOR EACH ROW EXECUTE FUNCTION payment_status_guard()"
    )

    # --- cancellation settlements ---------------------------------------------------------------
    op.execute("""
        CREATE TABLE cancellation_settlements (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          booking_id uuid NOT NULL,
          received_amount numeric(14,2) NOT NULL,
          forfeited_amount numeric(14,2) NOT NULL DEFAULT 0,
          refund_amount numeric(14,2) GENERATED ALWAYS AS (received_amount - forfeited_amount) STORED,
          reason varchar(300) NOT NULL,
          decided_by uuid,
          decided_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_cancellation_settlements PRIMARY KEY (id),
          CONSTRAINT ck_cancellation_settlements_received CHECK (received_amount >= 0),
          CONSTRAINT ck_cancellation_settlements_forfeited CHECK (forfeited_amount >= 0),
          CONSTRAINT ck_settlement_forfeit CHECK (forfeited_amount <= received_amount),
          CONSTRAINT uq_cancellation_settlements_booking_id UNIQUE (booking_id),
          CONSTRAINT uq_cancellation_settlements_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_cancellation_settlements_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_cancellation_settlements_decided_by_users
            FOREIGN KEY (decided_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_cancellation_settlements_booking_id_bookings
            FOREIGN KEY (booking_id, project_id, organization_id)
            REFERENCES bookings (id, project_id, organization_id) ON DELETE RESTRICT
        )""")
    op.execute(
        "CREATE INDEX ix_cancellation_settlements_organization_id "
        "ON cancellation_settlements (organization_id)"
    )

    # --- investments, expense heads and expenses -------------------------------------------------
    op.execute(f"""
        CREATE TABLE investments (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          kind varchar(10) NOT NULL,
          source_name varchar(150) NOT NULL,
          amount numeric(14,2) NOT NULL,
          invested_on date NOT NULL,
          interest_rate numeric(5,2),
          note varchar(300),
          idempotency_key varchar(100),
          request_hash varchar(64),
          created_by uuid,
          voided_at timestamptz,
          voided_by uuid,
          void_reason varchar(300),{TS},
          CONSTRAINT pk_investments PRIMARY KEY (id),
          CONSTRAINT ck_investments_kind CHECK (kind IN ('equity', 'loan')),
          CONSTRAINT ck_investments_amount CHECK (amount > 0 AND amount <= 100000000000),
          CONSTRAINT ck_investments_interest_rate CHECK (interest_rate >= 0 AND interest_rate <= 100),
          CONSTRAINT ck_investments_rate_loan_only CHECK (kind = 'loan' OR interest_rate IS NULL),
          CONSTRAINT ck_investments_void CHECK ((voided_at IS NULL) = (void_reason IS NULL)),
          CONSTRAINT uq_investments_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_investments_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_investments_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_investments_voided_by_users
            FOREIGN KEY (voided_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_investments_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_investments_organization_id ON investments (organization_id)")
    op.execute(
        "CREATE INDEX ix_investments_project_date ON investments (project_id, invested_on) "
        "WHERE voided_at IS NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_investments_idempotency ON investments "
        "(organization_id, idempotency_key) WHERE idempotency_key IS NOT NULL"
    )
    op.execute(
        "CREATE TRIGGER investments_frozen BEFORE UPDATE ON investments FOR EACH ROW EXECUTE "
        "FUNCTION finance_record_frozen('voided_at', 'voided_by', 'void_reason', 'note', 'updated_at')"
    )

    op.execute("""
        CREATE TABLE expense_heads (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          name varchar(80) NOT NULL,
          kind varchar(10) NOT NULL DEFAULT 'operating',
          is_system boolean NOT NULL DEFAULT false,
          is_active boolean NOT NULL DEFAULT true,
          sort_order smallint NOT NULL DEFAULT 0,
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_expense_heads PRIMARY KEY (id),
          CONSTRAINT ck_expense_heads_kind
            CHECK (kind IN ('operating', 'commission', 'refund', 'financing')),
          CONSTRAINT ck_expense_heads_not_marketing CHECK (lower(btrim(name)) <> 'marketing'),
          CONSTRAINT uq_expense_heads_organization_id_name UNIQUE (organization_id, name),
          CONSTRAINT uq_expense_heads_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_expense_heads_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_expense_heads_organization_id ON expense_heads (organization_id)")

    op.execute(f"""
        CREATE TABLE expenses (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          head_id uuid NOT NULL,
          amount numeric(14,2) NOT NULL,
          expense_date date NOT NULL,
          payee varchar(200) NOT NULL,
          origin varchar(10) NOT NULL DEFAULT 'manual',
          settlement_id uuid,
          bank_account_id uuid,
          reference varchar(100),
          note varchar(300),
          proof_document_id uuid,
          idempotency_key varchar(100),
          request_hash varchar(64),
          created_by uuid,
          voided_at timestamptz,
          voided_by uuid,
          void_reason varchar(300),{TS},
          CONSTRAINT pk_expenses PRIMARY KEY (id),
          CONSTRAINT ck_expenses_amount CHECK (amount > 0 AND amount <= 100000000000),
          CONSTRAINT ck_expenses_origin CHECK (origin IN ('manual', 'commission', 'refund')),
          CONSTRAINT ck_expenses_refund_link CHECK ((origin = 'refund') = (settlement_id IS NOT NULL)),
          CONSTRAINT ck_expenses_void CHECK ((voided_at IS NULL) = (void_reason IS NULL)),
          CONSTRAINT uq_expenses_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_expenses_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_expenses_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_expenses_voided_by_users
            FOREIGN KEY (voided_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_expenses_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_expenses_head_id_expense_heads
            FOREIGN KEY (head_id, organization_id) REFERENCES expense_heads (id, organization_id),
          CONSTRAINT fk_expenses_settlement_id_cancellation_settlements
            FOREIGN KEY (settlement_id, organization_id)
            REFERENCES cancellation_settlements (id, organization_id),
          CONSTRAINT fk_expenses_bank_account_id_bank_accounts
            FOREIGN KEY (bank_account_id, project_id, organization_id)
            REFERENCES bank_accounts (id, project_id, organization_id),
          CONSTRAINT fk_expenses_proof_document_id_documents
            FOREIGN KEY (proof_document_id, organization_id) REFERENCES documents (id, organization_id)
        )""")
    op.execute("CREATE INDEX ix_expenses_organization_id ON expenses (organization_id)")
    op.execute(
        "CREATE INDEX ix_expenses_project_date ON expenses (project_id, expense_date) "
        "WHERE voided_at IS NULL"
    )
    op.execute(
        "CREATE INDEX ix_expenses_head ON expenses (project_id, head_id, expense_date) "
        "WHERE voided_at IS NULL"
    )
    op.execute("CREATE INDEX ix_expenses_keyset ON expenses (project_id, expense_date, id)")
    op.execute(
        "CREATE INDEX ix_expenses_settlement ON expenses (settlement_id) "
        "WHERE settlement_id IS NOT NULL AND voided_at IS NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_expenses_idempotency ON expenses (organization_id, idempotency_key) "
        "WHERE idempotency_key IS NOT NULL"
    )
    op.execute(
        "CREATE TRIGGER expenses_frozen BEFORE UPDATE ON expenses FOR EACH ROW EXECUTE FUNCTION "
        "finance_record_frozen('voided_at', 'voided_by', 'void_reason', 'note', "
        "'proof_document_id', 'updated_at')"
    )
    op.execute("""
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
          SELECT COALESCE(sum(amount), 0) INTO paid FROM expenses
            WHERE settlement_id = target AND voided_at IS NULL;
          IF due IS NOT NULL AND paid > due THEN
            RAISE EXCEPTION 'refunds % are more than the refund due % on settlement %',
              paid, due, target;
          END IF;
          RETURN NULL;
        END;
        $$""")
    op.execute(
        "CREATE CONSTRAINT TRIGGER expenses_refund_total AFTER INSERT OR UPDATE OR DELETE "
        "ON expenses DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_refund_total()"
    )

    op.execute("""
        CREATE TABLE completion_snapshots (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          as_of date NOT NULL,
          percent_complete numeric(5,2) NOT NULL,
          note varchar(300),
          recorded_by uuid,
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_completion_snapshots PRIMARY KEY (id),
          CONSTRAINT ck_completion_snapshots_percent
            CHECK (percent_complete >= 0 AND percent_complete <= 100),
          CONSTRAINT uq_completion_snapshots_project_id_as_of UNIQUE (project_id, as_of),
          CONSTRAINT fk_completion_snapshots_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_completion_snapshots_recorded_by_users
            FOREIGN KEY (recorded_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_completion_snapshots_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX ix_completion_snapshots_organization_id ON completion_snapshots (organization_id)"
    )

    # --- bank statements and reconciliation --------------------------------------------------------
    op.execute("""
        CREATE TABLE bank_statements (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          bank_account_id uuid NOT NULL,
          period_start date NOT NULL,
          period_end date NOT NULL,
          file_name varchar(255) NOT NULL,
          sha256 varchar(64) NOT NULL,
          line_count integer NOT NULL,
          uploaded_by uuid,
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_bank_statements PRIMARY KEY (id),
          CONSTRAINT ck_bank_statements_line_count CHECK (line_count >= 0),
          CONSTRAINT ck_bank_statements_period CHECK (period_end >= period_start),
          CONSTRAINT uq_bank_statements_bank_account_id_sha256 UNIQUE (bank_account_id, sha256),
          CONSTRAINT uq_bank_statements_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_bank_statements_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_bank_statements_uploaded_by_users
            FOREIGN KEY (uploaded_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_bank_statements_bank_account_id_bank_accounts
            FOREIGN KEY (bank_account_id, organization_id)
            REFERENCES bank_accounts (id, organization_id) ON DELETE RESTRICT
        )""")
    op.execute("CREATE INDEX ix_bank_statements_organization_id ON bank_statements (organization_id)")

    op.execute("""
        CREATE TABLE bank_statement_lines (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          bank_account_id uuid NOT NULL,
          statement_id uuid NOT NULL,
          txn_date date NOT NULL,
          description varchar(500) NOT NULL,
          reference varchar(100),
          debit numeric(14,2) NOT NULL DEFAULT 0,
          credit numeric(14,2) NOT NULL DEFAULT 0,
          balance numeric(14,2),
          line_hash varchar(64) NOT NULL,
          CONSTRAINT pk_bank_statement_lines PRIMARY KEY (id),
          CONSTRAINT ck_bank_statement_lines_debit CHECK (debit >= 0),
          CONSTRAINT ck_bank_statement_lines_credit CHECK (credit >= 0),
          CONSTRAINT ck_bank_lines_one_side CHECK ((debit > 0) <> (credit > 0)),
          CONSTRAINT uq_bank_statement_lines_bank_account_id_line_hash
            UNIQUE (bank_account_id, line_hash),
          CONSTRAINT uq_bank_statement_lines_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_bank_statement_lines_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_bank_statement_lines_statement_id_bank_statements
            FOREIGN KEY (statement_id, organization_id)
            REFERENCES bank_statements (id, organization_id) ON DELETE RESTRICT,
          CONSTRAINT fk_bank_statement_lines_bank_account_id_bank_accounts
            FOREIGN KEY (bank_account_id, organization_id)
            REFERENCES bank_accounts (id, organization_id)
        )""")
    op.execute(
        "CREATE INDEX ix_bank_statement_lines_organization_id ON bank_statement_lines (organization_id)"
    )
    op.execute(
        "CREATE INDEX ix_bank_lines_account_date ON bank_statement_lines (bank_account_id, txn_date)"
    )
    op.execute("CREATE INDEX ix_bank_lines_statement ON bank_statement_lines (statement_id)")

    op.execute(f"""
        CREATE TABLE bank_adjustments (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          bank_account_id uuid NOT NULL,
          kind varchar(10) NOT NULL,
          amount numeric(14,2) NOT NULL,
          adj_date date NOT NULL,
          note varchar(300),
          created_by uuid,
          voided_at timestamptz,
          voided_by uuid,
          void_reason varchar(300),{TS},
          CONSTRAINT pk_bank_adjustments PRIMARY KEY (id),
          CONSTRAINT ck_bank_adjustments_kind CHECK (kind IN ('interest', 'charges')),
          CONSTRAINT ck_bank_adjustments_amount CHECK (amount > 0),
          CONSTRAINT ck_bank_adjustments_void CHECK ((voided_at IS NULL) = (void_reason IS NULL)),
          CONSTRAINT uq_bank_adjustments_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_bank_adjustments_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_bank_adjustments_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_bank_adjustments_voided_by_users
            FOREIGN KEY (voided_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_bank_adjustments_bank_account_id_bank_accounts
            FOREIGN KEY (bank_account_id, organization_id)
            REFERENCES bank_accounts (id, organization_id)
        )""")
    op.execute("CREATE INDEX ix_bank_adjustments_organization_id ON bank_adjustments (organization_id)")
    op.execute(
        "CREATE INDEX ix_bank_adjustments_account_date ON bank_adjustments (bank_account_id, adj_date) "
        "WHERE voided_at IS NULL"
    )
    op.execute(
        "CREATE TRIGGER bank_adjustments_frozen BEFORE UPDATE ON bank_adjustments FOR EACH ROW "
        "EXECUTE FUNCTION finance_record_frozen('voided_at', 'voided_by', 'void_reason', 'note', "
        "'updated_at')"
    )

    op.execute("""
        CREATE TABLE reconciliation_matches (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          bank_line_id uuid NOT NULL,
          kind varchar(10) NOT NULL,
          payment_id uuid,
          expense_id uuid,
          adjustment_id uuid,
          status varchar(10) NOT NULL,
          confidence smallint,
          decided_by uuid,
          decided_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_reconciliation_matches PRIMARY KEY (id),
          CONSTRAINT ck_reconciliation_matches_kind CHECK (kind IN ('payment', 'expense', 'adjustment')),
          CONSTRAINT ck_reconciliation_matches_status
            CHECK (status IN ('suggested', 'confirmed', 'rejected')),
          CONSTRAINT ck_reconciliation_matches_confidence CHECK (confidence BETWEEN 0 AND 100),
          CONSTRAINT ck_matches_one_target CHECK (
            num_nonnulls(payment_id, expense_id, adjustment_id) = 1
            AND (kind = 'payment') = (payment_id IS NOT NULL)
            AND (kind = 'expense') = (expense_id IS NOT NULL)
            AND (kind = 'adjustment') = (adjustment_id IS NOT NULL)),
          CONSTRAINT ck_matches_decided CHECK ((status = 'suggested') = (decided_at IS NULL)),
          CONSTRAINT fk_reconciliation_matches_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_reconciliation_matches_decided_by_users
            FOREIGN KEY (decided_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_reconciliation_matches_bank_line_id_bank_statement_lines
            FOREIGN KEY (bank_line_id, organization_id)
            REFERENCES bank_statement_lines (id, organization_id) ON DELETE RESTRICT,
          CONSTRAINT fk_reconciliation_matches_payment_id_payments
            FOREIGN KEY (payment_id, organization_id) REFERENCES payments (id, organization_id),
          CONSTRAINT fk_reconciliation_matches_expense_id_expenses
            FOREIGN KEY (expense_id, organization_id) REFERENCES expenses (id, organization_id),
          CONSTRAINT fk_reconciliation_matches_adjustment_id_bank_adjustments
            FOREIGN KEY (adjustment_id, organization_id)
            REFERENCES bank_adjustments (id, organization_id)
        )""")
    op.execute(
        "CREATE INDEX ix_reconciliation_matches_organization_id ON reconciliation_matches (organization_id)"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_matches_line_confirmed ON reconciliation_matches (bank_line_id) "
        "WHERE status = 'confirmed'"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_matches_payment_confirmed ON reconciliation_matches (payment_id) "
        "WHERE status = 'confirmed' AND payment_id IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_matches_expense_confirmed ON reconciliation_matches (expense_id) "
        "WHERE status = 'confirmed' AND expense_id IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_matches_adjustment_confirmed ON reconciliation_matches "
        "(adjustment_id) WHERE status = 'confirmed' AND adjustment_id IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_matches_pair ON reconciliation_matches "
        "(bank_line_id, payment_id, expense_id, adjustment_id) NULLS NOT DISTINCT"
    )
    op.execute(
        "CREATE INDEX ix_matches_suggested ON reconciliation_matches (bank_line_id) "
        "WHERE status = 'suggested'"
    )
    op.execute("""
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
            SELECT amount, bank_account_id, 'credit' INTO amt, acct, side
              FROM payments WHERE id = NEW.payment_id AND status = 'recorded';
          ELSIF NEW.kind = 'expense' THEN
            SELECT amount, bank_account_id, 'debit' INTO amt, acct, side
              FROM expenses WHERE id = NEW.expense_id AND voided_at IS NULL;
          ELSE
            SELECT amount, bank_account_id, CASE kind WHEN 'interest' THEN 'credit' ELSE 'debit' END
              INTO amt, acct, side FROM bank_adjustments
              WHERE id = NEW.adjustment_id AND voided_at IS NULL;
          END IF;
          IF amt IS NULL THEN
            RAISE EXCEPTION 'the book entry of match % is missing, void or not recorded', NEW.id;
          END IF;
          IF acct IS DISTINCT FROM l.bank_account_id THEN
            RAISE EXCEPTION 'the book entry and the bank line are in different accounts';
          END IF;
          IF (side = 'credit' AND l.credit <> amt) OR (side = 'debit' AND l.debit <> amt) THEN
            RAISE EXCEPTION 'amount % does not equal the bank line (% in, % out)',
              amt, l.credit, l.debit;
          END IF;
          RETURN NEW;
        END;
        $$""")
    op.execute(
        "CREATE TRIGGER reconciliation_matches_check BEFORE INSERT OR UPDATE ON "
        "reconciliation_matches FOR EACH ROW EXECUTE FUNCTION check_reconciliation_match()"
    )

    # --- closing a month -----------------------------------------------------------------------------
    op.execute("""
        CREATE TABLE reconciliation_periods (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          bank_account_id uuid NOT NULL,
          month date NOT NULL,
          status varchar(6) NOT NULL DEFAULT 'open',
          closing_book_balance numeric(14,2),
          closing_bank_balance numeric(14,2),
          closed_by uuid,
          closed_at timestamptz,
          reopened_by uuid,
          reopened_at timestamptz,
          reopen_reason varchar(300),
          CONSTRAINT pk_reconciliation_periods PRIMARY KEY (id),
          CONSTRAINT ck_reconciliation_periods_status CHECK (status IN ('open', 'closed')),
          CONSTRAINT ck_recon_month_first_day CHECK (month = date_trunc('month', month)::date),
          CONSTRAINT ck_recon_closed CHECK ((status = 'closed') = (closed_at IS NOT NULL
            AND closing_book_balance IS NOT NULL AND closing_bank_balance IS NOT NULL)),
          CONSTRAINT ck_recon_reopen CHECK ((reopened_at IS NULL) = (reopen_reason IS NULL)),
          CONSTRAINT uq_reconciliation_periods_bank_account_id_month UNIQUE (bank_account_id, month),
          CONSTRAINT fk_reconciliation_periods_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_reconciliation_periods_closed_by_users
            FOREIGN KEY (closed_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_reconciliation_periods_reopened_by_users
            FOREIGN KEY (reopened_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_reconciliation_periods_bank_account_id_bank_accounts
            FOREIGN KEY (bank_account_id, organization_id)
            REFERENCES bank_accounts (id, organization_id) ON DELETE RESTRICT
        )""")
    op.execute(
        "CREATE INDEX ix_reconciliation_periods_organization_id ON reconciliation_periods (organization_id)"
    )
    op.execute("""
        CREATE FUNCTION guard_closed_period() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
          col text := CASE TG_TABLE_NAME WHEN 'payments' THEN 'received_on'
                        WHEN 'expenses' THEN 'expense_date' ELSE 'adj_date' END;
          to_check jsonb[] := '{}';
          r jsonb;
          acct uuid;
          d date;
        BEGIN
          IF TG_OP = 'UPDATE'
             AND (to_jsonb(NEW) - 'allocated_amount' - 'updated_at')
                 IS NOT DISTINCT FROM (to_jsonb(OLD) - 'allocated_amount' - 'updated_at') THEN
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
                 WHERE bank_account_id = acct AND month = date_trunc('month', d)::date
                   AND status = 'closed') THEN
              RAISE EXCEPTION 'the month of % is closed for this bank account', d;
            END IF;
          END LOOP;
          IF TG_OP = 'DELETE' THEN
            RETURN OLD;
          END IF;
          RETURN NEW;
        END;
        $$""")
    for table in ("payments", "expenses", "bank_adjustments"):
        op.execute(
            f"CREATE TRIGGER {table}_period_guard BEFORE INSERT OR UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION guard_closed_period()"
        )
    op.execute("""
        CREATE FUNCTION guard_closed_period_match() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
          line_id uuid := CASE WHEN TG_OP = 'DELETE' THEN OLD.bank_line_id ELSE NEW.bank_line_id END;
          acct uuid;
          d date;
        BEGIN
          SELECT bank_account_id, txn_date INTO acct, d FROM bank_statement_lines WHERE id = line_id;
          IF EXISTS (SELECT 1 FROM reconciliation_periods
                     WHERE bank_account_id = acct AND month = date_trunc('month', d)::date
                       AND status = 'closed') THEN
            RAISE EXCEPTION 'the month of % is closed for this bank account', d;
          END IF;
          IF TG_OP = 'DELETE' THEN
            RETURN OLD;
          END IF;
          RETURN NEW;
        END;
        $$""")
    op.execute(
        "CREATE TRIGGER reconciliation_matches_period_guard BEFORE INSERT OR UPDATE OR DELETE ON "
        "reconciliation_matches FOR EACH ROW EXECUTE FUNCTION guard_closed_period_match()"
    )

    # --- row level security ---------------------------------------------------------------------------
    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} USING (organization_id = app_org_id())"
        )

    # --- the finance permissions: existing roles move to the new keys ---------------------------------
    op.execute(
        "UPDATE role_permissions SET permission = 'finance:payments' "
        "WHERE permission = 'finance:record' AND NOT EXISTS ("
        "SELECT 1 FROM role_permissions x WHERE x.role_id = role_permissions.role_id "
        "AND x.permission = 'finance:payments')"
    )
    op.execute("DELETE FROM role_permissions WHERE permission IN ('finance:record', 'finance:reports')")
    for key in ("finance:expenses", "finance:manage"):
        op.execute(
            f"INSERT INTO role_permissions (role_id, permission) SELECT id, '{key}' FROM roles "
            "WHERE name IN ('Project manager', 'Accounts') ON CONFLICT DO NOTHING"
        )
    op.execute(
        "INSERT INTO role_permissions (role_id, permission) SELECT id, 'finance:close_period' "
        "FROM roles WHERE name = 'Accounts' ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    op.execute(
        "DELETE FROM role_permissions WHERE permission IN "
        "('finance:expenses', 'finance:manage', 'finance:close_period')"
    )
    op.execute("UPDATE role_permissions SET permission = 'finance:record' WHERE permission = 'finance:payments'")
    for table in reversed(TENANT_TABLES):
        op.execute(f"DROP POLICY {table}_tenant ON {table}")
    for statement in (
        "DROP TABLE reconciliation_periods",
        "DROP TABLE reconciliation_matches",
        "DROP TABLE bank_adjustments",
        "DROP TABLE bank_statement_lines",
        "DROP TABLE bank_statements",
        "DROP TABLE completion_snapshots",
        "DROP TABLE expenses",
        "DROP TABLE expense_heads",
        "DROP TABLE investments",
        "DROP TABLE cancellation_settlements",
        "DROP TABLE payment_allocations",
        "DROP TABLE payments",
        "DROP TABLE bank_accounts",
        "DROP TABLE invoice_reminders",
        "DROP TABLE invoices",
        "DROP TRIGGER bookings_milestones_total ON bookings",
        "DROP TABLE booking_milestones",
        "DROP TABLE payment_plan_milestones",
        "DROP TABLE payment_plans",
        "DROP TABLE finance_counters",
        "DROP FUNCTION guard_closed_period_match()",
        "DROP FUNCTION guard_closed_period()",
        "DROP FUNCTION check_reconciliation_match()",
        "DROP FUNCTION check_refund_total()",
        "DROP FUNCTION payment_status_guard()",
        "DROP FUNCTION sync_allocation_totals()",
        "DROP FUNCTION payment_allocation_guard()",
        "DROP FUNCTION finance_record_frozen()",
        "DROP FUNCTION check_booking_milestone_total()",
        "DROP FUNCTION check_payment_plan_percent()",
    ):
        op.execute(statement)
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT ck_audit_log_category")
    op.execute(
        "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_category CHECK (category in "
        "('Roles', 'Users', 'Security', 'Inventory', 'Marketing', 'Partners', 'Owners', 'Leads', 'Sales'))"
    )
