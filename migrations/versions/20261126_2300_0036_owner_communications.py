"""owner communications: emails, WhatsApp messages and calls to the owner of a booking

Revision ID: 0036
Revises: 0035
Create Date: 2026-11-26 23:00:00

One row per message or call, with what came of it (opened, replied, bounced). The Communication
page's reports are worked out from these rows. Row level security follows schema/auth.sql: a session
sees only its organization's rows.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0036"
down_revision: str | None = "0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE owner_communications (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          project_id uuid NOT NULL,
          booking_id uuid NOT NULL,
          channel varchar(10) NOT NULL,
          subject varchar(200) NOT NULL,
          status varchar(10) NOT NULL DEFAULT 'sent',
          sent_by uuid,
          sent_at timestamptz NOT NULL DEFAULT now(),
          opened_at timestamptz,
          replied_at timestamptz,
          bounced_at timestamptz,
          CONSTRAINT pk_owner_communications PRIMARY KEY (id),
          CONSTRAINT ck_owner_communications_channel
            CHECK (channel IN ('email', 'whatsapp', 'call')),
          CONSTRAINT ck_owner_communications_status
            CHECK (status IN ('sent', 'opened', 'replied', 'bounced')),
          CONSTRAINT ck_owner_communications_subject
            CHECK (char_length(subject) BETWEEN 1 AND 200),
          CONSTRAINT ck_owner_communications_replied
            CHECK ((status = 'replied') = (replied_at IS NOT NULL)),
          CONSTRAINT ck_owner_communications_bounced
            CHECK ((status = 'bounced') = (bounced_at IS NOT NULL)),
          CONSTRAINT fk_owner_communications_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE,
          CONSTRAINT fk_owner_communications_booking_id_bookings
            FOREIGN KEY (booking_id, project_id, organization_id)
            REFERENCES bookings (id, project_id, organization_id) ON DELETE RESTRICT,
          CONSTRAINT fk_owner_communications_sent_by_users
            FOREIGN KEY (sent_by) REFERENCES users (id) ON DELETE SET NULL
        )""")
    op.execute(
        "CREATE INDEX ix_owner_communications_organization_id "
        "ON owner_communications (organization_id)"
    )
    op.execute(
        "CREATE INDEX ix_owner_communications_project_sent "
        "ON owner_communications (project_id, channel, sent_at DESC)"
    )
    op.execute("CREATE INDEX ix_owner_communications_booking ON owner_communications (booking_id)")
    op.execute("ALTER TABLE owner_communications ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE owner_communications FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY owner_communications_tenant ON owner_communications "
        "USING (organization_id = app_org_id())"
    )


def downgrade() -> None:
    op.execute("DROP POLICY owner_communications_tenant ON owner_communications")
    op.execute("DROP TABLE owner_communications")
