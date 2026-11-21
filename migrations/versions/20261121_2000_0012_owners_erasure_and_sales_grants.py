"""owners: customer erasure, and the Sales executive owners permissions

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-21 20:00:00

- ``customers.anonymized_at``: an erased customer keeps its row (bookings point at it) with the
  personal fields blanked, so the contact check allows a customer with neither phone nor email
  once it is anonymised (docs/OWNERS_REQUIREMENTS.md section 3).
- Existing "Sales executive" roles get ``owners:view`` and ``owners:edit`` (section 8), as roles
  created from now on do.

The lead source shown in the extended booking columns (section 5) comes from ``lead_sources`` and
``leads.source_id``, which migration 0009 already creates.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SALES_GRANTS = ("owners:view", "owners:edit")


def upgrade() -> None:
    op.execute("ALTER TABLE customers ADD COLUMN anonymized_at timestamptz")
    op.execute("ALTER TABLE customers DROP CONSTRAINT ck_customers_has_contact")
    op.execute(
        "ALTER TABLE customers ADD CONSTRAINT ck_customers_has_contact "
        "CHECK (phone_e164 IS NOT NULL OR email IS NOT NULL OR anonymized_at IS NOT NULL)"
    )

    for permission in SALES_GRANTS:
        op.execute(
            "INSERT INTO role_permissions (role_id, permission) "
            f"SELECT id, '{permission}' FROM roles WHERE name = 'Sales executive' "
            "ON CONFLICT DO NOTHING"
        )


def downgrade() -> None:
    for permission in SALES_GRANTS:
        op.execute(
            f"DELETE FROM role_permissions WHERE permission = '{permission}' "
            "AND role_id IN (SELECT id FROM roles WHERE name = 'Sales executive')"
        )
    op.execute("ALTER TABLE customers DROP CONSTRAINT ck_customers_has_contact")
    op.execute(
        "ALTER TABLE customers ADD CONSTRAINT ck_customers_has_contact "
        "CHECK (phone_e164 IS NOT NULL OR email IS NOT NULL)"
    )
    op.execute("ALTER TABLE customers DROP COLUMN anonymized_at")
