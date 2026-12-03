"""a booking's milestones may add up to its price before GST

Revision ID: 0052
Revises: 0051
Create Date: 2026-12-03 16:00:00

(Written as 0049 on top of 0048; renumbered to follow the HRMS migrations 0049-0051 when
development was merged in, so the history keeps a single head.)

Since 0046 a payment plan is a share of the price before GST, and each invoice adds the booking's
GST. The deferred check on a booking's milestones still required them to add up to the agreement
value (GST included), so applying a plan to a booking with GST failed at commit. The check now
accepts either total: the agreement value, or the agreement value less its "GST (...)" charge
lines (schedules applied before 0046 keep the first).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0052"
down_revision: str | None = "0051"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BODY = """
CREATE OR REPLACE FUNCTION check_booking_milestone_total() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  target uuid;
  agreed numeric;
  state varchar;
  total numeric;
  cnt integer;
  gst numeric;
BEGIN
  IF TG_TABLE_NAME = 'bookings' THEN
    target := NEW.id;
  ELSIF TG_OP = 'DELETE' THEN
    target := OLD.booking_id;
  ELSE
    target := NEW.booking_id;
  END IF;
  SELECT agreement_value, status INTO agreed, state FROM bookings WHERE id = target;
  IF NOT FOUND OR state = 'cancelled' THEN
    RETURN NULL;
  END IF;
  SELECT count(*), COALESCE(sum(amount), 0) INTO cnt, total FROM booking_milestones
    WHERE booking_id = target;
  IF cnt = 0 OR total = agreed THEN
    RETURN NULL;
  END IF;
  SELECT COALESCE(sum(amount), 0) INTO gst FROM charge_lines
    WHERE booking_id = target AND left(name, 5) = 'GST (';
  IF total <> agreed - gst THEN
    RAISE EXCEPTION 'milestones of booking % add up to % but should be % (or % before GST)',
      target, total, agreed, agreed - gst;
  END IF;
  RETURN NULL;
END;
$$"""

_OLD = """
CREATE OR REPLACE FUNCTION check_booking_milestone_total() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  target uuid;
  agreed numeric;
  state varchar;
  total numeric;
  cnt integer;
BEGIN
  IF TG_TABLE_NAME = 'bookings' THEN
    target := NEW.id;
  ELSIF TG_OP = 'DELETE' THEN
    target := OLD.booking_id;
  ELSE
    target := NEW.booking_id;
  END IF;
  SELECT agreement_value, status INTO agreed, state FROM bookings WHERE id = target;
  IF NOT FOUND OR state = 'cancelled' THEN
    RETURN NULL;
  END IF;
  SELECT count(*), COALESCE(sum(amount), 0) INTO cnt, total FROM booking_milestones
    WHERE booking_id = target;
  IF cnt > 0 AND total <> agreed THEN
    RAISE EXCEPTION 'milestones of booking % add up to % but the agreement value is %',
      target, total, agreed;
  END IF;
  RETURN NULL;
END;
$$"""


def upgrade() -> None:
    op.execute(_BODY)


def downgrade() -> None:
    op.execute(_OLD)
