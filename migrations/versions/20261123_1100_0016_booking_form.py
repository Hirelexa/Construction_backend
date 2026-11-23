"""the booking form: applicant details, cost terms, buyer terms, the payment bank and booking drafts

Revision ID: 0016
Revises: 0015
Create Date: 2026-11-23 11:00:00

What the "New booking" form collects that no table could keep:

- customers: salutation, the relation ("son of ...") and the relative's name, the landmark;
- bookings: the GST rate the server applied, the parking entitlement, when the buyer accepted the
  terms and who recorded it, whether the form was signed, internal notes and the AOS due date;
- booking_details: the caution deposit (the corpus fund and the maintenance deposit were there);
- payments: the bank a cheque or draft is drawn on;
- booking_drafts: one unfinished form per person and project. The unit it names is held for that
  person (through the inventory module) while the draft lives.

Every new column is nullable (or has a default), so existing rows and existing callers are
untouched.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE customers
          ADD COLUMN salutation varchar(10),
          ADD COLUMN relation_type varchar(12),
          ADD COLUMN relative_name varchar(200),
          ADD COLUMN landmark varchar(150)"""
    )
    op.execute(
        "ALTER TABLE customers ADD CONSTRAINT ck_customers_relation_type "
        "CHECK (relation_type IN ('son_of', 'daughter_of', 'wife_of', 'husband_of'))"
    )

    op.execute("ALTER TABLE booking_details ADD COLUMN caution_deposit numeric(14,2)")
    op.execute(
        "ALTER TABLE booking_details ADD CONSTRAINT ck_booking_details_caution_deposit "
        "CHECK (caution_deposit >= 0)"
    )

    op.execute("ALTER TABLE payments ADD COLUMN drawee_bank varchar(100)")

    op.execute(
        """
        ALTER TABLE bookings
          ADD COLUMN gst_rate numeric(5,2),
          ADD COLUMN parking_type varchar(10),
          ADD COLUMN parking_slots smallint,
          ADD COLUMN terms_accepted_at timestamptz,
          ADD COLUMN terms_accepted_by uuid,
          ADD COLUMN form_signed boolean NOT NULL DEFAULT false,
          ADD COLUMN internal_notes varchar(1000),
          ADD COLUMN aos_due_on date"""
    )
    op.execute(
        "ALTER TABLE bookings ADD CONSTRAINT fk_bookings_terms_accepted_by_users "
        "FOREIGN KEY (terms_accepted_by) REFERENCES users (id) ON DELETE SET NULL"
    )
    op.execute(
        "ALTER TABLE bookings ADD CONSTRAINT ck_bookings_gst_rate "
        "CHECK (gst_rate >= 0 AND gst_rate <= 100)"
    )
    op.execute(
        "ALTER TABLE bookings ADD CONSTRAINT ck_bookings_parking_type "
        "CHECK (parking_type IN ('open', 'covered'))"
    )
    op.execute(
        "ALTER TABLE bookings ADD CONSTRAINT ck_bookings_parking_slots "
        "CHECK (parking_slots >= 1 AND parking_slots <= 20)"
    )
    op.execute(
        "ALTER TABLE bookings ADD CONSTRAINT ck_bookings_parking_entitlement "
        "CHECK ((parking_type IS NULL) = (parking_slots IS NULL))"
    )

    op.execute(
        """
        CREATE TABLE booking_drafts (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          user_id uuid NOT NULL,
          lead_id uuid,
          unit_id uuid,
          payload jsonb NOT NULL DEFAULT '{}'::jsonb,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_booking_drafts PRIMARY KEY (id),
          CONSTRAINT ck_booking_drafts_payload_size CHECK (octet_length(payload::text) <= 20000),
          CONSTRAINT uq_booking_drafts_project_id_user_id UNIQUE (project_id, user_id),
          CONSTRAINT fk_booking_drafts_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_booking_drafts_user_id_users
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
          CONSTRAINT fk_booking_drafts_project_id_projects
            FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id)
            ON DELETE CASCADE,
          CONSTRAINT fk_booking_drafts_lead_id_leads
            FOREIGN KEY (lead_id, project_id, organization_id)
            REFERENCES leads (id, project_id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_booking_drafts_unit_id_units
            FOREIGN KEY (unit_id, project_id, organization_id)
            REFERENCES units (id, project_id, organization_id) ON DELETE CASCADE
        )"""
    )
    op.execute("CREATE INDEX ix_booking_drafts_organization_id ON booking_drafts (organization_id)")

    op.execute("ALTER TABLE booking_drafts ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE booking_drafts FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY booking_drafts_tenant ON booking_drafts "
        "USING (organization_id = app_org_id())"
    )


def downgrade() -> None:
    op.execute("DROP POLICY booking_drafts_tenant ON booking_drafts")
    op.execute("DROP TABLE booking_drafts")

    for name in ("parking_entitlement", "parking_slots", "parking_type", "gst_rate"):
        op.execute(f"ALTER TABLE bookings DROP CONSTRAINT ck_bookings_{name}")
    op.execute("ALTER TABLE bookings DROP CONSTRAINT fk_bookings_terms_accepted_by_users")
    op.execute(
        """
        ALTER TABLE bookings
          DROP COLUMN aos_due_on,
          DROP COLUMN internal_notes,
          DROP COLUMN form_signed,
          DROP COLUMN terms_accepted_by,
          DROP COLUMN terms_accepted_at,
          DROP COLUMN parking_slots,
          DROP COLUMN parking_type,
          DROP COLUMN gst_rate"""
    )

    op.execute("ALTER TABLE payments DROP COLUMN drawee_bank")

    op.execute("ALTER TABLE booking_details DROP CONSTRAINT ck_booking_details_caution_deposit")
    op.execute("ALTER TABLE booking_details DROP COLUMN caution_deposit")

    op.execute("ALTER TABLE customers DROP CONSTRAINT ck_customers_relation_type")
    op.execute(
        """
        ALTER TABLE customers
          DROP COLUMN landmark,
          DROP COLUMN relative_name,
          DROP COLUMN relation_type,
          DROP COLUMN salutation"""
    )
