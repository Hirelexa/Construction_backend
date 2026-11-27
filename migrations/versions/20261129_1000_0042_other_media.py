"""other pictures on the Inventory page, each with a description

Revision ID: 0042
Revises: 0041
Create Date: 2026-11-29 10:00:00

Besides drawings, site layouts and the parking layout, the Inventory page keeps other pictures of
the project. They are project files like the rest, so the new ``media_other`` type is added to the
allowed ones and to the ones that must belong to a project. What the picture shows is written in
``description`` (1 to 500 characters); only this type has one, and it must have one.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0042"
down_revision: str | None = "0041"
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
    "brochure",
    "cost_sheet",
    "application_form",
    "project_plan",
    "floor_plan",
    "unit_plan",
    "municipal_agreement",
    "construction_agreement",
    "rera_document",
    "drawing",
    "site_layout",
    "parking_layout",
    "other",
)
OLD_LIBRARY = OLD_TYPES[9:-1]
NEW_TYPES = (*OLD_TYPES[:-1], "media_other", "other")
NEW_LIBRARY = (*OLD_LIBRARY, "media_other")


def _list(values: Sequence[str]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _retype(types: Sequence[str], library: Sequence[str]) -> None:
    op.execute("ALTER TABLE documents DROP CONSTRAINT ck_documents_doc_type")
    op.execute("ALTER TABLE documents DROP CONSTRAINT ck_documents_library_on_project")
    op.execute(
        f"ALTER TABLE documents ADD CONSTRAINT ck_documents_doc_type "
        f"CHECK (doc_type IN ({_list(types)}))"
    )
    op.execute(
        f"ALTER TABLE documents ADD CONSTRAINT ck_documents_library_on_project "
        f"CHECK (doc_type NOT IN ({_list(library)}) OR project_id IS NOT NULL)"
    )


def upgrade() -> None:
    _retype(NEW_TYPES, NEW_LIBRARY)
    op.execute("ALTER TABLE documents ADD COLUMN description varchar(500)")
    op.execute(
        "ALTER TABLE documents ADD CONSTRAINT ck_documents_description "
        "CHECK (char_length(description) BETWEEN 1 AND 500)"
    )
    op.execute(
        "ALTER TABLE documents ADD CONSTRAINT ck_documents_media_other_described "
        "CHECK ((doc_type = 'media_other') = (description IS NOT NULL))"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE documents DROP CONSTRAINT ck_documents_media_other_described")
    op.execute("ALTER TABLE documents DROP CONSTRAINT ck_documents_description")
    # The other pictures have no older type to fall back to, so the rows go.
    op.execute(
        "UPDATE documents SET replaced_by = NULL WHERE replaced_by IN "
        "(SELECT id FROM documents WHERE doc_type = 'media_other')"
    )
    op.execute("DELETE FROM documents WHERE doc_type = 'media_other'")
    op.execute("ALTER TABLE documents DROP COLUMN description")
    _retype(OLD_TYPES, OLD_LIBRARY)
