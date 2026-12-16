"""organization signature: the authorised signatory's signature image, name and designation

Revision ID: 0090
Revises: 0089
Create Date: 2026-12-16 21:00:00

Each organization can have one signature, a PNG or JPEG kept in the file storage like the logo
(migration 0017). It is printed on demand letters and invoices above "Authorized Signatory".
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0090"
down_revision: str | None = "0089"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE organizations
          ADD COLUMN signature_key varchar(80),
          ADD COLUMN signature_content_type varchar(20),
          ADD COLUMN signatory_name varchar(120),
          ADD COLUMN signatory_title varchar(120)"""
    )
    op.execute(
        "ALTER TABLE organizations ADD CONSTRAINT ck_organizations_signature_content_type "
        "CHECK (signature_content_type in ('image/png', 'image/jpeg'))"
    )
    op.execute(
        "ALTER TABLE organizations ADD CONSTRAINT ck_organizations_signature_complete "
        "CHECK ((signature_key IS NULL) = (signature_content_type IS NULL) "
        "AND (signature_key IS NULL) = (signatory_name IS NULL))"
    )


def downgrade() -> None:
    for name in ("signature_complete", "signature_content_type"):
        op.execute(f"ALTER TABLE organizations DROP CONSTRAINT ck_organizations_{name}")
    op.execute(
        """
        ALTER TABLE organizations
          DROP COLUMN signatory_title,
          DROP COLUMN signatory_name,
          DROP COLUMN signature_content_type,
          DROP COLUMN signature_key"""
    )
