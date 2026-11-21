"""create sales: opportunities, site visits, cost sheets, bookings, charge lines, events, numbering

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-23 09:00:00

Design reference: schema/sales.sql and docs/SALES_REQUIREMENTS.md. Every parent link is a composite
foreign key that carries organization_id, and where a record must stay inside one project the link
also carries project_id, so the database rejects a booking that joins a lead of one project to a
unit of another. Row level security follows schema/auth.sql.

Also here: the two small additions to leads and units that let a child row prove it is in the same
project, the foreign key from unit_holds.lead_id to leads (left unlinked until leads existed), the
Sales audit category, and the sales:manage_bookings permission for existing Project manager roles.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT_TABLES = (
    "sales_counters",
    "opportunity_stages",
    "opportunities",
    "opportunity_stage_history",
    "site_visits",
    "cost_sheets",
    "bookings",
    "charge_lines",
    "booking_events",
)
TOTAL = (
    "base_price + floor_rise_amount + view_charge_amount + parking_amount "
    "+ other_charges_amount - discount_amount"
)
TIMESTAMPS = """
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now()"""


def upgrade() -> None:
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT ck_audit_log_category")
    op.execute(
        "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_category "
        "CHECK (category in ('Roles', 'Users', 'Security', 'Inventory', 'Marketing', 'Partners', "
        "'Leads', 'Sales'))"
    )

    # --- Changes to existing tables ---------------------------------------------------------
    op.execute(
        "ALTER TABLE leads ADD CONSTRAINT uq_leads_id_project "
        "UNIQUE (id, project_id, organization_id)"
    )
    op.execute(
        "ALTER TABLE units ADD CONSTRAINT uq_units_id_project "
        "UNIQUE (id, project_id, organization_id)"
    )
    op.execute(
        "ALTER TABLE unit_holds ADD CONSTRAINT fk_unit_holds_lead_id_leads "
        "FOREIGN KEY (lead_id, organization_id) REFERENCES leads (id, organization_id)"
    )

    # --- Numbering ---------------------------------------------------------------------------
    op.execute("""
        CREATE TABLE sales_counters (
          project_id uuid NOT NULL,
          organization_id uuid NOT NULL,
          kind varchar(20) NOT NULL,
          last_number bigint NOT NULL DEFAULT 0,
          CONSTRAINT pk_sales_counters PRIMARY KEY (project_id, kind),
          CONSTRAINT ck_sales_counters_kind CHECK (kind IN ('opportunity', 'cost_sheet', 'booking')),
          CONSTRAINT ck_sales_counters_last_number CHECK (last_number >= 0),
          CONSTRAINT fk_sales_counters_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_sales_counters_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE
        )""")

    # --- Opportunities -----------------------------------------------------------------------
    op.execute(f"""
        CREATE TABLE opportunity_stages (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          name varchar(60) NOT NULL,
          kind varchar(5) NOT NULL DEFAULT 'open',
          sort_order smallint NOT NULL DEFAULT 0,
          is_active boolean NOT NULL DEFAULT true,{TIMESTAMPS},
          CONSTRAINT pk_opportunity_stages PRIMARY KEY (id),
          CONSTRAINT ck_opportunity_stages_kind CHECK (kind IN ('open', 'won', 'lost')),
          CONSTRAINT uq_opportunity_stages_project_id_name UNIQUE (project_id, name),
          CONSTRAINT uq_opportunity_stages_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT uq_opportunity_stages_id_organization_id_kind UNIQUE (id, organization_id, kind),
          CONSTRAINT fk_opportunity_stages_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_opportunity_stages_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE UNIQUE INDEX uq_opportunity_stage_end_kind "
        "ON opportunity_stages (project_id, kind) WHERE kind <> 'open'"
    )

    op.execute(f"""
        CREATE TABLE opportunities (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          opportunity_number bigint NOT NULL,
          lead_id uuid NOT NULL,
          stage_id uuid NOT NULL,
          outcome varchar(5) NOT NULL DEFAULT 'open',
          owner_id uuid,
          unit_type_id uuid,
          unit_id uuid,
          expected_value numeric(14,2),
          expected_close_date date,
          lost_reason varchar(200),
          closed_at timestamptz,
          created_by uuid,
          version integer NOT NULL DEFAULT 1,{TIMESTAMPS},
          CONSTRAINT pk_opportunities PRIMARY KEY (id),
          CONSTRAINT ck_opportunities_outcome CHECK (outcome IN ('open', 'won', 'lost')),
          CONSTRAINT ck_opportunities_expected_value CHECK (expected_value >= 0),
          CONSTRAINT ck_opportunities_closed CHECK ((outcome = 'open') = (closed_at IS NULL)),
          CONSTRAINT ck_opportunities_lost_reason CHECK (outcome <> 'lost' OR lost_reason IS NOT NULL),
          CONSTRAINT uq_opportunities_project_id_number UNIQUE (project_id, opportunity_number),
          CONSTRAINT uq_opportunities_lead_id UNIQUE (lead_id),
          CONSTRAINT uq_opportunities_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_opportunities_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_opportunities_owner_id_users
            FOREIGN KEY (owner_id) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_opportunities_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_opportunities_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id),
          CONSTRAINT fk_opportunities_lead_id_leads
            FOREIGN KEY (lead_id, project_id, organization_id)
            REFERENCES leads (id, project_id, organization_id),
          CONSTRAINT fk_opportunities_stage_id_opportunity_stages
            FOREIGN KEY (stage_id, organization_id, outcome)
            REFERENCES opportunity_stages (id, organization_id, kind),
          CONSTRAINT fk_opportunities_unit_type_id_unit_types
            FOREIGN KEY (unit_type_id, organization_id) REFERENCES unit_types (id, organization_id),
          CONSTRAINT fk_opportunities_unit_id_units
            FOREIGN KEY (unit_id, project_id, organization_id)
            REFERENCES units (id, project_id, organization_id)
        )""")
    op.execute(
        "CREATE INDEX ix_opportunities_stage ON opportunities (project_id, stage_id, created_at DESC)"
    )
    op.execute(
        "CREATE INDEX ix_opportunities_owner ON opportunities (project_id, owner_id) "
        "WHERE outcome = 'open'"
    )
    op.execute(
        "CREATE INDEX ix_opportunities_keyset ON opportunities (project_id, created_at DESC, id DESC)"
    )

    op.execute("""
        CREATE TABLE opportunity_stage_history (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          opportunity_id uuid NOT NULL,
          from_stage_id uuid,
          to_stage_id uuid NOT NULL,
          changed_by uuid,
          changed_by_label varchar(150) NOT NULL,
          reason varchar(200),
          created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          CONSTRAINT pk_opportunity_stage_history PRIMARY KEY (id),
          CONSTRAINT fk_opportunity_stage_history_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_opportunity_stage_history_changed_by_users
            FOREIGN KEY (changed_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_opportunity_stage_history_opportunity_id_opportunities
            FOREIGN KEY (opportunity_id, organization_id)
            REFERENCES opportunities (id, organization_id) ON DELETE RESTRICT,
          CONSTRAINT fk_opportunity_stage_history_from_stage_id_opportunity_stages
            FOREIGN KEY (from_stage_id, organization_id)
            REFERENCES opportunity_stages (id, organization_id),
          CONSTRAINT fk_opportunity_stage_history_to_stage_id_opportunity_stages
            FOREIGN KEY (to_stage_id, organization_id)
            REFERENCES opportunity_stages (id, organization_id)
        )""")
    op.execute(
        "CREATE INDEX ix_opportunity_stage_history "
        "ON opportunity_stage_history (opportunity_id, created_at DESC)"
    )

    # --- Site visits -------------------------------------------------------------------------
    op.execute(f"""
        CREATE TABLE site_visits (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          lead_id uuid NOT NULL,
          unit_id uuid,
          host_id uuid,
          scheduled_at timestamptz NOT NULL,
          status varchar(10) NOT NULL DEFAULT 'scheduled',
          completed_at timestamptz,
          outcome_note varchar(500),
          created_by uuid,
          version integer NOT NULL DEFAULT 1,{TIMESTAMPS},
          CONSTRAINT pk_site_visits PRIMARY KEY (id),
          CONSTRAINT ck_site_visits_status
            CHECK (status IN ('scheduled', 'completed', 'no_show', 'cancelled')),
          CONSTRAINT ck_site_visits_completed CHECK ((status = 'completed') = (completed_at IS NOT NULL)),
          CONSTRAINT fk_site_visits_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_site_visits_host_id_users
            FOREIGN KEY (host_id) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_site_visits_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_site_visits_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id),
          CONSTRAINT fk_site_visits_lead_id_leads
            FOREIGN KEY (lead_id, project_id, organization_id)
            REFERENCES leads (id, project_id, organization_id),
          CONSTRAINT fk_site_visits_unit_id_units
            FOREIGN KEY (unit_id, project_id, organization_id)
            REFERENCES units (id, project_id, organization_id)
        )""")
    op.execute("CREATE INDEX ix_site_visits_schedule ON site_visits (project_id, scheduled_at)")
    op.execute("CREATE INDEX ix_site_visits_lead ON site_visits (lead_id, scheduled_at DESC)")
    op.execute(
        "CREATE INDEX ix_site_visits_host_open ON site_visits (host_id, scheduled_at) "
        "WHERE status = 'scheduled'"
    )
    # leads.site_visit_count is the number of completed visits. The database keeps it exact, so no
    # code path can forget to update it.
    op.execute("""
        CREATE FUNCTION sync_lead_site_visit_count() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
          target uuid := CASE WHEN TG_OP = 'DELETE' THEN OLD.lead_id ELSE NEW.lead_id END;
        BEGIN
          UPDATE leads
             SET site_visit_count =
                 (SELECT count(*) FROM site_visits WHERE lead_id = target AND status = 'completed')
           WHERE id = target;
          RETURN NULL;
        END;
        $$""")
    op.execute(
        "CREATE TRIGGER site_visits_sync_count AFTER INSERT OR UPDATE OF status OR DELETE "
        "ON site_visits FOR EACH ROW EXECUTE FUNCTION sync_lead_site_visit_count()"
    )

    # --- Cost sheets -------------------------------------------------------------------------
    op.execute(f"""
        CREATE TABLE cost_sheets (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          sheet_number bigint NOT NULL,
          lead_id uuid NOT NULL,
          unit_id uuid NOT NULL,
          base_price numeric(14,2) NOT NULL,
          floor_rise_amount numeric(14,2) NOT NULL DEFAULT 0,
          view_charge_amount numeric(14,2) NOT NULL DEFAULT 0,
          parking_amount numeric(14,2) NOT NULL DEFAULT 0,
          other_charges_amount numeric(14,2) NOT NULL DEFAULT 0,
          discount_amount numeric(14,2) NOT NULL DEFAULT 0,
          total_amount numeric(14,2) GENERATED ALWAYS AS ({TOTAL}) STORED,
          valid_until date,
          created_by uuid,
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_cost_sheets PRIMARY KEY (id),
          CONSTRAINT ck_cost_sheets_base_price CHECK (base_price >= 0),
          CONSTRAINT ck_cost_sheets_floor_rise_amount CHECK (floor_rise_amount >= 0),
          CONSTRAINT ck_cost_sheets_view_charge_amount CHECK (view_charge_amount >= 0),
          CONSTRAINT ck_cost_sheets_parking_amount CHECK (parking_amount >= 0),
          CONSTRAINT ck_cost_sheets_other_charges_amount CHECK (other_charges_amount >= 0),
          CONSTRAINT ck_cost_sheets_discount_amount CHECK (discount_amount >= 0),
          CONSTRAINT ck_cost_sheets_total CHECK (total_amount >= 0),
          CONSTRAINT uq_cost_sheets_project_id_number UNIQUE (project_id, sheet_number),
          CONSTRAINT uq_cost_sheets_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_cost_sheets_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_cost_sheets_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_cost_sheets_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id),
          CONSTRAINT fk_cost_sheets_lead_id_leads
            FOREIGN KEY (lead_id, project_id, organization_id)
            REFERENCES leads (id, project_id, organization_id),
          CONSTRAINT fk_cost_sheets_unit_id_units
            FOREIGN KEY (unit_id, project_id, organization_id)
            REFERENCES units (id, project_id, organization_id)
        )""")
    op.execute("CREATE INDEX ix_cost_sheets_lead ON cost_sheets (lead_id, created_at DESC)")
    op.execute("CREATE INDEX ix_cost_sheets_unit ON cost_sheets (unit_id)")

    # --- Bookings ----------------------------------------------------------------------------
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
          agreement_value numeric(14,2) GENERATED ALWAYS AS ({TOTAL}) STORED,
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
          CONSTRAINT uq_bookings_project_id_number UNIQUE (project_id, booking_number),
          CONSTRAINT uq_bookings_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT uq_bookings_id_project UNIQUE (id, project_id, organization_id),
          CONSTRAINT fk_bookings_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_bookings_sales_executive_id_users
            FOREIGN KEY (sales_executive_id) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_bookings_cancelled_by_users
            FOREIGN KEY (cancelled_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_bookings_created_by_users
            FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_bookings_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id),
          CONSTRAINT fk_bookings_unit_id_units
            FOREIGN KEY (unit_id, project_id, organization_id)
            REFERENCES units (id, project_id, organization_id),
          CONSTRAINT fk_bookings_lead_id_leads
            FOREIGN KEY (lead_id, project_id, organization_id)
            REFERENCES leads (id, project_id, organization_id),
          CONSTRAINT fk_bookings_opportunity_id_opportunities
            FOREIGN KEY (opportunity_id, organization_id)
            REFERENCES opportunities (id, organization_id),
          CONSTRAINT fk_bookings_cost_sheet_id_cost_sheets
            FOREIGN KEY (cost_sheet_id, organization_id) REFERENCES cost_sheets (id, organization_id)
        )""")
    # One live booking per unit, enforced by the database: two people booking one flat at once, one wins.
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

    op.execute("""
        CREATE TABLE charge_lines (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          cost_sheet_id uuid,
          booking_id uuid,
          name varchar(100) NOT NULL,
          amount numeric(14,2) NOT NULL,
          sort_order smallint NOT NULL DEFAULT 0,
          CONSTRAINT pk_charge_lines PRIMARY KEY (id),
          CONSTRAINT ck_charge_lines_amount CHECK (amount > 0),
          CONSTRAINT ck_charge_lines_one_parent CHECK (num_nonnulls(cost_sheet_id, booking_id) = 1),
          CONSTRAINT fk_charge_lines_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_charge_lines_cost_sheet_id_cost_sheets
            FOREIGN KEY (cost_sheet_id, organization_id) REFERENCES cost_sheets (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_charge_lines_booking_id_bookings
            FOREIGN KEY (booking_id, organization_id) REFERENCES bookings (id, organization_id)
            ON DELETE RESTRICT
        )""")
    op.execute(
        "CREATE INDEX ix_charge_lines_cost_sheet ON charge_lines (cost_sheet_id) "
        "WHERE cost_sheet_id IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX ix_charge_lines_booking ON charge_lines (booking_id) WHERE booking_id IS NOT NULL"
    )
    # other_charges_amount must equal the sum of the lines. Checked at commit, so lines and total
    # can be written in either order inside one transaction, and no code path can leave them
    # different.
    op.execute("""
        CREATE FUNCTION check_charge_lines_total() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
          sheet uuid;
          book uuid;
          stored numeric;
          summed numeric;
        BEGIN
          IF TG_TABLE_NAME = 'charge_lines' THEN
            IF TG_OP = 'DELETE' THEN
              sheet := OLD.cost_sheet_id;
              book := OLD.booking_id;
            ELSE
              sheet := NEW.cost_sheet_id;
              book := NEW.booking_id;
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
              RAISE EXCEPTION 'cost sheet % other charges % do not match its lines %',
                sheet, stored, summed;
            END IF;
          END IF;
          IF book IS NOT NULL THEN
            SELECT other_charges_amount INTO stored FROM bookings WHERE id = book;
            SELECT COALESCE(sum(amount), 0) INTO summed FROM charge_lines WHERE booking_id = book;
            IF stored IS NOT NULL AND stored <> summed THEN
              RAISE EXCEPTION 'booking % other charges % do not match its lines %',
                book, stored, summed;
            END IF;
          END IF;
          RETURN NULL;
        END;
        $$""")
    op.execute(
        "CREATE CONSTRAINT TRIGGER charge_lines_total_lines AFTER INSERT OR UPDATE OR DELETE "
        "ON charge_lines DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
        "EXECUTE FUNCTION check_charge_lines_total()"
    )
    op.execute(
        "CREATE CONSTRAINT TRIGGER charge_lines_total_sheet AFTER INSERT OR UPDATE OF "
        "other_charges_amount ON cost_sheets DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
        "EXECUTE FUNCTION check_charge_lines_total()"
    )
    op.execute(
        "CREATE CONSTRAINT TRIGGER charge_lines_total_booking AFTER INSERT OR UPDATE OF "
        "other_charges_amount ON bookings DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
        "EXECUTE FUNCTION check_charge_lines_total()"
    )

    op.execute("""
        CREATE TABLE booking_events (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          booking_id uuid NOT NULL,
          event varchar(20) NOT NULL,
          actor_id uuid,
          actor_label varchar(150) NOT NULL,
          detail jsonb NOT NULL DEFAULT '{}'::jsonb,
          created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          CONSTRAINT pk_booking_events PRIMARY KEY (id),
          CONSTRAINT ck_booking_events_event
            CHECK (event IN ('created', 'repriced', 'reassigned', 'registered', 'cancelled')),
          CONSTRAINT ck_booking_events_detail_size CHECK (octet_length(detail::text) <= 4096),
          CONSTRAINT fk_booking_events_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_booking_events_actor_id_users
            FOREIGN KEY (actor_id) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_booking_events_booking_id_bookings
            FOREIGN KEY (booking_id, organization_id) REFERENCES bookings (id, organization_id)
            ON DELETE RESTRICT
        )""")
    op.execute("CREATE INDEX ix_booking_events_booking ON booking_events (booking_id, created_at DESC)")

    # --- Append-only records ----------------------------------------------------------------
    op.execute("""
        CREATE FUNCTION sales_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
        END;
        $$""")
    op.execute(
        "CREATE TRIGGER booking_events_append_only BEFORE UPDATE OR DELETE ON booking_events "
        "FOR EACH ROW EXECUTE FUNCTION sales_append_only()"
    )
    op.execute(
        "CREATE TRIGGER opportunity_stage_history_append_only BEFORE UPDATE OR DELETE "
        "ON opportunity_stage_history FOR EACH ROW EXECUTE FUNCTION sales_append_only()"
    )

    for table in (*TENANT_TABLES,):
        if table != "sales_counters":
            op.execute(f"CREATE INDEX ix_{table}_organization_id ON {table} (organization_id)")
    op.execute("CREATE INDEX ix_sales_counters_organization_id ON sales_counters (organization_id)")

    # --- Row level security ------------------------------------------------------------------
    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} USING (organization_id = app_org_id())"
        )

    # Existing Project manager roles get the new manager permission.
    op.execute(
        "INSERT INTO role_permissions (role_id, permission) "
        "SELECT r.id, 'sales:manage_bookings' FROM roles r "
        "WHERE r.name = 'Project manager' AND NOT r.is_system ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    op.execute("DELETE FROM role_permissions WHERE permission = 'sales:manage_bookings'")
    for table in reversed(TENANT_TABLES):
        op.execute(f"DROP POLICY {table}_tenant ON {table}")
    op.execute("DROP TRIGGER opportunity_stage_history_append_only ON opportunity_stage_history")
    op.execute("DROP TRIGGER booking_events_append_only ON booking_events")
    op.execute("DROP TABLE booking_events")
    op.execute("DROP FUNCTION sales_append_only()")
    op.execute("DROP TABLE charge_lines")
    op.execute("DROP FUNCTION check_charge_lines_total() CASCADE")
    op.execute("DROP TABLE bookings")
    op.execute("DROP TABLE cost_sheets")
    op.execute("DROP TRIGGER site_visits_sync_count ON site_visits")
    op.execute("DROP TABLE site_visits")
    op.execute("DROP FUNCTION sync_lead_site_visit_count()")
    op.execute("DROP TABLE opportunity_stage_history")
    op.execute("DROP TABLE opportunities")
    op.execute("DROP TABLE opportunity_stages")
    op.execute("DROP TABLE sales_counters")
    op.execute("ALTER TABLE unit_holds DROP CONSTRAINT fk_unit_holds_lead_id_leads")
    op.execute("ALTER TABLE units DROP CONSTRAINT uq_units_id_project")
    op.execute("ALTER TABLE leads DROP CONSTRAINT uq_leads_id_project")
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT ck_audit_log_category")
    op.execute(
        "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_category "
        "CHECK (category in ('Roles', 'Users', 'Security', 'Inventory', 'Marketing', 'Partners', "
        "'Leads'))"
    )
