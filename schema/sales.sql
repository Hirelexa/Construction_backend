-- Sales (opportunities, cost sheets, site visits, bookings): target database schema.
--
-- Reference for review (see docs/SALES_REQUIREMENTS.md). This file is NOT executed by the app.
-- The source of truth is the Alembic migrations in migrations/versions; when a migration changes
-- this design, update this file in the same commit.
--
-- Depends on schema/auth.sql (organizations, users), schema/inventory.sql (units, unit_holds, parking_slots),
-- schema/leads.sql (leads) and the `projects` table with the tenant link described in schema/inventory.sql.
--
-- Every parent link is a composite foreign key that carries organization_id, and where a record must stay inside
-- one project the link also carries project_id, so the database rejects a booking that joins a lead of one project
-- to a unit of another.
-- Money is numeric(14,2), never floating point.

-- ---------------------------------------------------------------------------
-- Changes to existing tables
-- ---------------------------------------------------------------------------

-- Lets a child row prove that its lead / unit is in the same project as the child.
ALTER TABLE leads ADD CONSTRAINT uq_leads_id_project UNIQUE (id, project_id, organization_id);
ALTER TABLE units ADD CONSTRAINT uq_units_id_project UNIQUE (id, project_id, organization_id);

-- unit_holds.lead_id was left unlinked until leads existed.
ALTER TABLE unit_holds
  ADD CONSTRAINT fk_unit_holds_lead FOREIGN KEY (lead_id, organization_id) REFERENCES leads (id, organization_id);

-- ---------------------------------------------------------------------------
-- Numbering
-- ---------------------------------------------------------------------------

-- One row per project and kind. The next number is taken with a single atomic upsert:
--   INSERT ... ON CONFLICT (project_id, kind) DO UPDATE SET last_number = sales_counters.last_number + 1 RETURNING last_number
CREATE TABLE sales_counters (
  project_id       uuid        NOT NULL,
  organization_id  uuid        NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  kind             varchar(20) NOT NULL CHECK (kind IN ('opportunity', 'cost_sheet', 'booking')),
  last_number      bigint      NOT NULL DEFAULT 0 CHECK (last_number >= 0),
  PRIMARY KEY (project_id, kind),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE
);

-- ---------------------------------------------------------------------------
-- Opportunities
-- ---------------------------------------------------------------------------

-- Stages are data per project. `kind` says whether a stage is still open, or an end state.
CREATE TABLE opportunity_stages (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  name             varchar(60)  NOT NULL,
  kind             varchar(5)   NOT NULL DEFAULT 'open' CHECK (kind IN ('open', 'won', 'lost')),
  sort_order       smallint     NOT NULL DEFAULT 0,
  is_active        boolean      NOT NULL DEFAULT true,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  UNIQUE (project_id, name),
  UNIQUE (id, organization_id),
  UNIQUE (id, organization_id, kind),
  FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) ON DELETE CASCADE
);
-- At most one stage of each end kind is the default target of "won" and "lost".
CREATE UNIQUE INDEX uq_opportunity_stage_end_kind ON opportunity_stages (project_id, kind) WHERE kind <> 'open';

