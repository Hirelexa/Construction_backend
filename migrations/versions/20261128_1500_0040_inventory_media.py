"""inventory media: drawings, site layouts and the parking layout, and the tower a drawing is of

Revision ID: 0040
Revises: 0039
Create Date: 2026-11-28 15:00:00

The Inventory page keeps drawings, site layouts and the parking layout. They are project files (the
table's rules for those apply), so the three types are added to the allowed ones and must belong to
a project. A drawing may be of one tower: ``tower_id`` points at it with the same composite foreign
key every organization-scoped link uses, and a file with a tower must be a project file.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0040"
down_revision: str | None = "0039"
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
    "other",
)
MEDIA = ("drawing", "site_layout", "parking_layout")
NEW_TYPES = (*OLD_TYPES[:-1], *MEDIA, "other")
OLD_LIBRARY = OLD_TYPES[9:-1]
NEW_LIBRARY = (*OLD_LIBRARY, *MEDIA)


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
    op.execute("ALTER TABLE documents ADD COLUMN tower_id uuid")
    op.execute(
        "ALTER TABLE documents ADD CONSTRAINT fk_documents_tower_id_towers "
        "FOREIGN KEY (tower_id, organization_id) REFERENCES towers (id, organization_id) "
        "ON DELETE RESTRICT"
    )
    op.execute(
        "ALTER TABLE documents ADD CONSTRAINT ck_documents_tower_on_project "
        "CHECK (tower_id IS NULL OR project_id IS NOT NULL)"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE documents DROP CONSTRAINT ck_documents_tower_on_project")
    op.execute("ALTER TABLE documents DROP CONSTRAINT fk_documents_tower_id_towers")
    op.execute("ALTER TABLE documents DROP COLUMN tower_id")
    # The media files have no older type to fall back to, so the rows go.
    op.execute("UPDATE documents SET replaced_by = NULL WHERE replaced_by IN "
               f"(SELECT id FROM documents WHERE doc_type IN ({_list(MEDIA)}))")
    op.execute(f"DELETE FROM documents WHERE doc_type IN ({_list(MEDIA)})")
    _retype(OLD_TYPES, OLD_LIBRARY)
