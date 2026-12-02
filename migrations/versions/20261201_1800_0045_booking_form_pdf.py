"""booking form as printed: basement parking, six sign-offs, terms per project, cancellation charge

Revision ID: 0045
Revises: 0044
Create Date: 2026-12-01 18:00:00

The printed booking form (Fern) asks for parking by basement level (B1, B2) and bay type (side by
side, back to back), carries six signature boxes, and its terms name the project's permits and a
cancellation charge when the Agreement of Sale is not signed in time. Projects keep their own terms
and charge; a booking keeps the terms the customer accepted, its sign-offs and any charge levied
when it was cancelled.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0045"
down_revision: str | None = "0044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE projects "
        "ADD COLUMN booking_terms jsonb, "
        "ADD COLUMN aos_cancellation_charge numeric(14, 2), "
        "ADD CONSTRAINT ck_projects_booking_terms CHECK (booking_terms IS NULL OR "
        "(jsonb_typeof(booking_terms) = 'array' AND octet_length(booking_terms::text) <= 20000)), "
        "ADD CONSTRAINT ck_projects_aos_cancellation_charge CHECK (aos_cancellation_charge >= 0)"
    )
    op.execute("ALTER TABLE bookings DROP CONSTRAINT ck_bookings_parking_type")
    op.execute("ALTER TABLE bookings ALTER COLUMN parking_type TYPE varchar(20)")
    op.execute(
        "ALTER TABLE bookings "
        "ADD COLUMN parking_level varchar(10), "
        "ADD COLUMN signatures jsonb NOT NULL DEFAULT '{}'::jsonb, "
        "ADD COLUMN terms_snapshot jsonb, "
        "ADD COLUMN cancellation_charge numeric(14, 2), "
        "ADD CONSTRAINT ck_bookings_parking_type CHECK (parking_type IN "
        "('open', 'covered', 'side_by_side', 'back_to_back')), "
        "ADD CONSTRAINT ck_bookings_parking_level CHECK (parking_level IS NULL OR "
        "(parking_level IN ('B1', 'B2') AND parking_type IS NOT NULL)), "
        "ADD CONSTRAINT ck_bookings_signatures CHECK (jsonb_typeof(signatures) = 'object' "
        "AND octet_length(signatures::text) <= 4096), "
        "ADD CONSTRAINT ck_bookings_terms_snapshot CHECK (terms_snapshot IS NULL OR "
        "(jsonb_typeof(terms_snapshot) = 'array' "
        "AND octet_length(terms_snapshot::text) <= 20000)), "
        "ADD CONSTRAINT ck_bookings_cancellation_charge CHECK (cancellation_charge IS NULL OR "
        "(cancellation_charge >= 0 AND status = 'cancelled'))"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE bookings "
        "DROP CONSTRAINT ck_bookings_cancellation_charge, "
        "DROP CONSTRAINT ck_bookings_terms_snapshot, "
        "DROP CONSTRAINT ck_bookings_signatures, "
        "DROP CONSTRAINT ck_bookings_parking_level, "
        "DROP CONSTRAINT ck_bookings_parking_type, "
        "DROP COLUMN cancellation_charge, "
        "DROP COLUMN terms_snapshot, "
        "DROP COLUMN signatures, "
        "DROP COLUMN parking_level"
    )
    op.execute(
        "UPDATE bookings SET parking_type = 'covered' WHERE parking_type IN "
        "('side_by_side', 'back_to_back')"
    )
    op.execute("ALTER TABLE bookings ALTER COLUMN parking_type TYPE varchar(10)")
    op.execute(
        "ALTER TABLE bookings ADD CONSTRAINT ck_bookings_parking_type "
        "CHECK (parking_type IN ('open', 'covered'))"
    )
    op.execute(
        "ALTER TABLE projects "
        "DROP CONSTRAINT ck_projects_aos_cancellation_charge, "
        "DROP CONSTRAINT ck_projects_booking_terms, "
        "DROP COLUMN aos_cancellation_charge, "
        "DROP COLUMN booking_terms"
    )
