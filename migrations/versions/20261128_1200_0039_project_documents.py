"""project documents: files a project keeps for its sales team

Revision ID: 0039
Revises: 0038
Create Date: 2026-11-28 12:00:00

Brochures, cost sheets, plans and agreements belong to a project, not to a customer or a booking.
``documents`` gets a ``project_id`` for them (the same composite foreign key as every project link,
so a file can never point at another organization's project) and the types of the project library.
A project file has no customer and no booking, and a library type must have a project. Everything
else about a file (the virus scan, the 10 MB limit, the allowed types) is the table's
existing rules.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0039"
down_revision: str | None = "0038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_TYPES = (
    "kyc_pan",
    "kyc_aadhaar_masked",
    "kyc_address_proof",
    "kyc_photo",
    "kyc_passport",
    "kyc_other",
    "agreement_signed",
    "sale_deed",
    "payment_proof",
    "other",
)
LIBRARY = (
    "brochure",
    "cost_sheet",
    "application_form",
    "project_plan",
    "floor_plan",
    "unit_plan",
    "municipal_agreement",
    "construction_agreement",
    "rera_document",
)
NEW_TYPES = (*OLD_TYPES[:-1], *LIBRARY, "other")


def _list(values: Sequence[str]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def upgrade() -> None:
    op.execute("ALTER TABLE documents DROP CONSTRAINT ck_documents_doc_type")
    op.execute("ALTER TABLE documents DROP CONSTRAINT ck_documents_has_owner")
    op.execute("ALTER TABLE documents ADD COLUMN project_id uuid")
    op.execute(
        "ALTER TABLE documents ADD CONSTRAINT fk_documents_project_id_projects "
        "FOREIGN KEY (project_id, organization_id) REFERENCES projects (id, organization_id) "
        "ON DELETE RESTRICT"
    )
    op.execute(
        f"ALTER TABLE documents ADD CONSTRAINT ck_documents_doc_type "
        f"CHECK (doc_type IN ({_list(NEW_TYPES)}))"
    )
    op.execute(
        "ALTER TABLE documents ADD CONSTRAINT ck_documents_has_owner "
        "CHECK (customer_id IS NOT NULL OR booking_id IS NOT NULL OR project_id IS NOT NULL)"
    )
    op.execute(
        "ALTER TABLE documents ADD CONSTRAINT ck_documents_project_alone "
        "CHECK (project_id IS NULL OR (customer_id IS NULL AND booking_id IS NULL))"
    )
    op.execute(
        f"ALTER TABLE documents ADD CONSTRAINT ck_documents_library_on_project "
        f"CHECK (doc_type NOT IN ({_list(LIBRARY)}) OR project_id IS NOT NULL)"
    )
    op.execute(
        "CREATE INDEX ix_documents_project ON documents (project_id, created_at DESC) "
        "WHERE project_id IS NOT NULL AND deleted_at IS NULL"
    )


def downgrade() -> None:
    # A project file has no customer or booking to fall back to, so the rows go with the column.
    op.execute(
        "UPDATE documents SET replaced_by = NULL WHERE replaced_by IN "
        "(SELECT id FROM documents WHERE project_id IS NOT NULL)"
    )
    op.execute("DELETE FROM documents WHERE project_id IS NOT NULL")
    op.execute("DROP INDEX ix_documents_project")
    op.execute("ALTER TABLE documents DROP CONSTRAINT ck_documents_library_on_project")
    op.execute("ALTER TABLE documents DROP CONSTRAINT ck_documents_project_alone")
    op.execute("ALTER TABLE documents DROP CONSTRAINT ck_documents_has_owner")
    op.execute("ALTER TABLE documents DROP CONSTRAINT ck_documents_doc_type")
    op.execute("ALTER TABLE documents DROP CONSTRAINT fk_documents_project_id_projects")
    op.execute("ALTER TABLE documents DROP COLUMN project_id")
    op.execute(
        f"ALTER TABLE documents ADD CONSTRAINT ck_documents_doc_type "
        f"CHECK (doc_type IN ({_list(OLD_TYPES)}))"
    )
    op.execute(
        "ALTER TABLE documents ADD CONSTRAINT ck_documents_has_owner "
        "CHECK (customer_id IS NOT NULL OR booking_id IS NOT NULL)"
    )
