"""organization logo: the file's key, type and version on the organization, and the audit category

Revision ID: 0017
Revises: 0016
Create Date: 2026-11-23 12:00:00

Each organization can have one logo, a PNG or JPEG kept in the file storage. The row keeps only
where it is (``logo_key``), what it is (``logo_content_type``) and a version that only ever goes
up (``logo_version``, also bumped when the logo is removed), so clients can cache by version.

The audit log gets the category ``Organization`` ("Company logo changed", "Company logo removed").

Downgrade: the audit log is append-only (a trigger refuses UPDATE and DELETE), so entries already
written with the new category cannot be rewritten. The old category list is therefore restored
with ``NOT VALID``: it is enforced for every new entry and does not re-check the existing ones.
Logo files already in the storage are left there (the columns that name them are dropped).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_CATEGORIES = (
    "'Roles', 'Users', 'Security', 'Inventory', 'Marketing', 'Partners', 'Owners', 'Leads', "
    "'Sales', 'Finance'"
)
NEW_CATEGORIES = OLD_CATEGORIES + ", 'Organization'"


def upgrade() -> None:
    op.execute("ALTER TABLE audit_log DROP CONSTRAINT ck_audit_log_category")
    op.execute(
        "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_category "
        f"CHECK (category in ({NEW_CATEGORIES}))"
    )

    op.execute(
        """
        ALTER TABLE organizations
          ADD COLUMN logo_key varchar(80),
          ADD COLUMN logo_content_type varchar(20),
          ADD COLUMN logo_version integer NOT NULL DEFAULT 0,
          ADD COLUMN logo_updated_at timestamptz"""
    )
    op.execute(
        "ALTER TABLE organizations ADD CONSTRAINT ck_organizations_logo_content_type "
        "CHECK (logo_content_type in ('image/png', 'image/jpeg'))"
    )
    op.execute(
        "ALTER TABLE organizations ADD CONSTRAINT ck_organizations_logo_version "
        "CHECK (logo_version >= 0)"
    )
    op.execute(
        "ALTER TABLE organizations ADD CONSTRAINT ck_organizations_logo_pair "
        "CHECK ((logo_key IS NULL) = (logo_content_type IS NULL))"
    )


def downgrade() -> None:
    for name in ("logo_pair", "logo_version", "logo_content_type"):
        op.execute(f"ALTER TABLE organizations DROP CONSTRAINT ck_organizations_{name}")
    op.execute(
        """
        ALTER TABLE organizations
          DROP COLUMN logo_updated_at,
          DROP COLUMN logo_version,
          DROP COLUMN logo_content_type,
          DROP COLUMN logo_key"""
    )

    op.execute("ALTER TABLE audit_log DROP CONSTRAINT ck_audit_log_category")
    op.execute(
        "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_category "
        f"CHECK (category in ({OLD_CATEGORIES})) NOT VALID"
    )
