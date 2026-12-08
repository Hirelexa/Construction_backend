"""trades, contractor logins, contract workers and their documents

Revision ID: 0059
Revises: 0058
Create Date: 2026-12-08 14:00:00

Schema only (docs/HRMS_SCHEMA_AND_STORIES.md section 4.3). Adds ``trades``, ``contractor_users``
(an optional login for a contractor), ``contractor_workers`` (a contract worker is not an
employee: decision D1), ``contractor_worker_documents`` and ``hrms_counters`` (running numbers for
human-readable codes), and widens ``labour_contractors`` with the commercial, tax and bank fields.
The PAN, the worker's ID number and the bank account are stored encrypted with a key id, a keyed
hash where duplicates matter, and the last four digits. ``labour_contractors.status`` gains
``blocked``.
"""

# ruff: noqa: E501, S608

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0059"
down_revision: str | None = "0058"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_TABLES = (
    "hrms_counters",
    "trades",
    "contractor_users",
    "contractor_workers",
    "contractor_worker_documents",
)


def upgrade() -> None:
    op.create_table(
        "hrms_counters",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=30), nullable=False),
        sa.Column("last_number", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_hrms_counters_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("organization_id", "kind", name=op.f("pk_hrms_counters")),
    )
    op.create_table(
        "trades",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(length=30), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("skill_category", sa.String(length=40), nullable=True),
        sa.Column("standard_unit", sa.String(length=20), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="active", nullable=False),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("status IN ('active', 'archived')", name=op.f("ck_trades_status")),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_trades_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trades")),
        sa.UniqueConstraint("id", "organization_id", name="uq_trades_id_organization_id"),
        sa.UniqueConstraint("organization_id", "code", name="uq_trades_organization_id_code"),
    )
    op.create_index("ix_trades_organization_id", "trades", ["organization_id"], unique=False)
    op.create_table(
        "contractor_users",
        sa.Column("contractor_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(length=20), server_default="staff", nullable=False),
        sa.Column("status", sa.String(length=20), server_default="active", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "role IN ('representative', 'staff')", name=op.f("ck_contractor_users_role")
        ),
        sa.CheckConstraint(
            "status IN ('active', 'revoked')", name=op.f("ck_contractor_users_status")
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            name=op.f("fk_contractor_users_account_id_accounts"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["contractor_id", "organization_id"],
            ["labour_contractors.id", "labour_contractors.organization_id"],
            name="fk_contractor_users_contractor_id_labour_contractors",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_contractor_users_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("contractor_id", "account_id", name=op.f("pk_contractor_users")),
    )
    op.create_index(
        "ix_contractor_users_account_id", "contractor_users", ["account_id"], unique=False
    )
    op.create_index(
        "ix_contractor_users_organization_id", "contractor_users", ["organization_id"], unique=False
    )
    op.create_table(
        "contractor_workers",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("worker_code", sa.String(length=30), nullable=False),
        sa.Column("contractor_id", sa.Uuid(), nullable=False),
        sa.Column("full_name", sa.String(length=150), nullable=False),
        sa.Column("photo_key", sa.String(length=120), nullable=True),
        sa.Column("date_of_birth", sa.Date(), nullable=True),
        sa.Column("gender", sa.String(length=20), nullable=True),
        sa.Column("mobile", sa.String(length=20), nullable=True),
        sa.Column("language", sa.String(length=30), nullable=True),
        sa.Column("id_type", sa.String(length=30), nullable=True),
        sa.Column("id_encrypted", sa.LargeBinary(), nullable=True),
        sa.Column("id_key_id", sa.SmallInteger(), nullable=True),
        sa.Column("id_hash", sa.CHAR(length=64), nullable=True),
        sa.Column("id_last4", sa.CHAR(length=4), nullable=True),
        sa.Column("trade_id", sa.Uuid(), nullable=False),
        sa.Column("skill_level", sa.String(length=30), nullable=True),
        sa.Column("experience_years", sa.Numeric(precision=4, scale=1), nullable=True),
        sa.Column("statutory_uan", sa.String(length=20), nullable=True),
        sa.Column("pf_no", sa.String(length=30), nullable=True),
        sa.Column("esic_no", sa.String(length=30), nullable=True),
        sa.Column(
            "status", sa.String(length=20), server_default="pending_verification", nullable=False
        ),
        sa.Column("initiated_by", sa.Uuid(), nullable=True),
        sa.Column("submitted_by_account", sa.Uuid(), nullable=True),
        sa.Column("verified_by", sa.Uuid(), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("biometric_user_code", sa.String(length=40), nullable=True),
        sa.Column("qr_ref", sa.String(length=60), nullable=True),
        sa.Column("employee_id", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('pending_verification', 'active', 'inactive', 'blocked', 'demobilised')",
            name=op.f("ck_contractor_workers_status"),
        ),
        sa.CheckConstraint(
            "experience_years IS NULL OR experience_years >= 0",
            name=op.f("ck_contractor_workers_experience"),
        ),
        sa.CheckConstraint(
            "num_nonnulls(id_encrypted, id_key_id, id_hash, id_last4) IN (0, 4)",
            name=op.f("ck_contractor_workers_id_sealed"),
        ),
        sa.ForeignKeyConstraint(
            ["contractor_id", "organization_id"],
            ["labour_contractors.id", "labour_contractors.organization_id"],
            name="fk_contractor_workers_contractor_id_labour_contractors",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["employee_id", "organization_id"],
            ["employees.id", "employees.organization_id"],
            name="fk_contractor_workers_employee_id_employees",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_contractor_workers_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["trade_id", "organization_id"],
            ["trades.id", "trades.organization_id"],
            name="fk_contractor_workers_trade_id_trades",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_contractor_workers")),
        sa.UniqueConstraint(
            "id", "organization_id", name="uq_contractor_workers_id_organization_id"
        ),
        sa.UniqueConstraint(
            "organization_id", "worker_code", name="uq_contractor_workers_organization_id_code"
        ),
    )
    op.create_index(
        "ix_contractor_workers_contractor_status",
        "contractor_workers",
        ["contractor_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_contractor_workers_organization_id",
        "contractor_workers",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_contractor_workers_trade_id", "contractor_workers", ["trade_id"], unique=False
    )
    op.create_index(
        "uq_contractor_workers_org_id_hash",
        "contractor_workers",
        ["organization_id", "id_hash"],
        unique=True,
        postgresql_where=sa.text("id_hash IS NOT NULL"),
    )
    op.create_index(
        "uq_contractor_workers_org_mobile",
        "contractor_workers",
        ["organization_id", "mobile"],
        unique=True,
        postgresql_where=sa.text("mobile IS NOT NULL"),
    )
    op.create_table(
        "contractor_worker_documents",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("worker_id", sa.Uuid(), nullable=False),
        sa.Column("document_type", sa.String(length=40), nullable=False),
        sa.Column("document_number", sa.String(length=60), nullable=True),
        sa.Column("issue_date", sa.Date(), nullable=True),
        sa.Column("expiry_date", sa.Date(), nullable=True),
        sa.Column("file_key", sa.String(length=120), nullable=True),
        sa.Column(
            "verification_status", sa.String(length=20), server_default="pending", nullable=False
        ),
        sa.Column("verified_by", sa.Uuid(), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "verification_status IN ('pending', 'verified', 'rejected')",
            name=op.f("ck_contractor_worker_documents_status"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_contractor_worker_documents_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["worker_id", "organization_id"],
            ["contractor_workers.id", "contractor_workers.organization_id"],
            name="fk_contractor_worker_documents_worker_id_contractor_workers",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_contractor_worker_documents")),
    )
    op.create_index(
        "ix_contractor_worker_documents_organization_id",
        "contractor_worker_documents",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_contractor_worker_documents_worker_id",
        "contractor_worker_documents",
        ["worker_id"],
        unique=False,
    )
    op.add_column(
        "labour_contractors", sa.Column("contractor_code", sa.String(length=30), nullable=True)
    )
    op.add_column(
        "labour_contractors", sa.Column("company_name", sa.String(length=150), nullable=True)
    )
    op.add_column(
        "labour_contractors", sa.Column("contractor_type", sa.String(length=40), nullable=True)
    )
    op.add_column("labour_contractors", sa.Column("email", sa.String(length=150), nullable=True))
    op.add_column("labour_contractors", sa.Column("address", sa.String(length=300), nullable=True))
    op.add_column("labour_contractors", sa.Column("pan_encrypted", sa.LargeBinary(), nullable=True))
    op.add_column("labour_contractors", sa.Column("pan_key_id", sa.SmallInteger(), nullable=True))
    op.add_column("labour_contractors", sa.Column("pan_hash", sa.CHAR(length=64), nullable=True))
    op.add_column("labour_contractors", sa.Column("pan_last4", sa.CHAR(length=4), nullable=True))
    op.add_column("labour_contractors", sa.Column("gstin", sa.String(length=20), nullable=True))
    op.add_column(
        "labour_contractors", sa.Column("registration_valid_to", sa.Date(), nullable=True)
    )
    op.add_column(
        "labour_contractors", sa.Column("bank_beneficiary", sa.String(length=150), nullable=True)
    )
    op.add_column(
        "labour_contractors", sa.Column("bank_name", sa.String(length=100), nullable=True)
    )
    op.add_column("labour_contractors", sa.Column("bank_ifsc", sa.String(length=20), nullable=True))
    op.add_column(
        "labour_contractors", sa.Column("bank_account_encrypted", sa.LargeBinary(), nullable=True)
    )
    op.add_column(
        "labour_contractors", sa.Column("bank_account_key_id", sa.SmallInteger(), nullable=True)
    )
    op.add_column(
        "labour_contractors", sa.Column("bank_account_last4", sa.CHAR(length=4), nullable=True)
    )
    op.add_column(
        "labour_contractors",
        sa.Column("authorised_representative", sa.String(length=120), nullable=True),
    )
    op.add_column(
        "labour_contractors", sa.Column("escalation_contact", sa.String(length=120), nullable=True)
    )
    op.create_index(
        "uq_labour_contractors_org_code",
        "labour_contractors",
        ["organization_id", "contractor_code"],
        unique=True,
        postgresql_where=sa.text("contractor_code IS NOT NULL"),
    )

    op.drop_constraint(op.f("ck_labour_contractors_status"), "labour_contractors", type_="check")
    op.create_check_constraint(
        op.f("ck_labour_contractors_status"),
        "labour_contractors",
        "status IN ('active', 'inactive', 'blocked')",
    )
    for table in NEW_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} "
            "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
        )


def downgrade() -> None:
    op.execute("SET LOCAL row_security = off")
    op.execute("UPDATE labour_contractors SET status = 'inactive' WHERE status = 'blocked'")
    op.drop_constraint(op.f("ck_labour_contractors_status"), "labour_contractors", type_="check")
    op.create_check_constraint(
        op.f("ck_labour_contractors_status"),
        "labour_contractors",
        "status IN ('active', 'inactive')",
    )
    op.drop_index(
        "uq_labour_contractors_org_code",
        table_name="labour_contractors",
        postgresql_where=sa.text("contractor_code IS NOT NULL"),
    )
    op.drop_column("labour_contractors", "escalation_contact")
    op.drop_column("labour_contractors", "authorised_representative")
    op.drop_column("labour_contractors", "bank_account_last4")
    op.drop_column("labour_contractors", "bank_account_key_id")
    op.drop_column("labour_contractors", "bank_account_encrypted")
    op.drop_column("labour_contractors", "bank_ifsc")
    op.drop_column("labour_contractors", "bank_name")
    op.drop_column("labour_contractors", "bank_beneficiary")
    op.drop_column("labour_contractors", "registration_valid_to")
    op.drop_column("labour_contractors", "gstin")
    op.drop_column("labour_contractors", "pan_last4")
    op.drop_column("labour_contractors", "pan_hash")
    op.drop_column("labour_contractors", "pan_key_id")
    op.drop_column("labour_contractors", "pan_encrypted")
    op.drop_column("labour_contractors", "address")
    op.drop_column("labour_contractors", "email")
    op.drop_column("labour_contractors", "contractor_type")
    op.drop_column("labour_contractors", "company_name")
    op.drop_column("labour_contractors", "contractor_code")
    op.drop_index(
        "ix_contractor_worker_documents_worker_id", table_name="contractor_worker_documents"
    )
    op.drop_index(
        "ix_contractor_worker_documents_organization_id", table_name="contractor_worker_documents"
    )
    op.drop_table("contractor_worker_documents")
    op.drop_index(
        "uq_contractor_workers_org_mobile",
        table_name="contractor_workers",
        postgresql_where=sa.text("mobile IS NOT NULL"),
    )
    op.drop_index(
        "uq_contractor_workers_org_id_hash",
        table_name="contractor_workers",
        postgresql_where=sa.text("id_hash IS NOT NULL"),
    )
    op.drop_index("ix_contractor_workers_trade_id", table_name="contractor_workers")
    op.drop_index("ix_contractor_workers_organization_id", table_name="contractor_workers")
    op.drop_index("ix_contractor_workers_contractor_status", table_name="contractor_workers")
    op.drop_table("contractor_workers")
    op.drop_index("ix_contractor_users_organization_id", table_name="contractor_users")
    op.drop_index("ix_contractor_users_account_id", table_name="contractor_users")
    op.drop_table("contractor_users")
    op.drop_index("ix_trades_organization_id", table_name="trades")
    op.drop_table("trades")
    op.drop_table("hrms_counters")
