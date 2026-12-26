# ruff: noqa: E501 - fixed SQL fragments
"""RC5 procurement and accounts payable: the shared tables, approval subjects, evidence purposes and
the CRM Administrator's setup keys

Adds the tables every RC5 domain shares (document index, previews, reference sequences, approval
requests, the obligation projection and its append-only history), lets the approval engine approve
the 19 RC5 document kinds, and lets private planning storage hold RC5 evidence and report files.

Grants: only the CRM Administrator role receives ``procurement_access:view``, ``procurement_setup:view``
and ``procurement_setup:manage``, so an administrator can configure procurement and give the other RC5
keys to the right roles. No other key is granted to anyone (no approval, posting, payment or treasury
right is assigned by a migration). Every row written is recorded in ``fpna_access_grant_provenance``
(origin ``migration-0142``) and a downgrade removes exactly those rows.

Revision ID: 0142
Revises: 0141
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0142"
down_revision: str | None = "0141"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ORIGIN = "migration-0142"
PERMISSIONS = ("procurement_access:view", "procurement_setup:view", "procurement_setup:manage")
KINDS = (
    "policy",
    "vendor",
    "item",
    "store",
    "requisition",
    "rfq",
    "quote",
    "award",
    "order",
    "receipt",
    "inspection",
    "return",
    "stock",
    "invoice",
    "adjustment",
    "advance",
    "payment",
    "settlement",
    "beneficiary",
)
STATUSES = (
    "draft",
    "submitted",
    "returned",
    "rejected",
    "approved",
    "active",
    "suspended",
    "issued",
    "partial",
    "fulfilled",
    "expired",
    "closed",
    "held",
    "posted",
    "disputed",
    "scheduled",
    "recorded",
    "cleared",
    "cancelled",
    "reversed",
    "superseded",
)
SUBJECTS_BEFORE = (
    "project_activation",
    "legal_clearance",
    "area_baseline",
    "design_freeze",
    "budget_approval",
    "sales_plan",
    "marketing_plan",
    "billing_batch",
    "refund_request",
    "fpna_budget",
    "fpna_adjustment",
    "fpna_revenue",
    "fpna_facility",
    "fpna_debt_event",
    "fpna_match",
    "fpna_closure",
    "fpna_transfer",
)
SUBJECTS = SUBJECTS_BEFORE + tuple(f"procurement_{k}" for k in KINDS)
PURPOSES_BEFORE = (
    "import_xlsx",
    "payment_proof",
    "settlement_evidence",
    "dispute_evidence",
    "debt_evidence",
    "transfer_evidence",
    "export",
)
PURPOSES = (
    *PURPOSES_BEFORE,
    "rc5_vendor",
    "rc5_quote",
    "rc5_order",
    "rc5_receipt",
    "rc5_inspection",
    "rc5_invoice",
    "rc5_payment",
    "rc5_other",
    "rc5_export",
)
TABLES = (
    "procurement_documents",
    "procurement_previews",
    "procurement_sequences",
    "procurement_approvals",
    "procurement_obligations",
    "procurement_obligation_events",
)


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _org(table: str) -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(
        "organization_id",
        sa.Uuid(),
        sa.ForeignKey(
            "organizations.id", ondelete="CASCADE", name=f"fk_{table}_organization_id_organizations"
        ),
        nullable=False,
    )


def _project(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["project_id", "organization_id"],
        ["projects.id", "projects.organization_id"],
        ondelete="CASCADE",
        name=f"fk_{table}_project_id_projects",
    )


def _user(table: str, name: str) -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(
        name,
        sa.Uuid(),
        sa.ForeignKey("users.id", ondelete="SET NULL", name=f"fk_{table}_{name}_users"),
        nullable=True,
    )


def _stamps() -> list[sa.Column]:  # type: ignore[type-arg]
    return [
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def _money(name: str, nullable: bool = False, zero: bool = True) -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(
        name,
        sa.Numeric(18, 2),
        nullable=nullable,
        server_default=("0" if zero and not nullable else None),
    )


def _rls(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {table}_tenant ON {table} "
        "USING (organization_id = app_org_id()) WITH CHECK (organization_id = app_org_id())"
    )


def upgrade() -> None:
    uuids = postgresql.ARRAY(sa.Uuid())
    op.create_table(
        "procurement_documents",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _org("procurement_documents"),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("reference", sa.String(60), nullable=False),
        sa.Column("label", sa.String(500), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("event_on", sa.Date(), nullable=False),
        sa.Column("due_on", sa.Date(), nullable=True),
        sa.Column("vendor_id", sa.Uuid(), nullable=True),
        sa.Column("item_ids", uuids, server_default="{}", nullable=False),
        sa.Column("store_ids", uuids, server_default="{}", nullable=False),
        sa.Column("source_ids", uuids, server_default="{}", nullable=False),
        sa.Column("department_ids", uuids, server_default="{}", nullable=False),
        _money("amount", nullable=True),
        _money("open_amount", nullable=True),
        sa.Column("search_text", sa.String(1000), server_default="", nullable=False),
        _user("procurement_documents", "created_by"),
        _user("procurement_documents", "submitted_by"),
        sa.Column("approval_id", sa.Uuid(), nullable=True),
        sa.Column("previous_id", sa.Uuid(), nullable=True),
        *_stamps(),
        _project("procurement_documents"),
        sa.CheckConstraint(_in("kind", KINDS), name="ck_procurement_documents_kind"),
        sa.CheckConstraint(_in("status", STATUSES), name="ck_procurement_documents_status"),
        sa.CheckConstraint("version >= 1", name="ck_procurement_documents_version"),
        sa.UniqueConstraint(
            "project_id", "kind", "reference", name="uq_procurement_documents_reference"
        ),
    )
    op.create_index(
        "ix_procurement_documents_organization_id", "procurement_documents", ["organization_id"]
    )
    op.create_index(
        "ix_procurement_documents_list",
        "procurement_documents",
        ["project_id", "kind", "event_on", "id"],
    )
    op.create_index(
        "ix_procurement_documents_vendor",
        "procurement_documents",
        ["project_id", "vendor_id", "kind"],
    )
    op.create_index(
        "ix_procurement_documents_source",
        "procurement_documents",
        ["project_id", "source_ids"],
        postgresql_using="gin",
    )

    op.create_table(
        "procurement_previews",
        sa.Column("id", sa.Uuid(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        _org("procurement_previews"),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        _user("procurement_previews", "actor_id"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        _project("procurement_previews"),
        sa.UniqueConstraint("project_id", "digest", name="uq_procurement_previews_digest"),
    )
    op.create_index(
        "ix_procurement_previews_organization_id", "procurement_previews", ["organization_id"]
    )
    op.create_index("ix_procurement_previews_expiry", "procurement_previews", ["expires_at"])

    op.create_table(
        "procurement_sequences",
        sa.Column("project_id", sa.Uuid(), primary_key=True),
        sa.Column("kind", sa.String(24), primary_key=True),
        _org("procurement_sequences"),
        sa.Column("last_value", sa.Integer(), server_default="0", nullable=False),
        _project("procurement_sequences"),
    )
    op.create_index(
        "ix_procurement_sequences_organization_id", "procurement_sequences", ["organization_id"]
    )

    op.create_table(
        "procurement_approvals",
        sa.Column("id", sa.Uuid(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        _org("procurement_approvals"),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("approval_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("subject_version", sa.Integer(), nullable=False),
        sa.Column("workflow_id", sa.Uuid(), nullable=True),
        sa.Column("policy_id", sa.Uuid(), nullable=True),
        sa.Column("policy_version", sa.Integer(), nullable=True),
        _money("amount", nullable=True),
        sa.Column("department_id", sa.Uuid(), nullable=True),
        sa.Column("state", sa.String(10), server_default="pending", nullable=False),
        _user("procurement_approvals", "requested_by"),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
        _user("procurement_approvals", "decided_by"),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.String(1000), nullable=True),
        sa.Column("purpose", sa.String(10), server_default="approve", nullable=False),
        sa.Column("effective_on", sa.Date(), nullable=True),
        *_stamps(),
        _project("procurement_approvals"),
        sa.CheckConstraint(_in("kind", KINDS), name="ck_procurement_approvals_kind"),
        sa.CheckConstraint(
            _in("state", ("pending", "approved", "returned", "rejected", "withdrawn", "expired")),
            name="ck_procurement_approvals_state",
        ),
        sa.CheckConstraint(
            _in("purpose", ("approve", "cancel", "reversal")),
            name="ck_procurement_approvals_purpose",
        ),
        sa.UniqueConstraint("approval_id", name="uq_procurement_approvals_approval_id"),
    )
    op.create_index(
        "ix_procurement_approvals_organization_id", "procurement_approvals", ["organization_id"]
    )
    op.create_index(
        "uq_procurement_approvals_open",
        "procurement_approvals",
        ["subject_id", "subject_version"],
        unique=True,
        postgresql_where=sa.text("state = 'pending'"),
    )
    op.create_index(
        "ix_procurement_approvals_queue",
        "procurement_approvals",
        ["project_id", "state", "due_at", "id"],
    )

    op.create_table(
        "procurement_obligations",
        sa.Column("id", sa.Uuid(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        _org("procurement_obligations"),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("obligation_key", sa.String(300), nullable=False),
        sa.Column("source_kind", sa.String(16), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("source_version", sa.Integer(), nullable=False),
        sa.Column("line_key", sa.Uuid(), nullable=True),
        sa.Column("vendor_id", sa.Uuid(), nullable=True),
        sa.Column("department_id", sa.Uuid(), nullable=True),
        sa.Column("cost_center_id", sa.Uuid(), nullable=True),
        sa.Column("cost_code_id", sa.Uuid(), nullable=True),
        sa.Column("budget_plan_id", sa.Uuid(), nullable=True),
        sa.Column("budget_line_key", sa.Uuid(), nullable=True),
        sa.Column("budget_month", sa.Date(), nullable=True),
        sa.Column("timing", sa.String(12), server_default="principal", nullable=False),
        *[
            _money(n)
            for n in (
                "planned",
                "earmarked",
                "committed",
                "consumed",
                "unbilled",
                "payable",
                "recorded",
                "cleared",
                "future_cash",
            )
        ],
        sa.Column("planned_on", sa.Date(), nullable=True),
        sa.Column("expected_on", sa.Date(), nullable=True),
        sa.Column("due_on", sa.Date(), nullable=True),
        sa.Column("cash_id", sa.Uuid(), nullable=True),
        sa.Column("links", postgresql.JSONB(), server_default="[]", nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("closed", sa.Boolean(), server_default="false", nullable=False),
        *_stamps(),
        _project("procurement_obligations"),
        sa.UniqueConstraint("project_id", "obligation_key", name="uq_procurement_obligations_key"),
        sa.CheckConstraint(
            _in("source_kind", KINDS), name="ck_procurement_obligations_source_kind"
        ),
        sa.CheckConstraint(
            _in("timing", ("principal", "retention", "withholding", "advance")),
            name="ck_procurement_obligations_timing",
        ),
        sa.CheckConstraint(
            "earmarked >= 0 AND committed >= 0 AND consumed >= 0 AND unbilled >= 0 AND payable >= 0 AND recorded >= 0 AND cleared >= 0",
            name="ck_procurement_obligations_nonnegative",
        ),
        sa.CheckConstraint(
            "budget_month IS NULL OR extract(day FROM budget_month) = 1",
            name="ck_procurement_obligations_month",
        ),
    )
    op.create_index(
        "ix_procurement_obligations_organization_id", "procurement_obligations", ["organization_id"]
    )
    op.create_index(
        "ix_procurement_obligations_vendor",
        "procurement_obligations",
        ["project_id", "vendor_id", "expected_on"],
    )
    op.create_index(
        "ix_procurement_obligations_line",
        "procurement_obligations",
        ["project_id", "budget_line_key", "budget_month"],
    )

    op.create_table(
        "procurement_obligation_events",
        sa.Column("id", sa.Uuid(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        _org("procurement_obligation_events"),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column(
            "obligation_id",
            sa.Uuid(),
            sa.ForeignKey(
                "procurement_obligations.id",
                ondelete="CASCADE",
                name="fk_procurement_obligation_events_obligation_id_procurement_obligations",
            ),
            nullable=False,
        ),
        sa.Column("obligation_key", sa.String(300), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("source_kind", sa.String(16), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("source_version", sa.Integer(), nullable=False),
        sa.Column("event", sa.String(40), nullable=False),
        sa.Column("before", postgresql.JSONB(), nullable=False),
        sa.Column("after", postgresql.JSONB(), nullable=False),
        _user("procurement_obligation_events", "actor_id"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        _project("procurement_obligation_events"),
        sa.UniqueConstraint(
            "obligation_id", "version", name="uq_procurement_obligation_events_version"
        ),
    )
    op.create_index(
        "ix_procurement_obligation_events_organization_id",
        "procurement_obligation_events",
        ["organization_id"],
    )
    op.create_index(
        "ix_procurement_obligation_events_key",
        "procurement_obligation_events",
        ["project_id", "obligation_key", "created_at"],
    )
    # History is append-only: no update and no delete, whoever connects.
    op.execute(
        "CREATE FUNCTION procurement_history_immutable() RETURNS trigger LANGUAGE plpgsql AS"
        " $$BEGIN RAISE EXCEPTION 'procurement history is append-only'; END$$"
    )
    op.execute(
        "CREATE TRIGGER procurement_obligation_events_immutable BEFORE UPDATE OR DELETE ON procurement_obligation_events"
        " FOR EACH ROW WHEN (pg_trigger_depth() = 0) EXECUTE FUNCTION procurement_history_immutable()"
    )

    for table in TABLES:
        _rls(table)

    for table in ("approval_workflows", "approval_requests"):
        op.drop_constraint(op.f(f"ck_{table}_subject_type"), table, type_="check")
        op.create_check_constraint(
            op.f(f"ck_{table}_subject_type"), table, _in("subject_type", SUBJECTS)
        )
    op.drop_constraint(op.f("ck_planning_files_purpose"), "planning_files", type_="check")
    op.create_check_constraint(
        op.f("ck_planning_files_purpose"), "planning_files", _in("purpose", PURPOSES)
    )

    # The CRM Administrator's setup keys, recorded so a downgrade removes exactly these rows.
    for t in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {t} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    bind = op.get_bind()
    for permission in PERMISSIONS:
        bind.execute(
            sa.text(
                "WITH added AS ("
                " INSERT INTO module_role_permissions (role_id, permission)"
                " SELECT r.id, :permission FROM module_roles r"
                " WHERE r.module_id = 'crm' AND r.name = 'Administrator'"
                " ON CONFLICT DO NOTHING RETURNING role_id, permission)"
                " INSERT INTO fpna_access_grant_provenance (id, role_id, permission, origin, created_at, updated_at)"
                " SELECT gen_random_uuid(), role_id, permission, :origin, now(), now() FROM added"
                " ON CONFLICT DO NOTHING"
            ),
            {"permission": permission, "origin": ORIGIN},
        )
    for t in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {t} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    bind = op.get_bind()
    # Refuse to drop approval history that exists: an RC5 approval request was really made.
    used = bind.execute(
        sa.text("SELECT 1 FROM approval_requests WHERE subject_type LIKE 'procurement_%' LIMIT 1")
    ).first()
    if used is not None:
        raise RuntimeError("RC5 approval requests exist; downgrading would lose approval history.")
    for t in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {t} NO FORCE ROW LEVEL SECURITY")
    op.execute("SET LOCAL row_security = off")
    bind.execute(
        sa.text(
            "DELETE FROM module_role_permissions g USING fpna_access_grant_provenance v"
            " WHERE g.role_id = v.role_id AND g.permission = v.permission AND v.origin = :origin"
        ),
        {"origin": ORIGIN},
    )
    bind.execute(
        sa.text("DELETE FROM fpna_access_grant_provenance WHERE origin = :origin"),
        {"origin": ORIGIN},
    )
    for t in ("module_role_permissions", "module_roles"):
        op.execute(f"ALTER TABLE {t} FORCE ROW LEVEL SECURITY")
    if bind.execute(
        sa.text("SELECT 1 FROM planning_files WHERE purpose LIKE 'rc5_%' LIMIT 1")
    ).first():
        raise RuntimeError("RC5 files exist in planning storage; remove them before downgrading.")
    op.drop_constraint(op.f("ck_planning_files_purpose"), "planning_files", type_="check")
    op.create_check_constraint(
        op.f("ck_planning_files_purpose"), "planning_files", _in("purpose", PURPOSES_BEFORE)
    )
    bind.execute(sa.text("DELETE FROM approval_workflows WHERE subject_type LIKE 'procurement_%'"))
    for table in ("approval_workflows", "approval_requests"):
        op.drop_constraint(op.f(f"ck_{table}_subject_type"), table, type_="check")
        op.create_check_constraint(
            op.f(f"ck_{table}_subject_type"), table, _in("subject_type", SUBJECTS_BEFORE)
        )
    op.execute(
        "DROP TRIGGER IF EXISTS procurement_obligation_events_immutable ON procurement_obligation_events"
    )
    for table in reversed(TABLES):
        op.drop_table(table)
    op.execute("DROP FUNCTION IF EXISTS procurement_history_immutable()")
