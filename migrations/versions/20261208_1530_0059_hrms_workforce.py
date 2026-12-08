"""trades, contractors, and contractor workers

Revision ID: 0059
Revises: 0058
Create Date: 2026-12-08 15:30:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0059"
down_revision: str | None = "0058"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT_TABLES = (
    "trades",
    "contractor_users",
    "contractor_worker_counters",
    "contractor_workers",
    "contractor_worker_documents",
)


def _tenant(table: str) -> None:
    op.execute(f"CREATE INDEX ix_{table}_organization_id ON {table} (organization_id)")
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {table}_tenant ON {table} "
        "USING (organization_id = app_org_id()) "
        "WITH CHECK (organization_id = app_org_id())"
    )


def upgrade() -> None:
    op.drop_constraint(op.f("ck_labour_contractors_status"), "labour_contractors", type_="check")
    op.create_check_constraint(
        op.f("ck_labour_contractors_status"),
        "labour_contractors",
        "status IN ('active', 'inactive', 'blocked')",
    )
    for column in (
        ("contractor_code", "varchar(30)"),
        ("company_name", "varchar(200)"),
        ("contractor_type", "varchar(30)"),
        ("email", "varchar(254)"),
        ("address", "text"),
        ("pan_enc", "bytea"),
        ("pan_key_id", "smallint"),
        ("pan_hash", "varchar(64)"),
        ("pan_last4", "varchar(4)"),
        ("gstin", "varchar(15)"),
        ("registration_valid_to", "date"),
        ("bank_beneficiary", "varchar(150)"),
        ("bank_name", "varchar(100)"),
        ("bank_ifsc", "varchar(11)"),
        ("bank_account_enc", "bytea"),
        ("bank_account_key_id", "smallint"),
        ("bank_account_last4", "varchar(4)"),
        ("authorised_representative", "varchar(150)"),
        ("escalation_contact", "varchar(150)"),
    ):
        op.execute(f"ALTER TABLE labour_contractors ADD COLUMN {column[0]} {column[1]}")
    op.create_check_constraint(
        op.f("ck_labour_contractors_pan_all_or_none"),
        "labour_contractors",
        "num_nonnulls(pan_enc, pan_key_id, pan_hash, pan_last4) IN (0, 4)",
    )
    op.create_check_constraint(
        op.f("ck_labour_contractors_bank_account_all_or_none"),
        "labour_contractors",
        "num_nonnulls(bank_account_enc, bank_account_key_id, bank_account_last4) IN (0, 3)",
    )
    op.create_index(
        "uq_labour_contractors_org_code",
        "labour_contractors",
        ["organization_id", "contractor_code"],
        unique=True,
        postgresql_where="contractor_code IS NOT NULL",
    )
    op.create_index(
        "uq_labour_contractors_pan_hash",
        "labour_contractors",
        ["organization_id", "pan_hash"],
        unique=True,
        postgresql_where="pan_hash IS NOT NULL",
    )

    op.execute("""
        CREATE TABLE trades (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          code varchar(30) NOT NULL,
          name varchar(120) NOT NULL,
          skill_category varchar(60) NOT NULL,
          standard_unit varchar(30) NOT NULL,
          status varchar(20) NOT NULL DEFAULT 'active',
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_trades PRIMARY KEY (id),
          CONSTRAINT uq_trades_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT uq_trades_organization_id_code UNIQUE (organization_id, code),
          CONSTRAINT ck_trades_status CHECK (status IN ('active', 'inactive')),
          CONSTRAINT fk_trades_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE
        )""")
    _tenant("trades")

    op.execute("""
        CREATE TABLE contractor_users (
          contractor_id uuid NOT NULL,
          account_id uuid NOT NULL,
          organization_id uuid NOT NULL,
          role varchar(20) NOT NULL DEFAULT 'representative',
          status varchar(20) NOT NULL DEFAULT 'active',
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_contractor_users PRIMARY KEY (contractor_id, account_id),
          CONSTRAINT ck_contractor_users_role CHECK (role IN ('representative', 'staff')),
          CONSTRAINT ck_contractor_users_status CHECK (status IN ('active', 'suspended')),
          CONSTRAINT fk_contractor_users_contractor_id_labour_contractors
            FOREIGN KEY (contractor_id, organization_id)
            REFERENCES labour_contractors (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT fk_contractor_users_account_id_accounts
            FOREIGN KEY (account_id) REFERENCES accounts (id) ON DELETE CASCADE
        )""")
    _tenant("contractor_users")

    op.execute("""
        CREATE TABLE contractor_worker_counters (
          organization_id uuid NOT NULL,
          last_number bigint NOT NULL DEFAULT 0,
          CONSTRAINT pk_contractor_worker_counters PRIMARY KEY (organization_id),
          CONSTRAINT ck_contractor_worker_counters_last_number CHECK (last_number >= 0),
          CONSTRAINT fk_contractor_worker_counters_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE
        )""")
    _tenant("contractor_worker_counters")

    op.execute("""
        CREATE TABLE contractor_workers (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          worker_code varchar(30) NOT NULL,
          contractor_id uuid NOT NULL,
          full_name varchar(150) NOT NULL,
          photo_key varchar(120),
          date_of_birth date,
          gender varchar(30),
          mobile varchar(20),
          language varchar(40),
          id_type varchar(30),
          id_number_enc bytea,
          id_key_id smallint,
          id_hash varchar(64),
          id_last4 varchar(4),
          trade_id uuid NOT NULL,
          skill_level varchar(30) NOT NULL,
          experience_years numeric(4, 1),
          statutory_uan varchar(30),
          pf_no varchar(30),
          esic_no varchar(30),
          status varchar(30) NOT NULL DEFAULT 'pending_verification',
          initiated_by uuid,
          submitted_by_account uuid,
          verified_by uuid,
          verified_at timestamptz,
          biometric_user_code varchar(80),
          qr_ref varchar(120),
          employee_id uuid,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_contractor_workers PRIMARY KEY (id),
          CONSTRAINT uq_contractor_workers_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT uq_contractor_workers_org_worker_code UNIQUE (organization_id, worker_code),
          CONSTRAINT ck_contractor_workers_status CHECK (
            status IN ('pending_verification', 'active', 'inactive', 'blocked', 'demobilised')
          ),
          CONSTRAINT ck_contractor_workers_experience_years
            CHECK (experience_years IS NULL OR experience_years >= 0),
          CONSTRAINT ck_contractor_workers_id_number_all_or_none
            CHECK (num_nonnulls(id_number_enc, id_key_id, id_hash, id_last4) IN (0, 4)),
          CONSTRAINT fk_contractor_workers_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_contractor_workers_contractor_id_labour_contractors
            FOREIGN KEY (contractor_id, organization_id)
            REFERENCES labour_contractors (id, organization_id) ON DELETE RESTRICT,
          CONSTRAINT fk_contractor_workers_trade_id_trades
            FOREIGN KEY (trade_id, organization_id)
            REFERENCES trades (id, organization_id) ON DELETE RESTRICT,
          CONSTRAINT fk_contractor_workers_initiated_by_users
            FOREIGN KEY (initiated_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_contractor_workers_submitted_by_account_accounts
            FOREIGN KEY (submitted_by_account) REFERENCES accounts (id) ON DELETE SET NULL,
          CONSTRAINT fk_contractor_workers_verified_by_users
            FOREIGN KEY (verified_by) REFERENCES users (id) ON DELETE SET NULL,
          CONSTRAINT fk_contractor_workers_employee_id_employees
            FOREIGN KEY (employee_id, organization_id)
            REFERENCES employees (id, organization_id)
        )""")
    op.execute(
        "CREATE INDEX ix_contractor_workers_contractor_status "
        "ON contractor_workers (contractor_id, status)"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_contractor_workers_mobile "
        "ON contractor_workers (organization_id, mobile) WHERE mobile IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_contractor_workers_id_hash "
        "ON contractor_workers (organization_id, id_hash) WHERE id_hash IS NOT NULL"
    )
    _tenant("contractor_workers")

    op.execute("""
        CREATE TABLE contractor_worker_documents (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          worker_id uuid NOT NULL,
          document_type varchar(40) NOT NULL,
          document_number varchar(80),
          issue_date date,
          expiry_date date,
          file_key varchar(120),
          verification_status varchar(20) NOT NULL DEFAULT 'pending',
          verified_by uuid,
          verified_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_contractor_worker_documents PRIMARY KEY (id),
          CONSTRAINT fk_contractor_worker_documents_worker_id_contractor_workers
            FOREIGN KEY (worker_id, organization_id)
            REFERENCES contractor_workers (id, organization_id) ON DELETE CASCADE,
          CONSTRAINT ck_contractor_worker_documents_verification_status CHECK (
            verification_status IN ('pending', 'verified', 'rejected')
          ),
          CONSTRAINT fk_contractor_worker_documents_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_contractor_worker_documents_verified_by_users
            FOREIGN KEY (verified_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_contractor_worker_documents_worker "
        "ON contractor_worker_documents (worker_id)"
    )
    _tenant("contractor_worker_documents")


def downgrade() -> None:
    for table in reversed(TENANT_TABLES):
        op.drop_table(table)
    op.drop_index("uq_labour_contractors_pan_hash", table_name="labour_contractors")
    op.drop_index("uq_labour_contractors_org_code", table_name="labour_contractors")
    op.drop_constraint(
        op.f("ck_labour_contractors_bank_account_all_or_none"),
        "labour_contractors",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_labour_contractors_pan_all_or_none"), "labour_contractors", type_="check"
    )
    for column in (
        "escalation_contact",
        "authorised_representative",
        "bank_account_last4",
        "bank_account_key_id",
        "bank_account_enc",
        "bank_ifsc",
        "bank_name",
        "bank_beneficiary",
        "registration_valid_to",
        "gstin",
        "pan_last4",
        "pan_hash",
        "pan_key_id",
        "pan_enc",
        "address",
        "email",
        "contractor_type",
        "company_name",
        "contractor_code",
    ):
        op.drop_column("labour_contractors", column)
    op.drop_constraint(op.f("ck_labour_contractors_status"), "labour_contractors", type_="check")
    op.create_check_constraint(
        op.f("ck_labour_contractors_status"),
        "labour_contractors",
        "status IN ('active', 'inactive')",
    )