-- A lead converts once, so there is at most one opportunity per lead.
CREATE TABLE opportunities (
  id                  uuid PRIMARY KEY,
  organization_id     uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id          uuid         NOT NULL,
  opportunity_number  bigint       NOT NULL,
  lead_id             uuid         NOT NULL,
  stage_id            uuid         NOT NULL,
  outcome             varchar(5)   NOT NULL DEFAULT 'open' CHECK (outcome IN ('open', 'won', 'lost')),
  owner_id            uuid REFERENCES users (id) ON DELETE SET NULL,
  unit_type_id        uuid,                                   -- what the buyer is looking for
  unit_id             uuid,                                   -- the flat being negotiated, if one
  expected_value      numeric(14,2) CHECK (expected_value >= 0),
  expected_close_date date,
  lost_reason         varchar(200),
  closed_at           timestamptz,
  created_by          uuid REFERENCES users (id) ON DELETE SET NULL,
  version             integer      NOT NULL DEFAULT 1,
  created_at          timestamptz  NOT NULL DEFAULT now(),
  updated_at          timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_opportunities_closed CHECK ((outcome = 'open') = (closed_at IS NULL)),
  CONSTRAINT ck_opportunities_lost_reason CHECK (outcome <> 'lost' OR lost_reason IS NOT NULL),
  UNIQUE (project_id, opportunity_number),
  UNIQUE (lead_id),
  UNIQUE (id, organization_id),
  FOREIGN KEY (project_id, organization_id)           REFERENCES projects (id, organization_id),
  FOREIGN KEY (lead_id, project_id, organization_id)  REFERENCES leads (id, project_id, organization_id),
  -- the stage and the outcome cannot disagree: the outcome is the stage's kind
  FOREIGN KEY (stage_id, organization_id, outcome)    REFERENCES opportunity_stages (id, organization_id, kind),
  FOREIGN KEY (unit_type_id, organization_id)         REFERENCES unit_types (id, organization_id),
  FOREIGN KEY (unit_id, project_id, organization_id)  REFERENCES units (id, project_id, organization_id)
);
CREATE INDEX ix_opportunities_stage ON opportunities (project_id, stage_id, created_at DESC);
CREATE INDEX ix_opportunities_owner ON opportunities (project_id, owner_id) WHERE outcome = 'open';
CREATE INDEX ix_opportunities_keyset ON opportunities (project_id, created_at DESC, id DESC);

-- Append-only record of stage changes. Notes and calls stay on the lead's activity log.
CREATE TABLE opportunity_stage_history (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  opportunity_id   uuid         NOT NULL,
  from_stage_id    uuid,
  to_stage_id      uuid         NOT NULL,
  changed_by       uuid REFERENCES users (id) ON DELETE SET NULL,
  changed_by_label varchar(150) NOT NULL,
  reason           varchar(200),
  created_at       timestamptz  NOT NULL DEFAULT now(),
  FOREIGN KEY (opportunity_id, organization_id) REFERENCES opportunities (id, organization_id) ON DELETE RESTRICT,
  FOREIGN KEY (from_stage_id, organization_id)  REFERENCES opportunity_stages (id, organization_id),
  FOREIGN KEY (to_stage_id, organization_id)    REFERENCES opportunity_stages (id, organization_id)
);
CREATE INDEX ix_opportunity_stage_history ON opportunity_stage_history (opportunity_id, created_at DESC);

-- ---------------------------------------------------------------------------
-- Site visits
-- ---------------------------------------------------------------------------

CREATE TABLE site_visits (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id       uuid         NOT NULL,
  lead_id          uuid         NOT NULL,
  unit_id          uuid,                                   -- the flat shown, if one
  host_id          uuid REFERENCES users (id) ON DELETE SET NULL,
  scheduled_at     timestamptz  NOT NULL,
  status           varchar(10)  NOT NULL DEFAULT 'scheduled'
                   CHECK (status IN ('scheduled', 'completed', 'no_show', 'cancelled')),
  completed_at     timestamptz,
  outcome_note     varchar(500),
  created_by       uuid REFERENCES users (id) ON DELETE SET NULL,
  version          integer      NOT NULL DEFAULT 1,
  created_at       timestamptz  NOT NULL DEFAULT now(),
  updated_at       timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_site_visits_completed CHECK ((status = 'completed') = (completed_at IS NOT NULL)),
  FOREIGN KEY (project_id, organization_id)          REFERENCES projects (id, organization_id),
  FOREIGN KEY (lead_id, project_id, organization_id) REFERENCES leads (id, project_id, organization_id),
  FOREIGN KEY (unit_id, project_id, organization_id) REFERENCES units (id, project_id, organization_id)
);
CREATE INDEX ix_site_visits_schedule ON site_visits (project_id, scheduled_at);
CREATE INDEX ix_site_visits_lead ON site_visits (lead_id, scheduled_at DESC);
CREATE INDEX ix_site_visits_host_open ON site_visits (host_id, scheduled_at) WHERE status = 'scheduled';

-- leads.site_visit_count is the number of completed visits. The database keeps it exact, so no code path can
-- forget to update it.
CREATE FUNCTION sync_lead_site_visit_count() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  target uuid := CASE WHEN TG_OP = 'DELETE' THEN OLD.lead_id ELSE NEW.lead_id END;
BEGIN
  UPDATE leads
     SET site_visit_count = (SELECT count(*) FROM site_visits WHERE lead_id = target AND status = 'completed')
   WHERE id = target;
  RETURN NULL;
