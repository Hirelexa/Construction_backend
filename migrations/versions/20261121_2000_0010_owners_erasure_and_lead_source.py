"""owners: customer erasure, lead source, and the Sales executive owners permissions

Revision ID: 0010
Revises: 0009
Create Date: 2026-11-21 20:00:00

- ``customers.anonymized_at``: an erased customer keeps its row (bookings point at it) with the
  personal fields blanked, so the contact check allows a customer with neither phone nor email
  once it is anonymised (docs/OWNERS_REQUIREMENTS.md section 3).
- ``lead_sources`` (schema/leads.sql) and ``leads.source_id``, so the extended booking columns can
  show the lead source (section 5). The Leads module adds sub-sources and the rest.
- Existing "Sales executive" roles get ``owners:view`` and ``owners:edit`` (section 8), as roles
  created from now on do.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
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

    op.execute("""
        CREATE TABLE lead_sources (
          id uuid NOT NULL DEFAULT gen_random_uuid(),
          organization_id uuid NOT NULL,
          name citext NOT NULL,
          kind varchar(20) NOT NULL,
          is_active boolean NOT NULL DEFAULT true,
          sort_order smallint NOT NULL DEFAULT 0,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT pk_lead_sources PRIMARY KEY (id),
          CONSTRAINT ck_lead_sources_kind CHECK (kind IN ('digital', 'offline', 'built_in')),
          CONSTRAINT uq_lead_sources_organization_id_name UNIQUE (organization_id, name),
          CONSTRAINT uq_lead_sources_id_organization_id UNIQUE (id, organization_id),
          CONSTRAINT fk_lead_sources_organization_id_organizations
            FOREIGN KEY (organization_id) REFERENCES organizations (id) ON DELETE CASCADE
        )""")
    op.execute("CREATE INDEX ix_lead_sources_organization_id ON lead_sources (organization_id)")
    op.execute("ALTER TABLE lead_sources ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE lead_sources FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY lead_sources_tenant ON lead_sources "
        "USING (organization_id = app_org_id())"
    )
    op.execute("ALTER TABLE leads ADD COLUMN source_id uuid")
    op.execute(
        "ALTER TABLE leads ADD CONSTRAINT fk_leads_source_id_lead_sources "
        "FOREIGN KEY (source_id, organization_id) REFERENCES lead_sources (id, organization_id)"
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
    op.execute("ALTER TABLE leads DROP CONSTRAINT fk_leads_source_id_lead_sources")
    op.execute("ALTER TABLE leads DROP COLUMN source_id")
    op.execute("DROP POLICY lead_sources_tenant ON lead_sources")
    op.execute("DROP TABLE lead_sources")
    op.execute("ALTER TABLE customers DROP CONSTRAINT ck_customers_has_contact")
    op.execute(
        "ALTER TABLE customers ADD CONSTRAINT ck_customers_has_contact "
        "CHECK (phone_e164 IS NOT NULL OR email IS NOT NULL)"
    )
    op.execute("ALTER TABLE customers DROP COLUMN anonymized_at")
