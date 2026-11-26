"""more partner details, and the partner who brought a lead

Revision ID: 0035
Revises: 0034
Create Date: 2026-11-26 22:00:00

A partner may carry alternate emails and mobiles (at most three each), the commission percentage they
earn by default, an Aadhaar number (encrypted like the PAN: only the last four characters are
readable), an existing channel partner code and a date of birth.

A lead may name the partner who brought it, in the same organization. Marketing and the partner
analytics count leads and bookings per partner from it.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0035"
down_revision: str | None = "0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE partners
          ADD COLUMN alternate_emails text[] NOT NULL DEFAULT '{}',
          ADD COLUMN alternate_phones text[] NOT NULL DEFAULT '{}',
          ADD COLUMN commission_percent numeric(5,2),
          ADD COLUMN existing_cp_code varchar(40),
          ADD COLUMN date_of_birth date,
          ADD COLUMN aadhaar_encrypted bytea,
          ADD COLUMN aadhaar_key_id smallint,
          ADD COLUMN aadhaar_hash char(64),
          ADD COLUMN aadhaar_last4 char(4)""")
    op.execute("""
        ALTER TABLE partners
          ADD CONSTRAINT ck_partners_commission_percent
            CHECK (commission_percent IS NULL
                   OR (commission_percent >= 0 AND commission_percent <= 100)),
          ADD CONSTRAINT ck_partners_alternate_emails CHECK (cardinality(alternate_emails) <= 3),
          ADD CONSTRAINT ck_partners_alternate_phones CHECK (cardinality(alternate_phones) <= 3),
          ADD CONSTRAINT ck_partners_aadhaar_all_or_none
            CHECK (num_nonnulls(aadhaar_encrypted, aadhaar_key_id, aadhaar_hash, aadhaar_last4)
                   IN (0, 4))""")
    op.execute(
        "CREATE UNIQUE INDEX uq_partners_aadhaar ON partners (organization_id, aadhaar_hash) "
        "WHERE aadhaar_hash IS NOT NULL"
    )

    op.execute("ALTER TABLE leads ADD COLUMN partner_id uuid")
    op.execute("""
        ALTER TABLE leads
          ADD CONSTRAINT fk_leads_partner_id_partners
          FOREIGN KEY (partner_id, organization_id)
          REFERENCES partners (id, organization_id) ON DELETE RESTRICT""")
    op.execute(
        "CREATE INDEX ix_leads_project_partner ON leads (project_id, partner_id) "
        "WHERE partner_id IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX ix_leads_project_partner")
    op.execute("ALTER TABLE leads DROP CONSTRAINT fk_leads_partner_id_partners")
    op.execute("ALTER TABLE leads DROP COLUMN partner_id")

    op.execute("DROP INDEX uq_partners_aadhaar")
    op.execute("""
        ALTER TABLE partners
          DROP CONSTRAINT ck_partners_aadhaar_all_or_none,
          DROP CONSTRAINT ck_partners_alternate_phones,
          DROP CONSTRAINT ck_partners_alternate_emails,
          DROP CONSTRAINT ck_partners_commission_percent""")
    op.execute("""
        ALTER TABLE partners
          DROP COLUMN aadhaar_last4,
          DROP COLUMN aadhaar_hash,
          DROP COLUMN aadhaar_key_id,
          DROP COLUMN aadhaar_encrypted,
          DROP COLUMN date_of_birth,
          DROP COLUMN existing_cp_code,
          DROP COLUMN commission_percent,
          DROP COLUMN alternate_phones,
          DROP COLUMN alternate_emails""")