END;
$$;
CREATE TRIGGER site_visits_sync_count
  AFTER INSERT OR UPDATE OF status OR DELETE ON site_visits
  FOR EACH ROW EXECUTE FUNCTION sync_lead_site_visit_count();

-- ---------------------------------------------------------------------------
-- Cost sheets (a price quote for one flat, for one lead)
-- ---------------------------------------------------------------------------

-- A cost sheet is never edited. A changed quote is a new sheet. The components are copies of the unit's price at
-- the time, so a later rate change does not alter what was quoted.
CREATE TABLE cost_sheets (
  id                  uuid PRIMARY KEY,
  organization_id     uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id          uuid         NOT NULL,
  sheet_number        bigint       NOT NULL,
  lead_id             uuid         NOT NULL,
  unit_id             uuid         NOT NULL,
  base_price          numeric(14,2) NOT NULL CHECK (base_price >= 0),
  floor_rise_amount   numeric(14,2) NOT NULL DEFAULT 0 CHECK (floor_rise_amount >= 0),
  view_charge_amount  numeric(14,2) NOT NULL DEFAULT 0 CHECK (view_charge_amount >= 0),
  parking_amount      numeric(14,2) NOT NULL DEFAULT 0 CHECK (parking_amount >= 0),
  other_charges_amount numeric(14,2) NOT NULL DEFAULT 0 CHECK (other_charges_amount >= 0),  -- sum of charge_lines
  discount_amount     numeric(14,2) NOT NULL DEFAULT 0 CHECK (discount_amount >= 0),
  total_amount        numeric(14,2) GENERATED ALWAYS AS
                      (base_price + floor_rise_amount + view_charge_amount + parking_amount
                       + other_charges_amount - discount_amount) STORED,
  valid_until         date,
  created_by          uuid REFERENCES users (id) ON DELETE SET NULL,
  created_at          timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_cost_sheets_total CHECK (total_amount >= 0),
  UNIQUE (project_id, sheet_number),
  UNIQUE (id, organization_id),
  FOREIGN KEY (project_id, organization_id)          REFERENCES projects (id, organization_id),
  FOREIGN KEY (lead_id, project_id, organization_id) REFERENCES leads (id, project_id, organization_id),
  FOREIGN KEY (unit_id, project_id, organization_id) REFERENCES units (id, project_id, organization_id)
);
CREATE INDEX ix_cost_sheets_lead ON cost_sheets (lead_id, created_at DESC);
CREATE INDEX ix_cost_sheets_unit ON cost_sheets (unit_id);

-- ---------------------------------------------------------------------------
-- Bookings
-- ---------------------------------------------------------------------------

