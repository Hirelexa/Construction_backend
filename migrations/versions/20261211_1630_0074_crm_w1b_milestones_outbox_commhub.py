"""Wave 1B: CRM domain outbox (T4), Communication Hub calls & multi-entity messaging (S27),
and configurable tower/unit milestone templates & verification queue (S19, S20).

Revision ID: 0078
Revises: 0077
Create Date: 2026-12-11 16:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0078"
down_revision: str | None = "0077"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_TENANT_TABLES = (
    "crm_domain_events_outbox",
    "call_logs",
    "milestone_templates",
    "milestone_template_items",
    "unit_milestones",
)

OLD_TRIGGERS = "'on_booking', 'on_agreement', 'on_registration', 'on_date', 'on_stage'"
ALL_TRIGGERS = (
    "'on_booking', 'on_agreement', 'on_registration', 'on_date', 'on_stage', "
    "'booking', 'date', 'tower_construction', 'unit_construction', 'registration_handover'"
)
MILESTONE_TRIGGER_SQL = (
    "'booking', 'date', 'tower_construction', 'unit_construction', 'registration_handover'"
)


def _enable_rls(table_name: str) -> None:
    op.execute(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {table_name}_tenant ON {table_name} "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )


def _disable_rls(table_name: str) -> None:
    op.execute(f"DROP POLICY IF EXISTS {table_name}_tenant ON {table_name}")


def upgrade() -> None:
    # 1. Domain event outbox (T4)
    op.create_table(
        "crm_domain_events_outbox",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("entity_type", sa.String(length=40), nullable=False),
        sa.Column("entity_id", sa.Uuid(), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("status", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column("attempts", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint(
            "char_length(event_type) BETWEEN 1 AND 64",
            name=op.f("ck_crm_domain_events_outbox_event_type"),
        ),
        sa.CheckConstraint(
            "char_length(entity_type) BETWEEN 1 AND 40",
            name=op.f("ck_crm_domain_events_outbox_entity_type"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'processed', 'failed')",
            name=op.f("ck_crm_domain_events_outbox_status"),
        ),
        sa.CheckConstraint("attempts >= 0", name=op.f("ck_crm_domain_events_outbox_attempts")),
        sa.CheckConstraint(
            "jsonb_typeof(payload) = 'object' AND octet_length(payload::text) <= 16384",
            name=op.f("ck_crm_domain_events_outbox_payload"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_crm_domain_events_outbox_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_crm_domain_events_outbox_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_crm_domain_events_outbox")),
    )
    op.create_index(
        "ix_crm_domain_events_outbox_organization_id",
        "crm_domain_events_outbox",
        ["organization_id"],
    )
    op.create_index(
        "ix_crm_domain_events_outbox_due",
        "crm_domain_events_outbox",
        ["status", "next_attempt_at"],
        postgresql_where=sa.text("status IN ('pending', 'failed')"),
    )
    op.create_index(
        "ix_crm_domain_events_outbox_project",
        "crm_domain_events_outbox",
        ["project_id", sa.text("created_at DESC")],
    )

    # 2. Communication Hub call_logs + multi-entity outreach_messages (S27)
    op.create_table(
        "call_logs",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("entity_type", sa.String(length=20), server_default="lead", nullable=False),
        sa.Column("entity_id", sa.Uuid(), nullable=False),
        sa.Column("lead_id", sa.Uuid(), nullable=True),
        sa.Column("direction", sa.String(length=12), server_default="outbound", nullable=False),
        sa.Column("phone_e164", sa.String(length=20), nullable=False),
        sa.Column("status", sa.String(length=20), server_default="completed", nullable=False),
        sa.Column("outcome", sa.String(length=40), nullable=True),
        sa.Column("duration_seconds", sa.Integer(), server_default="0", nullable=False),
        sa.Column("notes", sa.String(length=1000), server_default="", nullable=False),
        sa.Column("provider_ref", sa.String(length=200), nullable=True),
        sa.Column("logged_by", sa.Uuid(), nullable=True),
        sa.Column(
            "called_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint(
            "entity_type IN ('lead', 'customer', 'partner')",
            name=op.f("ck_call_logs_entity_type"),
        ),
        sa.CheckConstraint(
            "direction IN ('outbound', 'inbound')", name=op.f("ck_call_logs_direction")
        ),
        sa.CheckConstraint(
            "status IN ('initiated', 'connected', 'no_answer', 'busy', 'failed', 'completed')",
            name=op.f("ck_call_logs_status"),
        ),
        sa.CheckConstraint("duration_seconds >= 0", name=op.f("ck_call_logs_duration")),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_call_logs_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_call_logs_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["lead_id", "project_id", "organization_id"],
            ["leads.id", "leads.project_id", "leads.organization_id"],
            name="fk_call_logs_lead_id_leads",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["logged_by"],
            ["users.id"],
            name=op.f("fk_call_logs_logged_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_call_logs")),
    )
    op.create_index("ix_call_logs_organization_id", "call_logs", ["organization_id"])
    op.create_index(
        "ix_call_logs_project_called",
        "call_logs",
        ["project_id", sa.text("called_at DESC"), sa.text("id DESC")],
    )
    op.create_index(
        "ix_call_logs_entity", "call_logs", ["entity_type", "entity_id", sa.text("called_at DESC")]
    )

    op.execute("ALTER TABLE outreach_messages NO FORCE ROW LEVEL SECURITY")
    op.alter_column("outreach_messages", "lead_id", existing_type=sa.Uuid(), nullable=True)
    op.add_column(
        "outreach_messages",
        sa.Column("entity_type", sa.String(length=20), server_default="lead", nullable=False),
    )
    op.add_column("outreach_messages", sa.Column("entity_id", sa.Uuid(), nullable=True))
    op.execute(
        "UPDATE outreach_messages SET entity_id = lead_id WHERE entity_id IS NULL AND lead_id IS NOT NULL"
    )
    op.create_check_constraint(
        op.f("ck_outreach_messages_entity_type"),
        "outreach_messages",
        "entity_type IN ('lead', 'customer', 'partner')",
    )
    op.create_index(
        "ix_outreach_messages_entity",
        "outreach_messages",
        ["entity_type", "entity_id"],
        postgresql_where=sa.text("entity_id IS NOT NULL"),
    )
    op.execute("ALTER TABLE outreach_messages FORCE ROW LEVEL SECURITY")

    # 3. Milestone Templates, Unit Milestones & Tower Extensions (S19, S20)
    op.create_table(
        "milestone_templates",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("description", sa.String(length=500), server_default="", nullable=False),
        sa.Column("total_slabs", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("is_default", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint(
            "char_length(name) BETWEEN 1 AND 120", name=op.f("ck_milestone_templates_name")
        ),
        sa.CheckConstraint(
            "total_slabs >= 0 AND total_slabs <= 250",
            name=op.f("ck_milestone_templates_total_slabs"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_milestone_templates_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_milestone_templates_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_milestone_templates_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_milestone_templates")),
        sa.UniqueConstraint("id", "organization_id", name="uq_milestone_templates_id_org"),
        sa.UniqueConstraint("project_id", "name", name="uq_milestone_templates_project_id_name"),
    )
    op.create_index(
        "ix_milestone_templates_organization_id", "milestone_templates", ["organization_id"]
    )

    op.create_table(
        "milestone_template_items",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("template_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.SmallInteger(), nullable=False),
        sa.Column("code", sa.String(length=20), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("trigger_type", sa.String(length=30), nullable=False),
        sa.Column(
            "default_percent", sa.Numeric(precision=5, scale=2), server_default="0", nullable=False
        ),
        sa.Column("due_in_days", sa.SmallInteger(), server_default="7", nullable=False),
        sa.Column(
            "requires_evidence", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column("slab_number", sa.SmallInteger(), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint("seq > 0", name=op.f("ck_milestone_template_items_seq")),
        sa.CheckConstraint(
            "char_length(code) BETWEEN 1 AND 20", name=op.f("ck_milestone_template_items_code")
        ),
        sa.CheckConstraint(
            "char_length(name) BETWEEN 1 AND 120", name=op.f("ck_milestone_template_items_name")
        ),
        sa.CheckConstraint(
            f"trigger_type IN ({MILESTONE_TRIGGER_SQL})",
            name=op.f("ck_milestone_template_items_trigger_type"),
        ),
        sa.CheckConstraint(
            "default_percent >= 0 AND default_percent <= 100",
            name=op.f("ck_milestone_template_items_default_percent"),
        ),
        sa.CheckConstraint(
            "due_in_days >= 0", name=op.f("ck_milestone_template_items_due_in_days")
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_milestone_template_items_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["template_id", "organization_id"],
            ["milestone_templates.id", "milestone_templates.organization_id"],
            name="fk_milestone_template_items_template_id_milestone_templates",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_milestone_template_items")),
        sa.UniqueConstraint("template_id", "code", name="uq_milestone_template_items_tpl_code"),
        sa.UniqueConstraint("template_id", "seq", name="uq_milestone_template_items_tpl_seq"),
    )
    op.create_index(
        "ix_milestone_template_items_organization_id",
        "milestone_template_items",
        ["organization_id"],
    )

    op.create_table(
        "unit_milestones",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("tower_id", sa.Uuid(), nullable=False),
        sa.Column("unit_id", sa.Uuid(), nullable=False),
        sa.Column("template_item_id", sa.Uuid(), nullable=True),
        sa.Column("seq", sa.SmallInteger(), nullable=False),
        sa.Column("code", sa.String(length=20), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column(
            "trigger_type",
            sa.String(length=30),
            server_default="unit_construction",
            nullable=False,
        ),
        sa.Column("status", sa.String(length=20), server_default="yet_to_start", nullable=False),
        sa.Column("baseline_date", sa.Date(), nullable=True),
        sa.Column("revised_forecast_date", sa.Date(), nullable=True),
        sa.Column("actual_approved_date", sa.Date(), nullable=True),
        sa.Column("submitted_by", sa.Uuid(), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("verified_by", sa.Uuid(), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rejection_reason", sa.String(length=500), nullable=True),
        sa.Column(
            "evidence_doc_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint("seq > 0", name=op.f("ck_unit_milestones_seq")),
        sa.CheckConstraint(
            "char_length(code) BETWEEN 1 AND 20", name=op.f("ck_unit_milestones_code")
        ),
        sa.CheckConstraint(
            "char_length(name) BETWEEN 1 AND 120", name=op.f("ck_unit_milestones_name")
        ),
        sa.CheckConstraint(
            f"trigger_type IN ({MILESTONE_TRIGGER_SQL})",
            name=op.f("ck_unit_milestones_trigger_type"),
        ),
        sa.CheckConstraint(
            "status IN ('yet_to_start', 'in_progress', 'submitted', 'approved', 'rejected')",
            name=op.f("ck_unit_milestones_status"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_unit_milestones_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_unit_milestones_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tower_id", "organization_id"],
            ["towers.id", "towers.organization_id"],
            name="fk_unit_milestones_tower_id_towers",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["unit_id", "organization_id"],
            ["units.id", "units.organization_id"],
            name="fk_unit_milestones_unit_id_units",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["submitted_by"],
            ["users.id"],
            name=op.f("fk_unit_milestones_submitted_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["verified_by"],
            ["users.id"],
            name=op.f("fk_unit_milestones_verified_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_unit_milestones")),
        sa.UniqueConstraint("unit_id", "seq", name="uq_unit_milestones_unit_id_seq"),
    )
    op.create_index("ix_unit_milestones_organization_id", "unit_milestones", ["organization_id"])
    op.create_index("ix_unit_milestones_status", "unit_milestones", ["project_id", "status"])
    op.create_index(
        "ix_unit_milestones_tower_unit", "unit_milestones", ["tower_id", "unit_id", "seq"]
    )

    op.add_column(
        "construction_milestones", sa.Column("template_item_id", sa.Uuid(), nullable=True)
    )
    op.add_column("construction_milestones", sa.Column("code", sa.String(length=20), nullable=True))
    op.add_column(
        "construction_milestones",
        sa.Column(
            "trigger_type",
            sa.String(length=30),
            server_default="tower_construction",
            nullable=False,
        ),
    )
    op.add_column("construction_milestones", sa.Column("baseline_date", sa.Date(), nullable=True))
    op.add_column(
        "construction_milestones", sa.Column("revised_forecast_date", sa.Date(), nullable=True)
    )
    op.add_column(
        "construction_milestones", sa.Column("actual_approved_date", sa.Date(), nullable=True)
    )
    op.add_column(
        "construction_milestones",
        sa.Column(
            "approval_status", sa.String(length=20), server_default="pending", nullable=False
        ),
    )
    op.add_column("construction_milestones", sa.Column("submitted_by", sa.Uuid(), nullable=True))
    op.add_column(
        "construction_milestones",
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("construction_milestones", sa.Column("verified_by", sa.Uuid(), nullable=True))
    op.add_column(
        "construction_milestones",
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "construction_milestones",
        sa.Column("rejection_reason", sa.String(length=500), nullable=True),
    )
    op.add_column(
        "construction_milestones",
        sa.Column(
            "evidence_doc_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        op.f("ck_construction_milestones_trigger_type"),
        "construction_milestones",
        f"trigger_type IN ({MILESTONE_TRIGGER_SQL})",
    )
    op.create_check_constraint(
        op.f("ck_construction_milestones_approval_status"),
        "construction_milestones",
        "approval_status IN ('pending', 'submitted', 'approved', 'rejected')",
    )
    op.create_foreign_key(
        op.f("fk_construction_milestones_submitted_by_users"),
        "construction_milestones",
        "users",
        ["submitted_by"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        op.f("fk_construction_milestones_verified_by_users"),
        "construction_milestones",
        "users",
        ["verified_by"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_construction_milestones_approval_queue",
        "construction_milestones",
        ["project_id", "approval_status"],
    )

    # Existing rows must be visible while the widened trigger checks are validated.
    for tbl in ("payment_plan_milestones", "booking_milestones"):
        op.execute(f"ALTER TABLE {tbl} NO FORCE ROW LEVEL SECURITY")

    # 4. Widen payment milestone trigger columns for Wave 2B triggers without breaking legacy values
    op.drop_constraint(
        op.f("ck_payment_plan_milestones_trigger"), "payment_plan_milestones", type_="check"
    )
    op.alter_column(
        "payment_plan_milestones",
        "trigger",
        existing_type=sa.String(length=15),
        type_=sa.String(length=30),
        existing_nullable=False,
    )
    op.create_check_constraint(
        op.f("ck_payment_plan_milestones_trigger"),
        "payment_plan_milestones",
        f"trigger IN ({ALL_TRIGGERS})",
    )

    op.drop_constraint(op.f("ck_booking_milestones_trigger"), "booking_milestones", type_="check")
    op.alter_column(
        "booking_milestones",
        "trigger",
        existing_type=sa.String(length=15),
        type_=sa.String(length=30),
        existing_nullable=False,
    )
    op.create_check_constraint(
        op.f("ck_booking_milestones_trigger"),
        "booking_milestones",
        f"trigger IN ({ALL_TRIGGERS})",
    )

    for tbl in ("payment_plan_milestones", "booking_milestones"):
        op.execute(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY")

    for tbl in NEW_TENANT_TABLES:
        _enable_rls(tbl)


def downgrade() -> None:
    for tbl in reversed(NEW_TENANT_TABLES):
        _disable_rls(tbl)

    for tbl in ("booking_milestones", "payment_plan_milestones", "outreach_messages"):
        op.execute(f"ALTER TABLE {tbl} NO FORCE ROW LEVEL SECURITY")

    op.drop_constraint(op.f("ck_booking_milestones_trigger"), "booking_milestones", type_="check")
    op.execute(f"DELETE FROM booking_milestones WHERE trigger NOT IN ({OLD_TRIGGERS})")
    op.alter_column(
        "booking_milestones",
        "trigger",
        existing_type=sa.String(length=30),
        type_=sa.String(length=15),
        existing_nullable=False,
    )
    op.create_check_constraint(
        op.f("ck_booking_milestones_trigger"),
        "booking_milestones",
        f"trigger IN ({OLD_TRIGGERS})",
    )

    op.drop_constraint(
        op.f("ck_payment_plan_milestones_trigger"), "payment_plan_milestones", type_="check"
    )
    op.execute(f"DELETE FROM payment_plan_milestones WHERE trigger NOT IN ({OLD_TRIGGERS})")
    op.alter_column(
        "payment_plan_milestones",
        "trigger",
        existing_type=sa.String(length=30),
        type_=sa.String(length=15),
        existing_nullable=False,
    )
    op.create_check_constraint(
        op.f("ck_payment_plan_milestones_trigger"),
        "payment_plan_milestones",
        f"trigger IN ({OLD_TRIGGERS})",
    )

    op.drop_index("ix_construction_milestones_approval_queue", table_name="construction_milestones")
    op.drop_constraint(
        op.f("fk_construction_milestones_verified_by_users"),
        "construction_milestones",
        type_="foreignkey",
    )
    op.drop_constraint(
        op.f("fk_construction_milestones_submitted_by_users"),
        "construction_milestones",
        type_="foreignkey",
    )
    op.drop_constraint(
        op.f("ck_construction_milestones_approval_status"),
        "construction_milestones",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_construction_milestones_trigger_type"),
        "construction_milestones",
        type_="check",
    )
    for col in (
        "evidence_doc_ids",
        "rejection_reason",
        "verified_at",
        "verified_by",
        "submitted_at",
        "submitted_by",
        "approval_status",
        "actual_approved_date",
        "revised_forecast_date",
        "baseline_date",
        "trigger_type",
        "code",
        "template_item_id",
    ):
        op.drop_column("construction_milestones", col)

    op.drop_index("ix_unit_milestones_tower_unit", table_name="unit_milestones")
    op.drop_index("ix_unit_milestones_status", table_name="unit_milestones")
    op.drop_index("ix_unit_milestones_organization_id", table_name="unit_milestones")
    op.drop_table("unit_milestones")

    op.drop_index(
        "ix_milestone_template_items_organization_id", table_name="milestone_template_items"
    )
    op.drop_table("milestone_template_items")

    op.drop_index("ix_milestone_templates_organization_id", table_name="milestone_templates")
    op.drop_table("milestone_templates")

    op.drop_index("ix_outreach_messages_entity", table_name="outreach_messages")
    op.drop_constraint(op.f("ck_outreach_messages_entity_type"), "outreach_messages", type_="check")
    op.drop_column("outreach_messages", "entity_id")
    op.drop_column("outreach_messages", "entity_type")
    op.execute("DELETE FROM outreach_messages WHERE lead_id IS NULL")
    op.alter_column("outreach_messages", "lead_id", existing_type=sa.Uuid(), nullable=False)

    op.drop_index("ix_call_logs_entity", table_name="call_logs")
    op.drop_index("ix_call_logs_project_called", table_name="call_logs")
    op.drop_index("ix_call_logs_organization_id", table_name="call_logs")
    op.drop_table("call_logs")

    op.drop_index("ix_crm_domain_events_outbox_project", table_name="crm_domain_events_outbox")
    op.drop_index("ix_crm_domain_events_outbox_due", table_name="crm_domain_events_outbox")
    op.drop_index(
        "ix_crm_domain_events_outbox_organization_id", table_name="crm_domain_events_outbox"
    )
    op.drop_table("crm_domain_events_outbox")

    for tbl in ("booking_milestones", "payment_plan_milestones", "outreach_messages"):
        op.execute(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY")
