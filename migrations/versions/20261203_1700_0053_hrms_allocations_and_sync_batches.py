"""hrms allocations and biometric sync batches

Revision ID: 0053
Revises: 0052
Create Date: 2026-12-03 17:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0053"
down_revision: str | None = "0052"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE hrms_rosters ADD COLUMN IF NOT EXISTS role_title varchar(120)")
    op.execute("ALTER TABLE hrms_rosters ADD COLUMN IF NOT EXISTS supervisor_name varchar(120)")
    op.execute(
        "ALTER TABLE hrms_rosters ADD COLUMN IF NOT EXISTS allocation_pct "
        "smallint NOT NULL DEFAULT 100"
    )
    op.execute(
        "DO $$ BEGIN "
        "ALTER TABLE hrms_rosters ADD CONSTRAINT ck_hrms_rosters_allocation_pct "
        "CHECK (allocation_pct >= 1 AND allocation_pct <= 100); "
        "EXCEPTION WHEN duplicate_object THEN NULL; END $$"
    )

    op.execute("""
        CREATE TABLE IF NOT EXISTS hrms_biometric_sync_batches (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          device_id uuid NOT NULL,
          batch_code varchar(60) NOT NULL,
          received_count integer NOT NULL DEFAULT 0,
          processed_count integer NOT NULL DEFAULT 0,
          failed_count integer NOT NULL DEFAULT 0,
          status varchar(20) NOT NULL DEFAULT 'success',
          error_summary varchar(400),
          reconciled boolean NOT NULL DEFAULT false,
          reconciled_at timestamptz,
          synced_at timestamptz NOT NULL DEFAULT now(),
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_hrms_biometric_sync_batches PRIMARY KEY (id),
          CONSTRAINT ck_hrms_biometric_sync_batches_counts CHECK (
            received_count >= 0 AND processed_count >= 0 AND failed_count >= 0
            AND processed_count + failed_count <= received_count
          ),
          CONSTRAINT ck_hrms_biometric_sync_batches_status
            CHECK (status IN ('success', 'partial', 'failed')),
          CONSTRAINT uq_hrms_biometric_sync_batches_org_code
            UNIQUE (organization_id, batch_code),
          CONSTRAINT fk_hrms_biometric_sync_batches_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_hrms_biometric_sync_batches_device_id_biometric_devices
            FOREIGN KEY (device_id, organization_id)
            REFERENCES biometric_devices (id, organization_id) ON DELETE CASCADE
        )""")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_hrms_biometric_sync_batches_organization_id "
        "ON hrms_biometric_sync_batches (organization_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_hrms_biometric_sync_batches_device_id "
        "ON hrms_biometric_sync_batches (device_id, synced_at)"
    )
    op.execute("ALTER TABLE hrms_biometric_sync_batches ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE hrms_biometric_sync_batches FORCE ROW LEVEL SECURITY")
    op.execute(
        "DO $$ BEGIN "
        "CREATE POLICY hrms_biometric_sync_batches_tenant ON hrms_biometric_sync_batches "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id()); "
        "EXCEPTION WHEN duplicate_object THEN NULL; END $$"
    )


def downgrade() -> None:
    op.execute("DROP POLICY hrms_biometric_sync_batches_tenant ON hrms_biometric_sync_batches")
    op.execute("DROP TABLE hrms_biometric_sync_batches")
    op.execute("ALTER TABLE hrms_rosters DROP CONSTRAINT ck_hrms_rosters_allocation_pct")
    op.execute("ALTER TABLE hrms_rosters DROP COLUMN allocation_pct")
    op.execute("ALTER TABLE hrms_rosters DROP COLUMN supervisor_name")
    op.execute("ALTER TABLE hrms_rosters DROP COLUMN role_title")