-- A booking is the sale of one unit to one buyer. The unit's price is copied here at booking time and the unit's
-- price is frozen from then on. Who the buyers are, beyond the name and contact below, is held by the owners
-- feature.
CREATE TABLE bookings (
  id                   uuid PRIMARY KEY,
  organization_id      uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  project_id           uuid         NOT NULL,
  booking_number       bigint       NOT NULL,
  unit_id              uuid         NOT NULL,
  lead_id              uuid         NOT NULL,
  opportunity_id       uuid,
  cost_sheet_id        uuid,                                  -- the quote this booking was made from, if any
  status               varchar(10)  NOT NULL DEFAULT 'booked'
                       CHECK (status IN ('booked', 'registered', 'cancelled')),
  booked_on            date         NOT NULL,
  sales_executive_id   uuid REFERENCES users (id) ON DELETE SET NULL,
  -- the buyer as named on the booking (a copy, so the signed paper and this row never disagree later)
  buyer_name           varchar(200) NOT NULL,
  buyer_phone_e164     varchar(20),
  buyer_email          citext,
  -- price copied from the unit and the chosen charges
  base_price           numeric(14,2) NOT NULL CHECK (base_price >= 0),
  floor_rise_amount    numeric(14,2) NOT NULL DEFAULT 0 CHECK (floor_rise_amount >= 0),
  view_charge_amount   numeric(14,2) NOT NULL DEFAULT 0 CHECK (view_charge_amount >= 0),
  parking_amount       numeric(14,2) NOT NULL DEFAULT 0 CHECK (parking_amount >= 0),
  other_charges_amount numeric(14,2) NOT NULL DEFAULT 0 CHECK (other_charges_amount >= 0),  -- sum of charge_lines
  discount_amount      numeric(14,2) NOT NULL DEFAULT 0 CHECK (discount_amount >= 0),
  agreement_value      numeric(14,2) GENERATED ALWAYS AS
                       (base_price + floor_rise_amount + view_charge_amount + parking_amount
                        + other_charges_amount - discount_amount) STORED,
  token_amount         numeric(14,2) NOT NULL DEFAULT 0 CHECK (token_amount >= 0),  -- agreed at booking; money received is a payment
  registered_on        date,
  cancelled_at         timestamptz,
  cancelled_by         uuid REFERENCES users (id) ON DELETE SET NULL,
  cancel_reason        varchar(300),
  created_by           uuid REFERENCES users (id) ON DELETE SET NULL,
  version              integer      NOT NULL DEFAULT 1,
  created_at           timestamptz  NOT NULL DEFAULT now(),
  updated_at           timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT ck_bookings_agreement_positive CHECK (agreement_value > 0),
  CONSTRAINT ck_bookings_token_within_value CHECK (token_amount <= agreement_value),
  CONSTRAINT ck_bookings_registered CHECK ((status = 'registered') = (registered_on IS NOT NULL)),
  CONSTRAINT ck_bookings_cancelled CHECK (
    (status = 'cancelled') = (cancelled_at IS NOT NULL)
    AND (status <> 'cancelled' OR cancel_reason IS NOT NULL)
  ),
  UNIQUE (project_id, booking_number),
  UNIQUE (id, organization_id),
  UNIQUE (id, project_id, organization_id),
  FOREIGN KEY (project_id, organization_id)          REFERENCES projects (id, organization_id),
  FOREIGN KEY (unit_id, project_id, organization_id) REFERENCES units (id, project_id, organization_id),
  FOREIGN KEY (lead_id, project_id, organization_id) REFERENCES leads (id, project_id, organization_id),
  FOREIGN KEY (opportunity_id, organization_id)      REFERENCES opportunities (id, organization_id),
  FOREIGN KEY (cost_sheet_id, organization_id)       REFERENCES cost_sheets (id, organization_id)
);
-- One live booking per unit, enforced by the database. Two people booking one flat at once: one wins.
CREATE UNIQUE INDEX uq_bookings_one_live_per_unit ON bookings (unit_id) WHERE status <> 'cancelled';
CREATE INDEX ix_bookings_project_status ON bookings (project_id, status);
CREATE INDEX ix_bookings_keyset ON bookings (project_id, booked_on DESC, id DESC);
CREATE INDEX ix_bookings_executive ON bookings (sales_executive_id, booked_on DESC) WHERE status <> 'cancelled';
CREATE INDEX ix_bookings_lead ON bookings (lead_id);

-- Named charges behind other_charges_amount. A line belongs to a cost sheet or to a booking, never both.
CREATE TABLE charge_lines (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  cost_sheet_id    uuid,
  booking_id       uuid,
  name             varchar(100) NOT NULL,                  -- 'Legal charges', 'Club house'
  amount           numeric(14,2) NOT NULL CHECK (amount > 0),
  sort_order       smallint     NOT NULL DEFAULT 0,
  CONSTRAINT ck_charge_lines_one_parent CHECK (num_nonnulls(cost_sheet_id, booking_id) = 1),
  FOREIGN KEY (cost_sheet_id, organization_id) REFERENCES cost_sheets (id, organization_id) ON DELETE CASCADE,
  FOREIGN KEY (booking_id, organization_id)    REFERENCES bookings (id, organization_id) ON DELETE RESTRICT
);
CREATE INDEX ix_charge_lines_cost_sheet ON charge_lines (cost_sheet_id) WHERE cost_sheet_id IS NOT NULL;
CREATE INDEX ix_charge_lines_booking ON charge_lines (booking_id) WHERE booking_id IS NOT NULL;

-- other_charges_amount must equal the sum of the lines. Checked at commit, so lines and total can be written in
-- either order inside one transaction, and no code path can leave them different.
CREATE FUNCTION check_charge_lines_total() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  sheet uuid;
  book  uuid;
  stored numeric;
  summed numeric;
