"""the facts the Agreement of Sale and the demand letter print

Revision ID: 0046
Revises: 0045
Create Date: 2026-12-02 10:00:00

The Agreement of Sale (Fern) names each buyer's occupation, the flat's area statement (carpet,
balcony, walls, common area, undivided land share) and the size of its parking bay. The demand
letter asks the buyer to pay into the project's collection account, printed in full.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0046"
down_revision: str | None = "0045"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_AREAS = ("balcony_area", "walls_area", "common_area", "land_share")


def upgrade() -> None:
    op.execute(
        "ALTER TABLE projects "
        "ADD COLUMN collection_account_name varchar(120), "
        "ADD COLUMN collection_account_no varchar(30), "
        "ADD COLUMN collection_ifsc varchar(11), "
        "ADD COLUMN collection_bank varchar(100), "
        "ADD COLUMN collection_branch varchar(100), "
        "ADD CONSTRAINT ck_projects_collection_account_no CHECK "
        "(collection_account_no ~ '^[0-9]{6,30}$'), "
        "ADD CONSTRAINT ck_projects_collection_ifsc CHECK "
        "(collection_ifsc ~ '^[A-Z]{4}0[A-Z0-9]{6}$')"
    )
    op.execute("ALTER TABLE customers ADD COLUMN occupation varchar(100)")
    op.execute(
        "ALTER TABLE units "
        + ", ".join(f"ADD COLUMN {c} numeric(10, 2)" for c in _AREAS)
        + ", "
        + ", ".join(f"ADD CONSTRAINT ck_units_{c} CHECK ({c} >= 0)" for c in _AREAS)
    )
    op.execute("ALTER TABLE bookings ADD COLUMN parking_size varchar(40)")


def downgrade() -> None:
    op.execute("ALTER TABLE bookings DROP COLUMN parking_size")
    op.execute(
        "ALTER TABLE units "
        + ", ".join(f"DROP CONSTRAINT ck_units_{c}" for c in _AREAS)
        + ", "
        + ", ".join(f"DROP COLUMN {c}" for c in _AREAS)
    )
    op.execute("ALTER TABLE customers DROP COLUMN occupation")
    op.execute(
        "ALTER TABLE projects "
        "DROP CONSTRAINT ck_projects_collection_ifsc, "
        "DROP CONSTRAINT ck_projects_collection_account_no, "
        "DROP COLUMN collection_branch, "
        "DROP COLUMN collection_bank, "
        "DROP COLUMN collection_ifsc, "
        "DROP COLUMN collection_account_no, "
        "DROP COLUMN collection_account_name"
    )
