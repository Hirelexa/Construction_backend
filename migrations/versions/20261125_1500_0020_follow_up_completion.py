"""lead activities: a follow-up's due time, and completing one

Revision ID: 0020
Revises: 0019
Create Date: 2026-11-25 15:00:00

Lead activities are append-only (a trigger refuses UPDATE and DELETE), so a follow-up cannot be
marked done in place. Instead a ``follow_up_done`` entry points at it through ``ref_id``. A follow-up
also keeps its own due time in ``follow_up_at``, so a lead can have several and the lead's next one
is the earliest that is not completed. The ``email`` type is for emails sent to a lead from the
app (added here so one migration changes the allowed types once).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_TYPES = (
    "note, call, follow_up, status_change, assignment, source_change, duplicate, merge, import, "
    "archive, restore"
)
NEW = ("follow_up_done", "email")
TYPES = (
    "note",
    "call",
    "follow_up",
    "follow_up_done",
    "email",
    "status_change",
    "assignment",
    "source_change",
    "duplicate",
    "merge",
    "import",
    "archive",
    "restore",
)


def _list(values: Sequence[str]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def upgrade() -> None:
    op.execute("ALTER TABLE lead_activities DROP CONSTRAINT ck_lead_activities_type")
    op.execute(
        f"ALTER TABLE lead_activities ADD CONSTRAINT ck_lead_activities_type "
        f"CHECK (type IN ({_list(TYPES)}))"
    )
    op.execute("ALTER TABLE lead_activities ADD COLUMN follow_up_at timestamptz")
    op.execute("ALTER TABLE lead_activities ADD COLUMN ref_id uuid")
    op.execute(
        "ALTER TABLE lead_activities ADD CONSTRAINT fk_lead_activities_ref_id_lead_activities "
        "FOREIGN KEY (ref_id) REFERENCES lead_activities (id) ON DELETE RESTRICT"
    )
    op.execute(
        "CREATE INDEX ix_lead_activities_ref ON lead_activities (ref_id) WHERE ref_id IS NOT NULL"
    )


def downgrade() -> None:
    # Entries cannot be deleted (append-only), so a downgrade is refused while any entry uses what
    # this migration added.
    op.execute(f"""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM lead_activities WHERE type IN ({_list(NEW)})) THEN
            RAISE EXCEPTION 'lead_activities has follow_up_done or email entries; cannot downgrade';
          END IF;
        END $$""")
    op.execute("DROP INDEX ix_lead_activities_ref")
    op.execute(
        "ALTER TABLE lead_activities DROP CONSTRAINT fk_lead_activities_ref_id_lead_activities"
    )
    op.execute("ALTER TABLE lead_activities DROP COLUMN ref_id")
    op.execute("ALTER TABLE lead_activities DROP COLUMN follow_up_at")
    op.execute("ALTER TABLE lead_activities DROP CONSTRAINT ck_lead_activities_type")
    op.execute(
        f"ALTER TABLE lead_activities ADD CONSTRAINT ck_lead_activities_type "
        f"CHECK (type IN ({_list(OLD_TYPES.split(', '))}))"
    )
