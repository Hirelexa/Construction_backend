"""sales planning, payments and cash flow (Bonsai SP-CF v1)

Additive only. New tables for sales and marketing plans (with immutable version snapshots), payment
rules, billing previews and batches, payment evidence, follow-ups, customer loans, refund requests,
cash flow scenarios, jobs, forecasts and entries, and the shared planning tables (idempotency,
audit, approval bindings, exceptions, configuration, files, imports, event ledger). Adds
``sales_targets.plan_id`` (rows published by an active plan), the four planning approval subjects,
and the new permission keys (granted to existing roles on the Roles screen).

Rollback: ``alembic downgrade 0119`` drops every table this migration created, the column and the
two approval check constraints return to their old form. Approval requests of the new subjects must
be deleted first (the downgrade refuses while any exist); the granted permission keys are removed.

Revision ID: 0120
Revises: 0119
Create Date: 2026-12-21 11:32:15.000884
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0120"
down_revision: str | None = "0119"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


NEW_TABLES = (
    "planning_event_ledger",
    "billing_certificates",
    "billing_previews",
    "forecast_jobs",
    "planning_audit",
    "planning_configurations",
    "planning_exceptions",
    "planning_files",
    "planning_idempotency",
    "planning_imports",
    "sales_plans",
    "billing_batches",
    "forecast_scenarios",
    "marketing_plans",
    "payment_milestone_mappings",
    "payment_plan_versions",
    "sales_plan_lines",
    "sales_plan_versions",
    "cashflow_forecasts",
    "marketing_plan_channels",
    "marketing_plan_versions",
    "planning_approval_bindings",
    "forecast_entries",
    "billing_obligations",
    "customer_loans",
    "sales_plan_fulfilments",
    "billing_obligation_invoices",
    "collection_followups",
    "loan_disbursements",
    "payment_submissions",
    "refund_requests",
)

OLD_SUBJECTS = (
    "'project_activation', 'legal_clearance', 'area_baseline', 'design_freeze', 'budget_approval'"
)
NEW_SUBJECTS = OLD_SUBJECTS + ", 'sales_plan', 'marketing_plan', 'billing_batch', 'refund_request'"
# Rows nobody may change afterwards: the version snapshots, certificates and the audit trail.
APPEND_ONLY = (
    "sales_plan_versions",
    "marketing_plan_versions",
    "billing_certificates",
    "planning_audit",
    "billing_obligation_invoices",
)
PLANNING_PREFIXES = (
    "sales_planning:",
    "marketing_planning:",
    "billing_rules:",
    "billing:",
    "payment_evidence:",
    "collections:",
    "loans:",
    "refunds:",
    "forecast:",
    "planning:",
)
GRANT_TABLES = (
    ("role_permissions", "roles", "r.is_system IS NOT TRUE"),
    ("module_role_permissions", "module_roles", "r.module_id = 'crm'"),
)


def _tenant_rls(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {table}_tenant ON {table} "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )


def _forbid_changes(table: str) -> None:
    op.execute(
        f"CREATE OR REPLACE FUNCTION {table}_immutable() RETURNS trigger AS $$ "
        f"BEGIN RAISE EXCEPTION '{table} rows are never changed or deleted' "
        "USING ERRCODE = 'restrict_violation'; END; $$ LANGUAGE plpgsql"
    )
    op.execute(
        f"CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION {table}_immutable()"
    )


def _set_subjects(subjects: str) -> None:
    for table in ("approval_workflows", "approval_requests"):
        op.drop_constraint(op.f(f"ck_{table}_subject_type"), table, type_="check")
        op.create_check_constraint(
            op.f(f"ck_{table}_subject_type"), table, f"subject_type IN ({subjects})"
        )


def _revoke_roles() -> None:
    op.execute("SET LOCAL row_security = off")
    bind = op.get_bind()
    for target, parent, where in GRANT_TABLES:
        for prefix in PLANNING_PREFIXES:
            bind.execute(
                sa.text(
                    f"DELETE FROM {target} p USING {parent} r WHERE p.role_id = r.id AND {where} "
                    "AND p.permission LIKE :prefix"
                ),
                {"prefix": prefix + "%"},
            )


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
    op.create_table(
        "planning_event_ledger",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("consumer", sa.String(length=60), nullable=False),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("source_type", sa.String(length=60), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("source_version", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=10), nullable=False),
        sa.Column("correlation_id", sa.String(length=80), nullable=True),
        sa.Column(
            "handled_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint(
            "state IN ('pending', 'processed', 'failed', 'ignored')",
            name=op.f("ck_planning_event_ledger_state"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_planning_event_ledger_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_planning_event_ledger_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_planning_event_ledger")),
        sa.UniqueConstraint(
            "organization_id", "consumer", "event_id", name="uq_planning_ledger_event"
        ),
    )
    op.create_index(
        op.f("ix_planning_event_ledger_organization_id"),
        "planning_event_ledger",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_planning_ledger_source",
        "planning_event_ledger",
        ["consumer", "source_type", "source_id"],
        unique=False,
    )
    op.create_table(
        "billing_certificates",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("subject_key", sa.String(length=80), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=10), server_default="certified", nullable=False),
        sa.Column("milestone_id", sa.Uuid(), nullable=True),
        sa.Column("wbs_id", sa.Uuid(), nullable=True),
        sa.Column("scope_kind", sa.String(length=10), nullable=False),
        sa.Column("tower_id", sa.Uuid(), nullable=True),
        sa.Column("unit_id", sa.Uuid(), nullable=True),
        sa.Column("certified_on", sa.Date(), nullable=False),
        sa.Column("certified_by", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint(
            "scope_kind IN ('project', 'tower', 'unit')",
            name=op.f("ck_billing_certificates_scope_kind"),
        ),
        sa.CheckConstraint(
            "status IN ('certified', 'revoked')", name=op.f("ck_billing_certificates_status")
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_billing_certificates_version")),
        sa.ForeignKeyConstraint(
            ["certified_by"],
            ["users.id"],
            name=op.f("fk_billing_certificates_certified_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_billing_certificates_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_billing_certificates_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_billing_certificates")),
        sa.UniqueConstraint("id", "organization_id", name="uq_billing_certificates_id_org"),
        sa.UniqueConstraint(
            "subject_key", "version", name="uq_billing_certificates_subject_version"
        ),
    )
    op.create_index(
        op.f("ix_billing_certificates_organization_id"),
        "billing_certificates",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "billing_previews",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("certificate_id", sa.Uuid(), nullable=False),
        sa.Column("certificate_version", sa.Integer(), nullable=False),
        sa.Column("scope", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("source_digest", sa.String(length=64), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("lines", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("exclusions", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("total", sa.Numeric(precision=16, scale=2), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint(
            "char_length(source_digest) = 64", name=op.f("ck_billing_previews_source_digest")
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_billing_previews_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_billing_previews_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_billing_previews_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_billing_previews")),
        sa.UniqueConstraint("id", "organization_id", name="uq_billing_previews_id_org"),
    )
    op.create_index(
        op.f("ix_billing_previews_organization_id"),
        "billing_previews",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "forecast_jobs",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("coalesce_key", sa.String(length=64), nullable=False),
        sa.Column("scenario_id", sa.Uuid(), nullable=False),
        sa.Column("scenario_version", sa.Integer(), nullable=False),
        sa.Column("params", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.String(length=10), server_default="queued", nullable=False),
        sa.Column("progress", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("result_id", sa.Uuid(), nullable=True),
        sa.Column("error", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("requested_by", sa.Uuid(), nullable=True),
        sa.Column("sequence", sa.Integer(), server_default="0", nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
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
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed')",
            name=op.f("ck_forecast_jobs_status"),
        ),
        sa.CheckConstraint("progress BETWEEN 0 AND 100", name=op.f("ck_forecast_jobs_progress")),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_forecast_jobs_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_forecast_jobs_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["requested_by"],
            ["users.id"],
            name=op.f("fk_forecast_jobs_requested_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_forecast_jobs")),
    )
    op.create_index(
        op.f("ix_forecast_jobs_organization_id"), "forecast_jobs", ["organization_id"], unique=False
    )
    op.create_index(
        "ix_forecast_jobs_project",
        "forecast_jobs",
        ["project_id", "created_at", "id"],
        unique=False,
    )
    op.create_index(
        "uq_forecast_jobs_coalesce",
        "forecast_jobs",
        ["project_id", "coalesce_key"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.create_table(
        "planning_audit",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column("source_type", sa.String(length=60), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("source_version", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(length=60), nullable=False),
        sa.Column("reason", sa.String(length=300), nullable=True),
        sa.Column("request_id", sa.String(length=80), nullable=True),
        sa.Column(
            "detail",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint("source_version >= 1", name=op.f("ck_planning_audit_source_version")),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name=op.f("fk_planning_audit_actor_id_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_planning_audit_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_planning_audit_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_planning_audit")),
    )
    op.create_index(
        op.f("ix_planning_audit_organization_id"),
        "planning_audit",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_planning_audit_project_time",
        "planning_audit",
        ["project_id", "occurred_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_planning_audit_source",
        "planning_audit",
        ["project_id", "source_id", "occurred_at"],
        unique=False,
    )
    op.create_table(
        "planning_configurations",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("currency", sa.String(length=3), server_default="INR", nullable=False),
        sa.Column("reserve", sa.Numeric(precision=16, scale=2), server_default="0", nullable=False),
        sa.Column("default_plan_id", sa.Uuid(), nullable=True),
        sa.Column("due_days", sa.Integer(), server_default="7", nullable=False),
        sa.Column("grace_days", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "reminder_rules",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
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
        sa.CheckConstraint(
            "currency ~ '^[A-Z]{3}$'", name=op.f("ck_planning_configurations_currency")
        ),
        sa.CheckConstraint(
            "due_days >= 0 AND grace_days >= 0", name=op.f("ck_planning_configurations_days")
        ),
        sa.CheckConstraint("reserve >= 0", name=op.f("ck_planning_configurations_reserve")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_planning_configurations_version")),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_planning_configurations_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_planning_configurations_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["updated_by"],
            ["users.id"],
            name=op.f("fk_planning_configurations_updated_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_planning_configurations")),
        sa.UniqueConstraint("project_id", name="uq_planning_configurations_project"),
    )
    op.create_index(
        op.f("ix_planning_configurations_organization_id"),
        "planning_configurations",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "planning_exceptions",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("dedupe_key", sa.String(length=200), nullable=False),
        sa.Column("code", sa.String(length=160), nullable=False),
        sa.Column("message", sa.String(length=2000), nullable=False),
        sa.Column("severity", sa.String(length=10), nullable=False),
        sa.Column("field", sa.String(length=2000), nullable=True),
        sa.Column("source_type", sa.String(length=60), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column(
            "threshold",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("owner_id", sa.Uuid(), nullable=True),
        sa.Column("due_on", sa.Date(), nullable=True),
        sa.Column("status", sa.String(length=10), server_default="open", nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_by", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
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
        sa.CheckConstraint(
            "severity IN ('info', 'warning', 'blocking')",
            name=op.f("ck_planning_exceptions_severity"),
        ),
        sa.CheckConstraint(
            "status IN ('open', 'assigned', 'resolved')", name=op.f("ck_planning_exceptions_status")
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_planning_exceptions_version")),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_planning_exceptions_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["users.id"],
            name=op.f("fk_planning_exceptions_owner_id_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_planning_exceptions_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["resolved_by"],
            ["users.id"],
            name=op.f("fk_planning_exceptions_resolved_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_planning_exceptions")),
        sa.UniqueConstraint("project_id", "dedupe_key", name="uq_planning_exceptions_dedupe"),
    )
    op.create_index(
        "ix_planning_exceptions_open",
        "planning_exceptions",
        ["project_id", "status", "created_at", "id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_planning_exceptions_organization_id"),
        "planning_exceptions",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "planning_files",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("purpose", sa.String(length=24), nullable=False),
        sa.Column("file_name", sa.String(length=160), nullable=False),
        sa.Column("media_type", sa.String(length=120), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("storage_key", sa.String(length=120), nullable=False),
        sa.Column("scan_status", sa.String(length=10), server_default="pending", nullable=False),
        sa.Column("uploaded_by", sa.Uuid(), nullable=True),
        sa.Column("resource_type", sa.String(length=60), nullable=True),
        sa.Column("resource_id", sa.Uuid(), nullable=True),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint(
            "purpose IN ('import_xlsx', 'payment_proof', 'settlement_evidence', 'export')",
            name=op.f("ck_planning_files_purpose"),
        ),
        sa.CheckConstraint(
            "scan_status IN ('pending', 'clean', 'infected')",
            name=op.f("ck_planning_files_scan_status"),
        ),
        sa.CheckConstraint("size_bytes >= 0", name=op.f("ck_planning_files_size_bytes")),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_planning_files_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_planning_files_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["uploaded_by"],
            ["users.id"],
            name=op.f("fk_planning_files_uploaded_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_planning_files")),
        sa.UniqueConstraint("id", "organization_id", name="uq_planning_files_id_organization_id"),
        sa.UniqueConstraint("storage_key", name="uq_planning_files_storage_key"),
    )
    op.create_index(
        op.f("ix_planning_files_organization_id"),
        "planning_files",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_planning_files_project",
        "planning_files",
        ["project_id", "purpose", "created_at"],
        unique=False,
    )
    op.create_table(
        "planning_idempotency",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("scope", sa.String(length=80), nullable=False),
        sa.Column("key", sa.String(length=100), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("status_code", sa.SmallInteger(), nullable=False),
        sa.Column("response", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint(
            "char_length(key) BETWEEN 8 AND 100", name=op.f("ck_planning_idempotency_key")
        ),
        sa.CheckConstraint(
            "char_length(request_hash) = 64", name=op.f("ck_planning_idempotency_request_hash")
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name=op.f("fk_planning_idempotency_actor_id_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_planning_idempotency_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_planning_idempotency_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_planning_idempotency")),
        sa.UniqueConstraint(
            "organization_id", "project_id", "scope", "key", name="uq_planning_idempotency_key"
        ),
    )
    op.create_index(
        op.f("ix_planning_idempotency_organization_id"),
        "planning_idempotency",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "planning_imports",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=12), nullable=False),
        sa.Column("first_month", sa.Date(), nullable=False),
        sa.Column("source_digest", sa.String(length=64), nullable=False),
        sa.Column("rows", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("errors", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint(
            "kind IN ('sales', 'marketing', 'receivables')", name=op.f("ck_planning_imports_kind")
        ),
        sa.CheckConstraint(
            "char_length(source_digest) = 64", name=op.f("ck_planning_imports_source_digest")
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_planning_imports_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_planning_imports_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_planning_imports_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_planning_imports")),
    )
    op.create_index(
        op.f("ix_planning_imports_organization_id"),
        "planning_imports",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_planning_imports_project",
        "planning_imports",
        ["project_id", "created_at"],
        unique=False,
    )
    op.create_table(
        "sales_plans",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("date_from", sa.Date(), nullable=False),
        sa.Column("date_to", sa.Date(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("method", sa.String(length=15), nullable=False),
        sa.Column("scenario_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=15), server_default="draft", nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("baseline_id", sa.Uuid(), nullable=True),
        sa.Column("approval_request_id", sa.Uuid(), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("submitted_by", sa.Uuid(), nullable=True),
        sa.Column("approved_by", sa.Uuid(), nullable=True),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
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
        postgresql.ExcludeConstraint(
            (sa.column("project_id"), "="),
            (sa.text("daterange(date_from, date_to, '[]')"), "&&"),
            where=sa.text("status = 'active'"),
            using="gist",
            name="ex_sales_plans_active_no_overlap",
        ),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name=op.f("ck_sales_plans_currency")),
        sa.CheckConstraint(
            "method IN ('units', 'value', 'area', 'tower', 'configuration', 'specific')",
            name=op.f("ck_sales_plans_method"),
        ),
        sa.CheckConstraint(
            "status IN ('draft', 'submitted', 'returned', 'approved', 'active', 'completed', 'superseded', 'cancelled', 'rejected')",
            name=op.f("ck_sales_plans_status"),
        ),
        sa.CheckConstraint("date_from <= date_to", name=op.f("ck_sales_plans_range")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_sales_plans_version")),
        sa.ForeignKeyConstraint(
            ["approved_by"],
            ["users.id"],
            name=op.f("fk_sales_plans_approved_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["baseline_id", "organization_id"],
            ["sales_plans.id", "sales_plans.organization_id"],
            name="fk_sales_plans_baseline_id_sales_plans",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_sales_plans_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_sales_plans_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["users.id"],
            name=op.f("fk_sales_plans_owner_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_sales_plans_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["submitted_by"],
            ["users.id"],
            name=op.f("fk_sales_plans_submitted_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sales_plans")),
        sa.UniqueConstraint("id", "organization_id", name="uq_sales_plans_id_organization_id"),
        sa.UniqueConstraint(
            "id", "project_id", "organization_id", name="uq_sales_plans_id_project"
        ),
    )
    op.create_index(
        op.f("ix_sales_plans_organization_id"), "sales_plans", ["organization_id"], unique=False
    )
    op.create_index(
        "ix_sales_plans_project", "sales_plans", ["project_id", "date_from", "id"], unique=False
    )
    op.create_table(
        "billing_batches",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("preview_id", sa.Uuid(), nullable=False),
        sa.Column("source_digest", sa.String(length=64), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("lines", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("exclusions", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("total", sa.Numeric(precision=16, scale=2), nullable=False),
        sa.Column("status", sa.String(length=10), server_default="draft", nullable=False),
        sa.Column("approval_request_id", sa.Uuid(), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("submitted_by", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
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
        sa.CheckConstraint(
            "status IN ('draft', 'submitted', 'returned', 'approved', 'issuing', 'partial', 'issued', 'failed', 'rejected')",
            name=op.f("ck_billing_batches_status"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_billing_batches_version")),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_billing_batches_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_billing_batches_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["preview_id", "organization_id"],
            ["billing_previews.id", "billing_previews.organization_id"],
            name="fk_billing_batches_preview_id_billing_previews",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_billing_batches_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["submitted_by"],
            ["users.id"],
            name=op.f("fk_billing_batches_submitted_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_billing_batches")),
        sa.UniqueConstraint("id", "organization_id", name="uq_billing_batches_id_org"),
        sa.UniqueConstraint("preview_id", name="uq_billing_batches_preview"),
    )
    op.create_index(
        op.f("ix_billing_batches_organization_id"),
        "billing_batches",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "forecast_scenarios",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("kind", sa.String(length=15), nullable=False),
        sa.Column("sales_plan_id", sa.Uuid(), nullable=False),
        sa.Column("price_multiplier", sa.Numeric(precision=14, scale=8), nullable=False),
        sa.Column("units_per_month", sa.Integer(), nullable=False),
        sa.Column("cancellation", sa.Numeric(precision=11, scale=8), nullable=False),
        sa.Column("cpl", sa.Numeric(precision=16, scale=2), nullable=False),
        sa.Column("conversion", sa.Numeric(precision=11, scale=8), nullable=False),
        sa.Column("collection_lag_days", sa.Integer(), nullable=False),
        sa.Column("loan_lag_days", sa.Integer(), nullable=False),
        sa.Column("milestone_delay_days", sa.Integer(), nullable=False),
        sa.Column("cost_multiplier", sa.Numeric(precision=14, scale=8), nullable=False),
        sa.Column("payable_shift_days", sa.Integer(), nullable=False),
        sa.Column("financing", sa.Numeric(precision=16, scale=2), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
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
        sa.CheckConstraint(
            "kind IN ('baseline', 'operational', 'conservative', 'base', 'optimistic', 'custom')",
            name=op.f("ck_forecast_scenarios_kind"),
        ),
        sa.CheckConstraint(
            "price_multiplier > 0 AND cost_multiplier > 0 AND units_per_month >= 0 AND cancellation BETWEEN 0 AND 100 AND conversion BETWEEN 0 AND 100 AND cpl >= 0 AND financing >= 0",
            name=op.f("ck_forecast_scenarios_assumptions"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_forecast_scenarios_version")),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_forecast_scenarios_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_forecast_scenarios_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_forecast_scenarios_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["sales_plan_id", "project_id", "organization_id"],
            ["sales_plans.id", "sales_plans.project_id", "sales_plans.organization_id"],
            name="fk_forecast_scenarios_sales_plan_id_sales_plans",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_forecast_scenarios")),
        sa.UniqueConstraint("id", "organization_id", name="uq_forecast_scenarios_id_org"),
        sa.UniqueConstraint(
            "id", "project_id", "organization_id", name="uq_forecast_scenarios_id_project"
        ),
    )
    op.create_index(
        op.f("ix_forecast_scenarios_organization_id"),
        "forecast_scenarios",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_forecast_scenarios_project",
        "forecast_scenarios",
        ["project_id", "created_at", "id"],
        unique=False,
    )
    op.create_table(
        "marketing_plans",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("sales_plan_id", sa.Uuid(), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("target", sa.Integer(), nullable=False),
        sa.Column("rates", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("pipeline", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("cycle_days", sa.Integer(), nullable=False),
        sa.Column("funnel", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.String(length=15), server_default="draft", nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("baseline_id", sa.Uuid(), nullable=True),
        sa.Column("approval_request_id", sa.Uuid(), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("submitted_by", sa.Uuid(), nullable=True),
        sa.Column("approved_by", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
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
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name=op.f("ck_marketing_plans_currency")),
        sa.CheckConstraint(
            "status IN ('draft', 'submitted', 'returned', 'approved', 'active', 'completed', 'superseded', 'cancelled', 'rejected')",
            name=op.f("ck_marketing_plans_status"),
        ),
        sa.CheckConstraint("extract(day FROM month) = 1", name=op.f("ck_marketing_plans_month")),
        sa.CheckConstraint(
            "version >= 1 AND target >= 0 AND cycle_days >= 0",
            name=op.f("ck_marketing_plans_counts"),
        ),
        sa.ForeignKeyConstraint(
            ["approved_by"],
            ["users.id"],
            name=op.f("fk_marketing_plans_approved_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["baseline_id", "organization_id"],
            ["marketing_plans.id", "marketing_plans.organization_id"],
            name="fk_marketing_plans_baseline_id_marketing_plans",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_marketing_plans_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_marketing_plans_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_marketing_plans_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["sales_plan_id", "project_id", "organization_id"],
            ["sales_plans.id", "sales_plans.project_id", "sales_plans.organization_id"],
            name="fk_marketing_plans_sales_plan_id_sales_plans",
        ),
        sa.ForeignKeyConstraint(
            ["submitted_by"],
            ["users.id"],
            name=op.f("fk_marketing_plans_submitted_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_marketing_plans")),
        sa.UniqueConstraint("id", "organization_id", name="uq_marketing_plans_id_organization_id"),
        sa.UniqueConstraint(
            "id", "project_id", "organization_id", name="uq_marketing_plans_id_project"
        ),
    )
    op.create_index(
        op.f("ix_marketing_plans_organization_id"),
        "marketing_plans",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_marketing_plans_project", "marketing_plans", ["project_id", "month", "id"], unique=False
    )
    op.create_index(
        "uq_marketing_plans_one_active",
        "marketing_plans",
        ["sales_plan_id", "month"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_table(
        "payment_milestone_mappings",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("payment_plan_id", sa.Uuid(), nullable=False),
        sa.Column("plan_version", sa.Integer(), nullable=False),
        sa.Column("sequence", sa.SmallInteger(), nullable=False),
        sa.Column("trigger", sa.String(length=20), nullable=False),
        sa.Column("scope_kind", sa.String(length=10), nullable=False),
        sa.Column("tower_id", sa.Uuid(), nullable=True),
        sa.Column("unit_id", sa.Uuid(), nullable=True),
        sa.Column("offset_days", sa.SmallInteger(), nullable=False),
        sa.Column("certificate_policy", sa.String(length=15), nullable=False),
        sa.Column("wbs_id", sa.Uuid(), nullable=True),
        sa.Column("milestone_id", sa.Uuid(), nullable=True),
        sa.Column("percentage", sa.Numeric(precision=5, scale=2), nullable=False),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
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
        sa.CheckConstraint(
            "(scope_kind = 'project' AND tower_id IS NULL AND unit_id IS NULL) OR (scope_kind = 'tower' AND tower_id IS NOT NULL AND unit_id IS NULL) OR (scope_kind = 'unit' AND unit_id IS NOT NULL)",
            name=op.f("ck_payment_milestone_mappings_scope_shape"),
        ),
        sa.CheckConstraint(
            "certificate_policy IN ('required', 'contract_only')",
            name=op.f("ck_payment_milestone_mappings_policy"),
        ),
        sa.CheckConstraint(
            "scope_kind IN ('project', 'tower', 'unit')",
            name=op.f("ck_payment_milestone_mappings_scope_kind"),
        ),
        sa.CheckConstraint(
            "trigger IN ('on_booking', 'on_agreement', 'on_registration', 'on_date', 'on_stage')",
            name=op.f("ck_payment_milestone_mappings_trigger"),
        ),
        sa.CheckConstraint(
            "offset_days BETWEEN 0 AND 365", name=op.f("ck_payment_milestone_mappings_offset_days")
        ),
        sa.CheckConstraint(
            "percentage > 0 AND percentage <= 100",
            name=op.f("ck_payment_milestone_mappings_percentage"),
        ),
        sa.CheckConstraint(
            "sequence BETWEEN 1 AND 30", name=op.f("ck_payment_milestone_mappings_sequence")
        ),
        sa.CheckConstraint(
            "version >= 1 AND plan_version >= 1",
            name=op.f("ck_payment_milestone_mappings_versions"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_payment_milestone_mappings_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["payment_plan_id", "organization_id"],
            ["payment_plans.id", "payment_plans.organization_id"],
            name="fk_payment_milestone_mappings_payment_plan_id_payment_plans",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_payment_milestone_mappings_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tower_id", "organization_id"],
            ["towers.id", "towers.organization_id"],
            name="fk_payment_milestone_mappings_tower_id_towers",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payment_milestone_mappings")),
        sa.UniqueConstraint(
            "id", "organization_id", name="uq_payment_milestone_mappings_id_organization_id"
        ),
    )
    op.create_index(
        op.f("ix_payment_milestone_mappings_organization_id"),
        "payment_milestone_mappings",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_payment_milestone_mappings_project",
        "payment_milestone_mappings",
        ["project_id", "payment_plan_id", "id"],
        unique=False,
    )
    op.create_index(
        "uq_payment_milestone_mappings_slot",
        "payment_milestone_mappings",
        [
            "payment_plan_id",
            "plan_version",
            "sequence",
            sa.literal_column("coalesce(tower_id, '00000000-0000-0000-0000-000000000000'::uuid)"),
            sa.literal_column("coalesce(unit_id, '00000000-0000-0000-0000-000000000000'::uuid)"),
        ],
        unique=True,
    )
    op.create_table(
        "payment_plan_versions",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("source_digest", sa.String(length=64), nullable=False),
        sa.Column("terms", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint(
            "version >= 1 AND char_length(source_digest) = 64",
            name=op.f("ck_payment_plan_versions_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_payment_plan_versions_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["plan_id", "organization_id"],
            ["payment_plans.id", "payment_plans.organization_id"],
            name="fk_payment_plan_versions_plan_id_payment_plans",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payment_plan_versions")),
        sa.UniqueConstraint("plan_id", "source_digest", name="uq_payment_plan_versions_digest"),
        sa.UniqueConstraint("plan_id", "version", name="uq_payment_plan_versions_version"),
    )
    op.create_index(
        op.f("ix_payment_plan_versions_organization_id"),
        "payment_plan_versions",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "sales_plan_lines",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("tower_id", sa.Uuid(), nullable=False),
        sa.Column("unit_id", sa.Uuid(), nullable=True),
        sa.Column("unit_type_id", sa.Uuid(), nullable=True),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("area_per_unit_sqft", sa.Numeric(precision=18, scale=8), nullable=False),
        sa.Column("rate_per_sqft", sa.Numeric(precision=18, scale=8), nullable=False),
        sa.Column(
            "premium_per_unit",
            sa.Numeric(precision=16, scale=2),
            server_default="0",
            nullable=False,
        ),
        sa.Column(
            "discount_per_unit",
            sa.Numeric(precision=16, scale=2),
            server_default="0",
            nullable=False,
        ),
        sa.Column("payment_plan_id", sa.Uuid(), nullable=False),
        sa.Column("assignee_id", sa.Uuid(), nullable=True),
        sa.Column("channel_id", sa.Uuid(), nullable=True),
        sa.Column("sales_value", sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint(
            "area_per_unit_sqft >= 0 AND rate_per_sqft >= 0",
            name=op.f("ck_sales_plan_lines_area_rate"),
        ),
        sa.CheckConstraint("extract(day FROM month) = 1", name=op.f("ck_sales_plan_lines_month")),
        sa.CheckConstraint(
            "premium_per_unit >= 0 AND discount_per_unit >= 0",
            name=op.f("ck_sales_plan_lines_adjustments"),
        ),
        sa.CheckConstraint("quantity >= 1", name=op.f("ck_sales_plan_lines_quantity")),
        sa.CheckConstraint("sales_value >= 0", name=op.f("ck_sales_plan_lines_sales_value")),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_sales_plan_lines_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["payment_plan_id", "organization_id"],
            ["payment_plans.id", "payment_plans.organization_id"],
            name="fk_sales_plan_lines_payment_plan_id_payment_plans",
        ),
        sa.ForeignKeyConstraint(
            ["plan_id", "project_id", "organization_id"],
            ["sales_plans.id", "sales_plans.project_id", "sales_plans.organization_id"],
            name="fk_sales_plan_lines_plan_id_sales_plans",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tower_id", "organization_id"],
            ["towers.id", "towers.organization_id"],
            name="fk_sales_plan_lines_tower_id_towers",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sales_plan_lines")),
    )
    op.create_index(
        op.f("ix_sales_plan_lines_organization_id"),
        "sales_plan_lines",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_sales_plan_lines_plan",
        "sales_plan_lines",
        ["plan_id", "month", "tower_id"],
        unique=False,
    )
    op.create_table(
        "sales_plan_versions",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=15), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint("version >= 1", name=op.f("ck_sales_plan_versions_version")),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_sales_plan_versions_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_sales_plan_versions_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["plan_id", "project_id", "organization_id"],
            ["sales_plans.id", "sales_plans.project_id", "sales_plans.organization_id"],
            name="fk_sales_plan_versions_plan_id_sales_plans",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sales_plan_versions")),
        sa.UniqueConstraint("plan_id", "version", name="uq_sales_plan_versions_plan_version"),
    )
    op.create_index(
        op.f("ix_sales_plan_versions_organization_id"),
        "sales_plan_versions",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "cashflow_forecasts",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("scenario_id", sa.Uuid(), nullable=False),
        sa.Column("scenario_version", sa.Integer(), nullable=False),
        sa.Column("as_of", sa.Date(), nullable=False),
        sa.Column("date_from", sa.Date(), nullable=False),
        sa.Column("date_to", sa.Date(), nullable=False),
        sa.Column("grain", sa.String(length=10), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("reserve", sa.Numeric(precision=16, scale=2), nullable=False),
        sa.Column("opening_source_id", sa.Uuid(), nullable=False),
        sa.Column("sales_plan_id", sa.Uuid(), nullable=False),
        sa.Column("job_sequence", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("source_status", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("periods", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("totals", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("exceptions", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("summary", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint(
            "grain IN ('day', 'week', 'month', 'quarter', 'year')",
            name=op.f("ck_cashflow_forecasts_grain"),
        ),
        sa.CheckConstraint("date_from < date_to", name=op.f("ck_cashflow_forecasts_range")),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_cashflow_forecasts_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_cashflow_forecasts_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_cashflow_forecasts_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["scenario_id", "project_id", "organization_id"],
            [
                "forecast_scenarios.id",
                "forecast_scenarios.project_id",
                "forecast_scenarios.organization_id",
            ],
            name="fk_cashflow_forecasts_scenario_id_forecast_scenarios",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cashflow_forecasts")),
        sa.UniqueConstraint("id", "organization_id", name="uq_cashflow_forecasts_id_org"),
        sa.UniqueConstraint(
            "id", "project_id", "organization_id", name="uq_cashflow_forecasts_id_project"
        ),
    )
    op.create_index(
        op.f("ix_cashflow_forecasts_organization_id"),
        "cashflow_forecasts",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_cashflow_forecasts_project",
        "cashflow_forecasts",
        ["project_id", "computed_at", "id"],
        unique=False,
    )
    op.create_table(
        "marketing_plan_channels",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("channel_id", sa.Uuid(), nullable=False),
        sa.Column("share", sa.Numeric(precision=11, scale=8), nullable=False),
        sa.Column("cpl", sa.Numeric(precision=16, scale=2), nullable=False),
        sa.Column("paid", sa.Boolean(), nullable=False),
        sa.Column("campaign_id", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint(
            "share >= 0 AND share <= 100 AND cpl >= 0",
            name=op.f("ck_marketing_plan_channels_ranges"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_marketing_plan_channels_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["plan_id", "project_id", "organization_id"],
            ["marketing_plans.id", "marketing_plans.project_id", "marketing_plans.organization_id"],
            name="fk_marketing_plan_channels_plan_id_marketing_plans",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_marketing_plan_channels")),
        sa.UniqueConstraint("plan_id", "channel_id", name="uq_marketing_plan_channels_channel"),
    )
    op.create_index(
        op.f("ix_marketing_plan_channels_organization_id"),
        "marketing_plan_channels",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "marketing_plan_versions",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=15), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_marketing_plan_versions_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_marketing_plan_versions_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["plan_id", "project_id", "organization_id"],
            ["marketing_plans.id", "marketing_plans.project_id", "marketing_plans.organization_id"],
            name="fk_marketing_plan_versions_plan_id_marketing_plans",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_marketing_plan_versions")),
        sa.UniqueConstraint("plan_id", "version", name="uq_marketing_plan_versions_plan_version"),
    )
    op.create_index(
        op.f("ix_marketing_plan_versions_organization_id"),
        "marketing_plan_versions",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "planning_approval_bindings",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("approval_request_id", sa.Uuid(), nullable=False),
        sa.Column("source_type", sa.String(length=60), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("source_version", sa.Integer(), nullable=False),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint(
            "source_version >= 1", name=op.f("ck_planning_approval_bindings_source_version")
        ),
        sa.ForeignKeyConstraint(
            ["approval_request_id", "organization_id"],
            ["approval_requests.id", "approval_requests.organization_id"],
            name="fk_planning_approval_bindings_request_id_approval_requests",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_planning_approval_bindings_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_planning_approval_bindings_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_planning_approval_bindings")),
        sa.UniqueConstraint("organization_id", "approval_request_id", name="uq_planning_binding"),
    )
    op.create_index(
        op.f("ix_planning_approval_bindings_organization_id"),
        "planning_approval_bindings",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_planning_binding_source",
        "planning_approval_bindings",
        ["project_id", "source_type", "source_id"],
        unique=False,
    )
    op.create_table(
        "forecast_entries",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("forecast_id", sa.Uuid(), nullable=False),
        sa.Column("obligation_id", sa.Uuid(), nullable=False),
        sa.Column("source_type", sa.String(length=60), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("source_version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("stage", sa.String(length=20), nullable=False),
        sa.Column("direction", sa.String(length=3), nullable=False),
        sa.Column("amount", sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("contract_due_on", sa.Date(), nullable=True),
        sa.Column("expected_on", sa.Date(), nullable=True),
        sa.Column("actual_on", sa.Date(), nullable=True),
        sa.Column("remaining", sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column("booking_id", sa.Uuid(), nullable=True),
        sa.Column("tower_id", sa.Uuid(), nullable=True),
        sa.Column("replaces_id", sa.Uuid(), nullable=True),
        sa.Column("explanation", sa.String(length=2000), nullable=False),
        sa.Column("basis", sa.String(length=15), nullable=False),
        sa.Column("cohort", sa.Date(), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint(
            "basis IN ('actual', 'expected', 'unscheduled', 'outside_range')",
            name=op.f("ck_forecast_entries_basis"),
        ),
        sa.CheckConstraint(
            "direction IN ('in', 'out')", name=op.f("ck_forecast_entries_direction")
        ),
        sa.CheckConstraint(
            "amount >= 0 AND remaining >= 0", name=op.f("ck_forecast_entries_amounts")
        ),
        sa.ForeignKeyConstraint(
            ["forecast_id", "project_id", "organization_id"],
            [
                "cashflow_forecasts.id",
                "cashflow_forecasts.project_id",
                "cashflow_forecasts.organization_id",
            ],
            name="fk_forecast_entries_forecast_id_cashflow_forecasts",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_forecast_entries_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_forecast_entries")),
        sa.UniqueConstraint(
            "forecast_id", "obligation_id", "stage", "basis", name="uq_forecast_entries_line"
        ),
    )
    op.create_index(
        "ix_forecast_entries_forecast",
        "forecast_entries",
        ["forecast_id", "expected_on", "id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_forecast_entries_organization_id"),
        "forecast_entries",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_forecast_entries_source",
        "forecast_entries",
        ["forecast_id", "source_type", "source_id"],
        unique=False,
    )
    op.create_table(
        "billing_obligations",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("booking_id", sa.Uuid(), nullable=False),
        sa.Column("component", sa.String(length=40), nullable=False),
        sa.Column("tranches", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint("tranches >= 0", name=op.f("ck_billing_obligations_tranches")),
        sa.ForeignKeyConstraint(
            ["booking_id", "project_id", "organization_id"],
            ["bookings.id", "bookings.project_id", "bookings.organization_id"],
            name="fk_billing_obligations_booking_id_bookings",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_billing_obligations_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_billing_obligations")),
        sa.UniqueConstraint("booking_id", "component", name="uq_billing_obligations_component"),
        sa.UniqueConstraint("id", "organization_id", name="uq_billing_obligations_id_org"),
    )
    op.create_index(
        op.f("ix_billing_obligations_organization_id"),
        "billing_obligations",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "customer_loans",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("booking_id", sa.Uuid(), nullable=False),
        sa.Column("bank", sa.String(length=160), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("application_reference", sa.String(length=2000), nullable=False),
        sa.Column("sanction_amount", sa.Numeric(precision=16, scale=2), nullable=True),
        sa.Column("sanction_on", sa.Date(), nullable=True),
        sa.Column("status", sa.String(length=15), server_default="applied", nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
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
        sa.CheckConstraint(
            "status IN ('applied', 'review', 'sanctioned', 'documentation', 'requested', 'processing', 'partial', 'disbursed', 'rejected', 'closed')",
            name=op.f("ck_customer_loans_status"),
        ),
        sa.CheckConstraint(
            "sanction_amount IS NULL OR sanction_amount > 0",
            name=op.f("ck_customer_loans_sanction"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_customer_loans_version")),
        sa.ForeignKeyConstraint(
            ["booking_id", "project_id", "organization_id"],
            ["bookings.id", "bookings.project_id", "bookings.organization_id"],
            name="fk_customer_loans_booking_id_bookings",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_customer_loans_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_customer_loans_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_customer_loans_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_customer_loans")),
        sa.UniqueConstraint("id", "organization_id", name="uq_customer_loans_id_org"),
    )
    op.create_index(
        "ix_customer_loans_booking", "customer_loans", ["booking_id", "id"], unique=False
    )
    op.create_index(
        op.f("ix_customer_loans_organization_id"),
        "customer_loans",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "sales_plan_fulfilments",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("booking_id", sa.Uuid(), nullable=False),
        sa.Column("line_id", sa.Uuid(), nullable=True),
        sa.Column("tower_id", sa.Uuid(), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("match_kind", sa.String(length=20), nullable=False),
        sa.Column("state", sa.String(length=10), server_default="matched", nullable=False),
        sa.Column(
            "agreement_value", sa.Numeric(precision=16, scale=2), server_default="0", nullable=False
        ),
        sa.Column("assignee_id", sa.Uuid(), nullable=True),
        sa.Column("channel_id", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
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
        sa.CheckConstraint(
            "match_kind IN ('exact_unit', 'tower_configuration', 'tower', 'unmatched')",
            name=op.f("ck_sales_plan_fulfilments_match_kind"),
        ),
        sa.CheckConstraint(
            "state IN ('matched', 'cancelled')", name=op.f("ck_sales_plan_fulfilments_state")
        ),
        sa.ForeignKeyConstraint(
            ["booking_id", "project_id", "organization_id"],
            ["bookings.id", "bookings.project_id", "bookings.organization_id"],
            name="fk_sales_plan_fulfilments_booking_id_bookings",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["line_id"], ["sales_plan_lines.id"], name="fk_fulfilment_line", ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_sales_plan_fulfilments_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["plan_id", "project_id", "organization_id"],
            ["sales_plans.id", "sales_plans.project_id", "sales_plans.organization_id"],
            name="fk_sales_plan_fulfilments_plan_id_sales_plans",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sales_plan_fulfilments")),
        sa.UniqueConstraint("plan_id", "booking_id", name="uq_sales_plan_fulfilments_booking"),
    )
    op.create_index(
        op.f("ix_sales_plan_fulfilments_organization_id"),
        "sales_plan_fulfilments",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_sales_plan_fulfilments_plan",
        "sales_plan_fulfilments",
        ["plan_id", "month", "tower_id"],
        unique=False,
    )
    op.create_table(
        "billing_obligation_invoices",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("obligation_id", sa.Uuid(), nullable=False),
        sa.Column("tranche", sa.Integer(), nullable=False),
        sa.Column("invoice_id", sa.Uuid(), nullable=False),
        sa.Column("amount", sa.Numeric(precision=16, scale=2), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=True),
        sa.Column("certificate_id", sa.Uuid(), nullable=True),
        sa.Column("certificate_version", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.CheckConstraint(
            "tranche >= 1 AND amount > 0", name=op.f("ck_billing_obligation_invoices_valid")
        ),
        sa.ForeignKeyConstraint(
            ["invoice_id", "organization_id"],
            ["invoices.id", "invoices.organization_id"],
            name="fk_billing_obligation_invoices_invoice_id_invoices",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["obligation_id", "organization_id"],
            ["billing_obligations.id", "billing_obligations.organization_id"],
            name="fk_billing_obligation_invoices_obligation_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_billing_obligation_invoices_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_billing_obligation_invoices")),
        sa.UniqueConstraint("invoice_id", name="uq_billing_obligation_invoices_invoice"),
        sa.UniqueConstraint(
            "obligation_id", "tranche", name="uq_billing_obligation_invoices_tranche"
        ),
    )
    op.create_index(
        op.f("ix_billing_obligation_invoices_organization_id"),
        "billing_obligation_invoices",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "collection_followups",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("invoice_id", sa.Uuid(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("promise_on", sa.Date(), nullable=True),
        sa.Column("next_on", sa.Date(), nullable=False),
        sa.Column("reason", sa.String(length=2000), nullable=False),
        sa.Column("status", sa.String(length=10), server_default="open", nullable=False),
        sa.Column("escalated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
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
        sa.CheckConstraint(
            "status IN ('open', 'snoozed', 'disputed', 'resolved')",
            name=op.f("ck_collection_followups_status"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_collection_followups_version")),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_collection_followups_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["invoice_id", "organization_id"],
            ["invoices.id", "invoices.organization_id"],
            name="fk_collection_followups_invoice_id_invoices",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_collection_followups_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["users.id"],
            name=op.f("fk_collection_followups_owner_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_collection_followups_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_collection_followups")),
    )
    op.create_index(
        op.f("ix_collection_followups_organization_id"),
        "collection_followups",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_collection_followups_project",
        "collection_followups",
        ["project_id", "next_on", "id"],
        unique=False,
    )
    op.create_index(
        "uq_collection_followups_live",
        "collection_followups",
        ["invoice_id"],
        unique=True,
        postgresql_where=sa.text("status <> 'resolved'"),
    )
    op.create_table(
        "loan_disbursements",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("loan_id", sa.Uuid(), nullable=False),
        sa.Column("amount", sa.Numeric(precision=16, scale=2), nullable=False),
        sa.Column("expected_on", sa.Date(), nullable=False),
        sa.Column("splits", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("evidence_id", sa.Uuid(), nullable=True),
        sa.Column("payment_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=10), server_default="requested", nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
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
        sa.CheckConstraint(
            "status IN ('requested', 'processing', 'partial', 'received', 'rejected')",
            name=op.f("ck_loan_disbursements_status"),
        ),
        sa.CheckConstraint("amount > 0 AND version >= 1", name=op.f("ck_loan_disbursements_valid")),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_loan_disbursements_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["loan_id", "organization_id"],
            ["customer_loans.id", "customer_loans.organization_id"],
            name="fk_loan_disbursements_loan_id_customer_loans",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_loan_disbursements_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["payment_id", "organization_id"],
            ["payments.id", "payments.organization_id"],
            name="fk_loan_disbursements_payment_id_payments",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_loan_disbursements_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_loan_disbursements")),
    )
    op.create_index(
        op.f("ix_loan_disbursements_organization_id"),
        "loan_disbursements",
        ["organization_id"],
        unique=False,
    )
    op.create_table(
        "payment_submissions",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("booking_id", sa.Uuid(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("amount", sa.Numeric(precision=16, scale=2), nullable=False),
        sa.Column("payer_name", sa.String(length=200), nullable=True),
        sa.Column("mode", sa.String(length=15), nullable=True),
        sa.Column("reference", sa.String(length=100), nullable=True),
        sa.Column("instrument_date", sa.Date(), nullable=True),
        sa.Column("received_on", sa.Date(), nullable=True),
        sa.Column("drawee_bank", sa.String(length=100), nullable=True),
        sa.Column("bank_account_id", sa.Uuid(), nullable=True),
        sa.Column("note", sa.String(length=300), nullable=True),
        sa.Column(
            "allocations",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'"),
            nullable=False,
        ),
        sa.Column("auto_allocate", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("proof_id", sa.Uuid(), nullable=True),
        sa.Column("payment_id", sa.Uuid(), nullable=True),
        sa.Column("bank_evidence_id", sa.Uuid(), nullable=True),
        sa.Column("bank_transaction_id", sa.Uuid(), nullable=True),
        sa.Column("verification", sa.String(length=10), server_default="submitted", nullable=False),
        sa.Column("settlement", sa.String(length=10), server_default="pending", nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("verified_by", sa.Uuid(), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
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
        sa.CheckConstraint(
            "settlement IN ('pending', 'cleared', 'failed', 'bounced', 'reversed')",
            name=op.f("ck_payment_submissions_settlement"),
        ),
        sa.CheckConstraint(
            "verification IN ('submitted', 'verified', 'returned', 'rejected')",
            name=op.f("ck_payment_submissions_verification"),
        ),
        sa.CheckConstraint(
            "amount > 0 AND version >= 1", name=op.f("ck_payment_submissions_valid")
        ),
        sa.ForeignKeyConstraint(
            ["booking_id", "project_id", "organization_id"],
            ["bookings.id", "bookings.project_id", "bookings.organization_id"],
            name="fk_payment_submissions_booking_id_bookings",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_payment_submissions_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_payment_submissions_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["payment_id", "organization_id"],
            ["payments.id", "payments.organization_id"],
            name="fk_payment_submissions_payment_id_payments",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_payment_submissions_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["verified_by"],
            ["users.id"],
            name=op.f("fk_payment_submissions_verified_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payment_submissions")),
        sa.UniqueConstraint("id", "organization_id", name="uq_payment_submissions_id_org"),
    )
    op.create_index(
        op.f("ix_payment_submissions_organization_id"),
        "payment_submissions",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_payment_submissions_project",
        "payment_submissions",
        ["project_id", "created_at", "id"],
        unique=False,
    )
    op.create_index(
        "uq_payment_submissions_payment",
        "payment_submissions",
        ["payment_id"],
        unique=True,
        postgresql_where=sa.text("payment_id IS NOT NULL"),
    )
    op.create_table(
        "refund_requests",
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("settlement_id", sa.Uuid(), nullable=False),
        sa.Column("payment_id", sa.Uuid(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("amount", sa.Numeric(precision=16, scale=2), nullable=False),
        sa.Column("reason", sa.String(length=2000), nullable=False),
        sa.Column("status", sa.String(length=12), server_default="requested", nullable=False),
        sa.Column("evidence_id", sa.Uuid(), nullable=True),
        sa.Column("bank_transaction_id", sa.Uuid(), nullable=True),
        sa.Column("approval_request_id", sa.Uuid(), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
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
        sa.CheckConstraint(
            "status IN ('requested', 'approved', 'rejected', 'settled', 'reconciled')",
            name=op.f("ck_refund_requests_status"),
        ),
        sa.CheckConstraint("amount > 0 AND version >= 1", name=op.f("ck_refund_requests_valid")),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_refund_requests_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_refund_requests_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["payment_id", "organization_id"],
            ["payments.id", "payments.organization_id"],
            name="fk_refund_requests_payment_id_payments",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_refund_requests_project_id_projects",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["settlement_id", "organization_id"],
            ["cancellation_settlements.id", "cancellation_settlements.organization_id"],
            name="fk_refund_requests_settlement_id_cancellation_settlements",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_refund_requests")),
        sa.UniqueConstraint("id", "organization_id", name="uq_refund_requests_id_org"),
    )
    op.create_index(
        op.f("ix_refund_requests_organization_id"),
        "refund_requests",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_refund_requests_project",
        "refund_requests",
        ["project_id", "created_at", "id"],
        unique=False,
    )
    op.add_column("sales_targets", sa.Column("plan_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_sales_targets_plan_id_sales_plans",
        "sales_targets",
        "sales_plans",
        ["plan_id", "organization_id"],
        ["id", "organization_id"],
        ondelete="RESTRICT",
    )

    for table in NEW_TABLES:
        _tenant_rls(table)
    for table in APPEND_ONLY:
        _forbid_changes(table)
    _set_subjects(NEW_SUBJECTS)
    # Existing roles are left exactly as an Administrator set them: grant the new keys on the Roles
    # screen. Organizations created from now on get them with the default roles.


def downgrade() -> None:
    _revoke_roles()
    bind = op.get_bind()
    left = bind.scalar(
        sa.text(
            "SELECT count(*) FROM approval_requests WHERE subject_type IN "
            "('sales_plan', 'marketing_plan', 'billing_batch', 'refund_request')"
        )
    ) or bind.scalar(
        sa.text(
            "SELECT count(*) FROM approval_workflows WHERE subject_type IN "
            "('sales_plan', 'marketing_plan', 'billing_batch', 'refund_request')"
        )
    )
    if left:
        raise RuntimeError(
            "Delete the planning approval workflows and requests before downgrading."
        )
    _set_subjects(OLD_SUBJECTS)
    for table in reversed(APPEND_ONLY):
        op.execute(f"DROP TRIGGER IF EXISTS {table}_immutable ON {table}")
        op.execute(f"DROP FUNCTION IF EXISTS {table}_immutable()")

    op.drop_constraint("fk_sales_targets_plan_id_sales_plans", "sales_targets", type_="foreignkey")
    op.drop_column("sales_targets", "plan_id")
    op.drop_index("ix_refund_requests_project", table_name="refund_requests")
    op.drop_index(op.f("ix_refund_requests_organization_id"), table_name="refund_requests")
    op.drop_table("refund_requests")
    op.drop_index(
        "uq_payment_submissions_payment",
        table_name="payment_submissions",
        postgresql_where=sa.text("payment_id IS NOT NULL"),
    )
    op.drop_index("ix_payment_submissions_project", table_name="payment_submissions")
    op.drop_index(op.f("ix_payment_submissions_organization_id"), table_name="payment_submissions")
    op.drop_table("payment_submissions")
    op.drop_index(op.f("ix_loan_disbursements_organization_id"), table_name="loan_disbursements")
    op.drop_table("loan_disbursements")
    op.drop_index(
        "uq_collection_followups_live",
        table_name="collection_followups",
        postgresql_where=sa.text("status <> 'resolved'"),
    )
    op.drop_index("ix_collection_followups_project", table_name="collection_followups")
    op.drop_index(
        op.f("ix_collection_followups_organization_id"), table_name="collection_followups"
    )
    op.drop_table("collection_followups")
    op.drop_index(
        op.f("ix_billing_obligation_invoices_organization_id"),
        table_name="billing_obligation_invoices",
    )
    op.drop_table("billing_obligation_invoices")
    op.drop_index("ix_sales_plan_fulfilments_plan", table_name="sales_plan_fulfilments")
    op.drop_index(
        op.f("ix_sales_plan_fulfilments_organization_id"), table_name="sales_plan_fulfilments"
    )
    op.drop_table("sales_plan_fulfilments")
    op.drop_index(op.f("ix_customer_loans_organization_id"), table_name="customer_loans")
    op.drop_index("ix_customer_loans_booking", table_name="customer_loans")
    op.drop_table("customer_loans")
    op.drop_index(op.f("ix_billing_obligations_organization_id"), table_name="billing_obligations")
    op.drop_table("billing_obligations")
    op.drop_index("ix_forecast_entries_source", table_name="forecast_entries")
    op.drop_index(op.f("ix_forecast_entries_organization_id"), table_name="forecast_entries")
    op.drop_index("ix_forecast_entries_forecast", table_name="forecast_entries")
    op.drop_table("forecast_entries")
    op.drop_index("ix_planning_binding_source", table_name="planning_approval_bindings")
    op.drop_index(
        op.f("ix_planning_approval_bindings_organization_id"),
        table_name="planning_approval_bindings",
    )
    op.drop_table("planning_approval_bindings")
    op.drop_index(
        op.f("ix_marketing_plan_versions_organization_id"), table_name="marketing_plan_versions"
    )
    op.drop_table("marketing_plan_versions")
    op.drop_index(
        op.f("ix_marketing_plan_channels_organization_id"), table_name="marketing_plan_channels"
    )
    op.drop_table("marketing_plan_channels")
    op.drop_index("ix_cashflow_forecasts_project", table_name="cashflow_forecasts")
    op.drop_index(op.f("ix_cashflow_forecasts_organization_id"), table_name="cashflow_forecasts")
    op.drop_table("cashflow_forecasts")
    op.drop_index(op.f("ix_sales_plan_versions_organization_id"), table_name="sales_plan_versions")
    op.drop_table("sales_plan_versions")
    op.drop_index("ix_sales_plan_lines_plan", table_name="sales_plan_lines")
    op.drop_index(op.f("ix_sales_plan_lines_organization_id"), table_name="sales_plan_lines")
    op.drop_table("sales_plan_lines")
    op.drop_index(
        op.f("ix_payment_plan_versions_organization_id"), table_name="payment_plan_versions"
    )
    op.drop_table("payment_plan_versions")
    op.drop_index("uq_payment_milestone_mappings_slot", table_name="payment_milestone_mappings")
    op.drop_index("ix_payment_milestone_mappings_project", table_name="payment_milestone_mappings")
    op.drop_index(
        op.f("ix_payment_milestone_mappings_organization_id"),
        table_name="payment_milestone_mappings",
    )
    op.drop_table("payment_milestone_mappings")
    op.drop_index(
        "uq_marketing_plans_one_active",
        table_name="marketing_plans",
        postgresql_where=sa.text("status = 'active'"),
    )
    op.drop_index("ix_marketing_plans_project", table_name="marketing_plans")
    op.drop_index(op.f("ix_marketing_plans_organization_id"), table_name="marketing_plans")
    op.drop_table("marketing_plans")
    op.drop_index("ix_forecast_scenarios_project", table_name="forecast_scenarios")
    op.drop_index(op.f("ix_forecast_scenarios_organization_id"), table_name="forecast_scenarios")
    op.drop_table("forecast_scenarios")
    op.drop_index(op.f("ix_billing_batches_organization_id"), table_name="billing_batches")
    op.drop_table("billing_batches")
    op.drop_index("ix_sales_plans_project", table_name="sales_plans")
    op.drop_index(op.f("ix_sales_plans_organization_id"), table_name="sales_plans")
    op.drop_table("sales_plans")
    op.drop_index("ix_planning_imports_project", table_name="planning_imports")
    op.drop_index(op.f("ix_planning_imports_organization_id"), table_name="planning_imports")
    op.drop_table("planning_imports")
    op.drop_index(
        op.f("ix_planning_idempotency_organization_id"), table_name="planning_idempotency"
    )
    op.drop_table("planning_idempotency")
    op.drop_index("ix_planning_files_project", table_name="planning_files")
    op.drop_index(op.f("ix_planning_files_organization_id"), table_name="planning_files")
    op.drop_table("planning_files")
    op.drop_index(op.f("ix_planning_exceptions_organization_id"), table_name="planning_exceptions")
    op.drop_index("ix_planning_exceptions_open", table_name="planning_exceptions")
    op.drop_table("planning_exceptions")
    op.drop_index(
        op.f("ix_planning_configurations_organization_id"), table_name="planning_configurations"
    )
    op.drop_table("planning_configurations")
    op.drop_index("ix_planning_audit_source", table_name="planning_audit")
    op.drop_index("ix_planning_audit_project_time", table_name="planning_audit")
    op.drop_index(op.f("ix_planning_audit_organization_id"), table_name="planning_audit")
    op.drop_table("planning_audit")
    op.drop_index(
        "uq_forecast_jobs_coalesce",
        table_name="forecast_jobs",
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.drop_index("ix_forecast_jobs_project", table_name="forecast_jobs")
    op.drop_index(op.f("ix_forecast_jobs_organization_id"), table_name="forecast_jobs")
    op.drop_table("forecast_jobs")
    op.drop_index(op.f("ix_billing_previews_organization_id"), table_name="billing_previews")
    op.drop_table("billing_previews")
    op.drop_index(
        op.f("ix_billing_certificates_organization_id"), table_name="billing_certificates"
    )
    op.drop_table("billing_certificates")
    op.drop_index("ix_planning_ledger_source", table_name="planning_event_ledger")
    op.drop_index(
        op.f("ix_planning_event_ledger_organization_id"), table_name="planning_event_ledger"
    )
    op.drop_table("planning_event_ledger")