BEGIN
  IF TG_TABLE_NAME = 'charge_lines' THEN
    IF TG_OP = 'DELETE' THEN
      sheet := OLD.cost_sheet_id;
      book  := OLD.booking_id;
    ELSE
      sheet := NEW.cost_sheet_id;
      book  := NEW.booking_id;
    END IF;
  ELSIF TG_TABLE_NAME = 'cost_sheets' THEN
    sheet := NEW.id;
  ELSE
    book := NEW.id;
  END IF;

  IF sheet IS NOT NULL THEN
    SELECT other_charges_amount INTO stored FROM cost_sheets WHERE id = sheet;
    SELECT COALESCE(sum(amount), 0) INTO summed FROM charge_lines WHERE cost_sheet_id = sheet;
    IF stored IS NOT NULL AND stored <> summed THEN
      RAISE EXCEPTION 'cost sheet % other charges % do not match its lines %', sheet, stored, summed;
    END IF;
  END IF;
  IF book IS NOT NULL THEN
    SELECT other_charges_amount INTO stored FROM bookings WHERE id = book;
    SELECT COALESCE(sum(amount), 0) INTO summed FROM charge_lines WHERE booking_id = book;
    IF stored IS NOT NULL AND stored <> summed THEN
      RAISE EXCEPTION 'booking % other charges % do not match its lines %', book, stored, summed;
    END IF;
  END IF;
  RETURN NULL;
END;
$$;
CREATE CONSTRAINT TRIGGER charge_lines_total_lines AFTER INSERT OR UPDATE OR DELETE ON charge_lines
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_charge_lines_total();
CREATE CONSTRAINT TRIGGER charge_lines_total_sheet AFTER INSERT OR UPDATE OF other_charges_amount ON cost_sheets
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_charge_lines_total();
CREATE CONSTRAINT TRIGGER charge_lines_total_booking AFTER INSERT OR UPDATE OF other_charges_amount ON bookings
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_charge_lines_total();

-- Append-only record of what happened to a booking: created, repriced, reassigned, registered, cancelled.
CREATE TABLE booking_events (
  id               uuid PRIMARY KEY,
  organization_id  uuid         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
  booking_id       uuid         NOT NULL,
  event            varchar(20)  NOT NULL
                   CHECK (event IN ('created', 'repriced', 'reassigned', 'registered', 'cancelled')),
  actor_id         uuid REFERENCES users (id) ON DELETE SET NULL,
  actor_label      varchar(150) NOT NULL,
  detail           jsonb        NOT NULL DEFAULT '{}' CHECK (octet_length(detail::text) <= 4096),  -- old and new values
  created_at       timestamptz  NOT NULL DEFAULT now(),
  FOREIGN KEY (booking_id, organization_id) REFERENCES bookings (id, organization_id) ON DELETE RESTRICT
);
CREATE INDEX ix_booking_events_booking ON booking_events (booking_id, created_at DESC);

CREATE FUNCTION sales_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END;
$$;
CREATE TRIGGER booking_events_append_only BEFORE UPDATE OR DELETE ON booking_events
  FOR EACH ROW EXECUTE FUNCTION sales_append_only();
CREATE TRIGGER opportunity_stage_history_append_only BEFORE UPDATE OR DELETE ON opportunity_stage_history
  FOR EACH ROW EXECUTE FUNCTION sales_append_only();

-- ---------------------------------------------------------------------------
-- Row level security (same pattern as schema/auth.sql)
-- ---------------------------------------------------------------------------
-- Enabled with a policy on organization_id = current_setting('app.org_id', true)::uuid for:
-- sales_counters, opportunity_stages, opportunities, opportunity_stage_history, site_visits, cost_sheets,
-- bookings, charge_lines, booking_events.
--
-- Also needed in the auth schema: add 'Sales' to audit_log.category's CHECK list.
-- Idempotency for creating a booking and a cost sheet reuses the idempotency_keys table from schema/auth.sql.
--
-- Also in migration 0010, beyond the tables above:
--   * every tenant table has an ix_<table>_organization_id index;
--   * opportunities.stage_id carries outcome in its foreign key, so uq_opportunity_stages_id_organization_id_kind
--     (id, organization_id, kind) exists on opportunity_stages;
--   * bookings and cost_sheets total columns are STORED generated columns, which Postgres reports as nullable;
--   * the foreign key from unit_holds.lead_id is named fk_unit_holds_lead_id_leads;
--   * existing "Project manager" roles get sales:manage_bookings.
