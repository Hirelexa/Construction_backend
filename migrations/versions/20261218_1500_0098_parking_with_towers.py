"""parking is set up with the towers and sold as priced packages

* ``towers.parking_levels``: how many basement levels (B1 .. Bn) a tower has.
* ``parking_areas.tower_id``: the tower a parking area was set up with.
* ``parking_price_options``: the parking packages a flat can be sold with (B1, B1+B2, B2+B2 ...),
  each with one price for the whole package. Row level security like the other inventory tables.
* ``bookings``: the parking entitlement can name a package (``parking_type`` ``package``,
  ``parking_level`` such as ``B1+B2``), not only one level of B1 or B2.

Revision ID: 0098
Revises: 0097
Create Date: 2026-12-18 15:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0098"
down_revision: str | None = "0097"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "parking_price_options"
LEVEL_PATTERN = "^B[0-9]{1,2}(\\+B[0-9]{1,2}){0,3}$"


def upgrade() -> None:
    op.add_column(
        "towers",
        sa.Column("parking_levels", sa.SmallInteger(), nullable=False, server_default="0"),
    )
    op.create_check_constraint(
        "ck_towers_parking_levels", "towers", "parking_levels BETWEEN 0 AND 10"
    )
    op.add_column("parking_areas", sa.Column("tower_id", sa.Uuid(), nullable=True))

    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(20), nullable=False),
        sa.Column("price", sa.Numeric(14, 2), nullable=False),
        sa.Column("sort_order", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("price >= 0", name=op.f("ck_parking_price_options_price")),
        sa.CheckConstraint(f"code ~ '{LEVEL_PATTERN}'", name=op.f("ck_parking_price_options_code")),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_parking_price_options_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name=op.f("fk_parking_price_options_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_parking_price_options")),
        sa.UniqueConstraint(
            "project_id", "code", name=op.f("uq_parking_price_options_project_id_code")
        ),
    )
    op.create_index(op.f("ix_parking_price_options_organization_id"), TABLE, ["organization_id"])
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {TABLE}_tenant ON {TABLE} "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )

    op.execute("ALTER TABLE bookings DROP CONSTRAINT ck_bookings_parking_level")
    op.execute("ALTER TABLE bookings DROP CONSTRAINT ck_bookings_parking_type")
    op.execute("ALTER TABLE bookings ALTER COLUMN parking_level TYPE varchar(20)")
    op.execute(
        "ALTER TABLE bookings ADD CONSTRAINT ck_bookings_parking_type CHECK (parking_type IN "
        "('open', 'covered', 'side_by_side', 'back_to_back', 'package'))"
    )
    op.execute(
        "ALTER TABLE bookings ADD CONSTRAINT ck_bookings_parking_level CHECK "
        f"(parking_level IS NULL OR (parking_level ~ '{LEVEL_PATTERN}' "
        "AND parking_type IS NOT NULL))"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE bookings DROP CONSTRAINT ck_bookings_parking_level")
    op.execute("ALTER TABLE bookings DROP CONSTRAINT ck_bookings_parking_type")
    op.execute(
        "UPDATE bookings SET parking_type = 'side_by_side', parking_level = 'B1' "
        "WHERE parking_type = 'package'"
    )
    op.execute(
        "ALTER TABLE bookings ADD CONSTRAINT ck_bookings_parking_type CHECK (parking_type IN "
        "('open', 'covered', 'side_by_side', 'back_to_back'))"
    )
    op.execute(
        "ALTER TABLE bookings ADD CONSTRAINT ck_bookings_parking_level CHECK "
        "(parking_level IS NULL OR (parking_level IN ('B1', 'B2') AND parking_type IS NOT NULL))"
    )
    op.execute("ALTER TABLE bookings ALTER COLUMN parking_level TYPE varchar(10)")
    op.execute(f"DROP POLICY IF EXISTS {TABLE}_tenant ON {TABLE}")
    op.drop_table(TABLE)
    op.drop_column("parking_areas", "tower_id")
    op.drop_constraint("ck_towers_parking_levels", "towers", type_="check")
    op.drop_column("towers", "parking_levels")
