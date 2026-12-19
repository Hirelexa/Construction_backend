"""project foundation registers: land, legal and approvals

* ``land_parcels``, ``land_owners``, ``land_documents`` and ``land_allocations``: the Land &
  Ownership page.
* ``legal_records``, ``legal_risks`` and ``legal_obligations``: the Legal Documentation page.
* ``approvals`` and ``approval_follow_ups``: the Liaisoning & Approvals page.

Every table has row level security by organization, like the other project tables.

Revision ID: 0103
Revises: 0102
Create Date: 2026-12-19 11:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0103"
down_revision: str | None = "0102"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


TABLES = (
    "land_parcels",
    "land_owners",
    "land_documents",
    "land_allocations",
    "legal_records",
    "legal_risks",
    "legal_obligations",
    "approvals",
    "approval_follow_ups",
)


def upgrade() -> None:
    op.create_table(
        "approvals",
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("authority", sa.String(length=120), nullable=False),
        sa.Column("category", sa.String(length=20), nullable=False),
        sa.Column("applicability", sa.String(length=20), nullable=False),
        sa.Column("target_date", sa.Date(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("application_number", sa.String(length=60), nullable=True),
        sa.Column("application_date", sa.Date(), nullable=True),
        sa.Column("government_fee", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("approval_date", sa.Date(), nullable=True),
        sa.Column("expiry_date", sa.Date(), nullable=True),
        sa.Column("liaison_officer", sa.String(length=120), nullable=True),
        sa.Column("supporting_documents", sa.String(length=300), nullable=True),
        sa.Column("remarks", sa.Text(), nullable=True),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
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
            "applicability IN ('required', 'not_required', 'under_assessment')",
            name=op.f("ck_approvals_applicability"),
        ),
        sa.CheckConstraint(
            "category IN ('land', 'building', 'environment', 'fire_safety', 'aviation', 'rera', 'utilities', 'occupancy')",
            name=op.f("ck_approvals_category"),
        ),
        sa.CheckConstraint(
            "status IN ('not_started', 'pending', 'under_review', 'approved', 'correction_required')",
            name=op.f("ck_approvals_status"),
        ),
        sa.CheckConstraint(
            "approval_date IS NULL OR expiry_date IS NULL OR expiry_date >= approval_date",
            name=op.f("ck_approvals_dates"),
        ),
        sa.CheckConstraint(
            "government_fee IS NULL OR government_fee >= 0", name=op.f("ck_approvals_fee")
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_approvals_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_approvals_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_approvals")),
        sa.UniqueConstraint("id", "organization_id", name="uq_approvals_id_organization_id"),
        sa.UniqueConstraint("project_id", "number", name="uq_approvals_project_id_number"),
    )
    op.create_index(
        op.f("ix_approvals_organization_id"), "approvals", ["organization_id"], unique=False
    )
    op.create_table(
        "land_allocations",
        sa.Column("landowner_share_percent", sa.Numeric(precision=5, scale=2), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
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
            "landowner_share_percent BETWEEN 0 AND 100", name=op.f("ck_land_allocations_share")
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_land_allocations_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_land_allocations_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_land_allocations")),
        sa.UniqueConstraint("project_id", name="uq_land_allocations_project_id"),
    )
    op.create_index(
        op.f("ix_land_allocations_organization_id"),
        "land_allocations",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "land_parcels",
        sa.Column("survey_number", sa.String(length=60), nullable=False),
        sa.Column("village", sa.String(length=120), nullable=True),
        sa.Column("area_sqm", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("net_developable_sqm", sa.Numeric(precision=14, scale=2), nullable=True),
        sa.Column("acquisition_type", sa.String(length=20), nullable=False),
        sa.Column("acquisition_date", sa.Date(), nullable=True),
        sa.Column("acquisition_cost", sa.Numeric(precision=16, scale=2), nullable=True),
        sa.Column("registration_number", sa.String(length=60), nullable=True),
        sa.Column("title_status", sa.String(length=20), nullable=False),
        sa.Column("encumbrance_status", sa.String(length=20), nullable=False),
        sa.Column("conversion_status", sa.String(length=20), nullable=False),
        sa.Column("boundary_north", sa.String(length=200), nullable=True),
        sa.Column("boundary_south", sa.String(length=200), nullable=True),
        sa.Column("boundary_east", sa.String(length=200), nullable=True),
        sa.Column("boundary_west", sa.String(length=200), nullable=True),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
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
            "acquisition_type IN ('purchase', 'joint_development', 'lease', 'inheritance', 'other')",
            name=op.f("ck_land_parcels_acquisition_type"),
        ),
        sa.CheckConstraint(
            "conversion_status IN ('approved', 'pending', 'not_applicable')",
            name=op.f("ck_land_parcels_conversion"),
        ),
        sa.CheckConstraint(
            "encumbrance_status IN ('clear', 'restricted', 'under_review')",
            name=op.f("ck_land_parcels_encumbrance"),
        ),
        sa.CheckConstraint(
            "title_status IN ('verified', 'approved', 'under_review', 'pending', 'correction_required')",
            name=op.f("ck_land_parcels_title_status"),
        ),
        sa.CheckConstraint(
            "acquisition_cost IS NULL OR acquisition_cost >= 0", name=op.f("ck_land_parcels_cost")
        ),
        sa.CheckConstraint("area_sqm > 0", name=op.f("ck_land_parcels_area")),
        sa.CheckConstraint(
            "net_developable_sqm IS NULL OR (net_developable_sqm >= 0 AND net_developable_sqm <= area_sqm)",
            name=op.f("ck_land_parcels_net_area"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_land_parcels_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_land_parcels_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_land_parcels")),
        sa.UniqueConstraint("id", "organization_id", name="uq_land_parcels_id_organization_id"),
        sa.UniqueConstraint("project_id", "number", name="uq_land_parcels_project_id_number"),
    )
    op.create_index(
        op.f("ix_land_parcels_organization_id"), "land_parcels", ["organization_id"], unique=False
    )
    op.create_table(
        "legal_obligations",
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("related_agreement", sa.String(length=120), nullable=True),
        sa.Column("responsible_person", sa.String(length=120), nullable=True),
        sa.Column("due_date", sa.Date(), nullable=True),
        sa.Column("priority", sa.String(length=10), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=True),
        sa.Column("deliverable_details", sa.Text(), nullable=True),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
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
            "priority IN ('low', 'medium', 'high')", name=op.f("ck_legal_obligations_priority")
        ),
        sa.CheckConstraint(
            "status IN ('open', 'pending', 'under_review', 'completed')",
            name=op.f("ck_legal_obligations_status"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_legal_obligations_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_legal_obligations_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_legal_obligations")),
        sa.UniqueConstraint("project_id", "number", name="uq_legal_obligations_project_id_number"),
    )
    op.create_index(
        op.f("ix_legal_obligations_organization_id"),
        "legal_obligations",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "legal_records",
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("category", sa.String(length=80), nullable=False),
        sa.Column("version", sa.String(length=20), nullable=False),
        sa.Column("owner", sa.String(length=120), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=True),
        sa.Column("expiry_date", sa.Date(), nullable=True),
        sa.Column("confidentiality", sa.String(length=20), nullable=False),
        sa.Column("file_reference", sa.String(length=200), nullable=True),
        sa.Column("observations", sa.Text(), nullable=True),
        sa.Column("approval_history", sa.String(length=500), nullable=True),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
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
            "confidentiality IN ('internal', 'restricted', 'confidential')",
            name=op.f("ck_legal_records_confidentiality"),
        ),
        sa.CheckConstraint(
            "status IN ('verified', 'approved', 'under_review', 'pending', 'correction_required')",
            name=op.f("ck_legal_records_status"),
        ),
        sa.CheckConstraint(
            "effective_date IS NULL OR expiry_date IS NULL OR expiry_date >= effective_date",
            name=op.f("ck_legal_records_dates"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_legal_records_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_legal_records_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_legal_records")),
        sa.UniqueConstraint("project_id", "number", name="uq_legal_records_project_id_number"),
    )
    op.create_index(
        op.f("ix_legal_records_organization_id"), "legal_records", ["organization_id"], unique=False
    )
    op.create_table(
        "approval_follow_ups",
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("approval_id", sa.Uuid(), nullable=False),
        sa.Column("owner", sa.String(length=120), nullable=True),
        sa.Column("due_date", sa.Date(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("communication_date", sa.Date(), nullable=True),
        sa.Column("remarks", sa.Text(), nullable=True),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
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
            "status IN ('open', 'pending', 'done')", name=op.f("ck_approval_follow_ups_status")
        ),
        sa.ForeignKeyConstraint(
            ["approval_id", "organization_id"],
            ["approvals.id", "approvals.organization_id"],
            name="fk_approval_follow_ups_approval_id_approvals",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_approval_follow_ups_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_approval_follow_ups_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_approval_follow_ups")),
        sa.UniqueConstraint(
            "project_id", "number", name="uq_approval_follow_ups_project_id_number"
        ),
    )
    op.create_index(
        op.f("ix_approval_follow_ups_organization_id"),
        "approval_follow_ups",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "land_documents",
        sa.Column("parcel_id", sa.Uuid(), nullable=True),
        sa.Column("category", sa.String(length=30), nullable=False),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("version", sa.String(length=20), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=True),
        sa.Column("expiry_date", sa.Date(), nullable=True),
        sa.Column("file_reference", sa.String(length=200), nullable=True),
        sa.Column("responsible_person", sa.String(length=120), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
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
            "category IN ('title_deed', 'sale_deed', 'encumbrance_certificate', 'survey_plan', 'mutation_record', 'development_agreement', 'power_of_attorney', 'land_conversion_approval', 'property_tax', 'legal_opinion')",
            name=op.f("ck_land_documents_category"),
        ),
        sa.CheckConstraint(
            "status IN ('verified', 'approved', 'under_review', 'pending', 'correction_required')",
            name=op.f("ck_land_documents_status"),
        ),
        sa.CheckConstraint(
            "effective_date IS NULL OR expiry_date IS NULL OR expiry_date >= effective_date",
            name=op.f("ck_land_documents_dates"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_land_documents_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["parcel_id", "organization_id"],
            ["land_parcels.id", "land_parcels.organization_id"],
            name="fk_land_documents_parcel_id_land_parcels",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_land_documents_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_land_documents")),
    )
    op.create_index(
        op.f("ix_land_documents_organization_id"),
        "land_documents",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "land_owners",
        sa.Column("parcel_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("ownership_type", sa.String(length=20), nullable=False),
        sa.Column("share_percent", sa.Numeric(precision=5, scale=2), nullable=False),
        sa.Column("settlement_status", sa.String(length=20), nullable=False),
        sa.Column("contact", sa.String(length=120), nullable=True),
        sa.Column("ownership_document", sa.String(length=200), nullable=True),
        sa.Column("development_agreement", sa.String(length=120), nullable=True),
        sa.Column("consideration_type", sa.String(length=20), nullable=True),
        sa.Column("allocation_note", sa.String(length=60), nullable=True),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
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
            "consideration_type IS NULL OR consideration_type IN ('cash', 'area_share', 'revenue_share', 'hybrid')",
            name=op.f("ck_land_owners_consideration"),
        ),
        sa.CheckConstraint(
            "ownership_type IN ('individual', 'joint', 'corporate')",
            name=op.f("ck_land_owners_ownership_type"),
        ),
        sa.CheckConstraint(
            "settlement_status IN ('pending', 'settled')", name=op.f("ck_land_owners_settlement")
        ),
        sa.CheckConstraint(
            "share_percent > 0 AND share_percent <= 100", name=op.f("ck_land_owners_share")
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_land_owners_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["parcel_id", "organization_id"],
            ["land_parcels.id", "land_parcels.organization_id"],
            name="fk_land_owners_parcel_id_land_parcels",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_land_owners_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_land_owners")),
        sa.UniqueConstraint("project_id", "number", name="uq_land_owners_project_id_number"),
    )
    op.create_index(
        op.f("ix_land_owners_organization_id"), "land_owners", ["organization_id"], unique=False
    )
    op.create_table(
        "legal_risks",
        sa.Column("reference", sa.String(length=60), nullable=True),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("risk_type", sa.String(length=20), nullable=False),
        sa.Column("parcel_id", sa.Uuid(), nullable=True),
        sa.Column("risk_level", sa.String(length=10), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("case_authority", sa.String(length=120), nullable=True),
        sa.Column("next_review_date", sa.Date(), nullable=True),
        sa.Column("responsible_person", sa.String(length=120), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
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
            "risk_level IN ('low', 'medium', 'high')", name=op.f("ck_legal_risks_risk_level")
        ),
        sa.CheckConstraint(
            "risk_type IN ('encumbrance', 'mortgage', 'litigation', 'boundary_query', 'other')",
            name=op.f("ck_legal_risks_risk_type"),
        ),
        sa.CheckConstraint(
            "status IN ('open', 'under_review', 'resolved', 'closed')",
            name=op.f("ck_legal_risks_status"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_legal_risks_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["parcel_id", "organization_id"],
            ["land_parcels.id", "land_parcels.organization_id"],
            name="fk_legal_risks_parcel_id_land_parcels",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_legal_risks_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_legal_risks")),
        sa.UniqueConstraint("project_id", "number", name="uq_legal_risks_project_id_number"),
    )
    op.create_index(
        op.f("ix_legal_risks_organization_id"), "legal_risks", ["organization_id"], unique=False
    )

    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_tenant ON {table} "
            "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
        )


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"DROP POLICY IF EXISTS {table}_tenant ON {table}")
    op.drop_index(op.f("ix_legal_risks_organization_id"), table_name="legal_risks")
    op.drop_table("legal_risks")
    op.drop_index(op.f("ix_land_owners_organization_id"), table_name="land_owners")
    op.drop_table("land_owners")
    op.drop_index(op.f("ix_land_documents_organization_id"), table_name="land_documents")
    op.drop_table("land_documents")
    op.drop_index(op.f("ix_approval_follow_ups_organization_id"), table_name="approval_follow_ups")
    op.drop_table("approval_follow_ups")
    op.drop_index(op.f("ix_legal_records_organization_id"), table_name="legal_records")
    op.drop_table("legal_records")
    op.drop_index(op.f("ix_legal_obligations_organization_id"), table_name="legal_obligations")
    op.drop_table("legal_obligations")
    op.drop_index(op.f("ix_land_parcels_organization_id"), table_name="land_parcels")
    op.drop_table("land_parcels")
    op.drop_index(op.f("ix_land_allocations_organization_id"), table_name="land_allocations")
    op.drop_table("land_allocations")
    op.drop_index(op.f("ix_approvals_organization_id"), table_name="approvals")
    op.drop_table("approvals")
