"""lead preferences: property types, purchase timeline, city and NRI

Revision ID: 0028
Revises: 0027
Create Date: 2026-11-26 15:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PROPERTY_TYPES = "'1 BHK', '2 BHK', '3 BHK', '4 BHK', '5+ BHK', 'Villa', 'Plot', 'Commercial'"
TIMELINES = "'immediate', '30_days', '90_days', '6_months', 'later'"


def upgrade() -> None:
    # Defaults make the two NOT NULL columns instant to add, and every existing lead "none chosen".
    op.execute(
        "ALTER TABLE leads "
        "ADD COLUMN property_types varchar(20)[] NOT NULL DEFAULT '{}', "
        "ADD COLUMN purchase_timeline varchar(12), "
        "ADD COLUMN city varchar(80), "
        "ADD COLUMN nri boolean NOT NULL DEFAULT false"
    )
    op.execute(
        "ALTER TABLE leads ADD CONSTRAINT ck_leads_property_types "
        f"CHECK (property_types <@ ARRAY[{PROPERTY_TYPES}]::varchar(20)[])"
    )
    op.execute(
        "ALTER TABLE leads ADD CONSTRAINT ck_leads_purchase_timeline "
        f"CHECK (purchase_timeline IN ({TIMELINES}))"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE leads "
        "DROP COLUMN nri, DROP COLUMN city, DROP COLUMN purchase_timeline, "
        "DROP COLUMN property_types"
    )
