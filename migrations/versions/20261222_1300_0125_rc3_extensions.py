"""RC3 sales-plan extensions and recovery of the original 0122 migration collision.

The original RC3 migration shared revision 0122 with the deliverable-document migration. This
revision applies after 0124 and safely repairs databases that may have applied either version of
0122 before the collision was fixed.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0125"
down_revision: str | None = "0124"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _ensure_deliverable_columns() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    table = "design_deliverable_rows"
    if not inspector.has_table(table):
        raise RuntimeError("The design deliverable rows table must exist before migration 0125.")

    existing = {column["name"] for column in inspector.get_columns(table)}
    for name, column_type in (
        ("document_key", sa.String(length=100)),
        ("document_name", sa.String(length=255)),
        ("document_type", sa.String(length=100)),
        ("document_size", sa.Integer()),
    ):
        if name not in existing:
            op.add_column(table, sa.Column(name, column_type, nullable=True))
            existing.add(name)


def _ensure_index(table: str, name: str, columns: list[str]) -> None:
    indexes = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}
    if name not in indexes:
        op.create_index(name, table, columns, unique=False)


def _ensure_policy(table: str) -> None:
    bind = op.get_bind()
    policy_name = f"{table}_tenant"
    exists = bind.execute(
        sa.text(
            "SELECT EXISTS ("
            "SELECT 1 FROM pg_policies "
            "WHERE schemaname = current_schema() AND tablename = :table "
            "AND policyname = :policy)"
        ),
        {"table": table, "policy": policy_name},
    ).scalar_one()
    if not exists:
        op.execute(
            f"CREATE POLICY {policy_name} ON {table} "
            "USING (organization_id = app_org_id()) "
            "WITH CHECK (organization_id = app_org_id())"
        )


def _set_planning_file_purpose_constraint(purposes: str) -> None:
    constraint_name = op.f("ck_planning_files_purpose")
    constraints = sa.inspect(op.get_bind()).get_check_constraints("planning_files")
    if any(constraint["name"] == constraint_name for constraint in constraints):
        op.drop_constraint(constraint_name, "planning_files", type_="check")
    op.create_check_constraint(constraint_name, "planning_files", purposes)


def upgrade() -> None:
    _ensure_deliverable_columns()

    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("sales_plan_allocations"):
        op.create_table(
            "sales_plan_allocations",
            sa.Column("organization_id", sa.Uuid(), nullable=False),
            sa.Column("project_id", sa.Uuid(), nullable=False),
            sa.Column("plan_id", sa.Uuid(), nullable=False),
            sa.Column("month", sa.Date(), nullable=False),
            sa.Column("party_kind", sa.String(length=15), nullable=False),
            sa.Column("party_id", sa.Uuid(), nullable=False),
            sa.Column("units", sa.Integer(), nullable=False),
            sa.Column("value", sa.Numeric(precision=18, scale=2), nullable=False),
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
                "party_kind IN ('salesperson', 'channel_partner')",
                name=op.f("ck_sales_plan_allocations_party_kind"),
            ),
            sa.CheckConstraint(
                "extract(day FROM month) = 1",
                name=op.f("ck_sales_plan_allocations_month"),
            ),
            sa.CheckConstraint(
                "units >= 0 AND value >= 0",
                name=op.f("ck_sales_plan_allocations_amounts"),
            ),
            sa.ForeignKeyConstraint(
                ["created_by"],
                ["users.id"],
                name=op.f("fk_sales_plan_allocations_created_by_users"),
                ondelete="SET NULL",
            ),
            sa.ForeignKeyConstraint(
                ["organization_id"],
                ["organizations.id"],
                name=op.f("fk_sales_plan_allocations_organization_id_organizations"),
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["plan_id", "project_id", "organization_id"],
                ["sales_plans.id", "sales_plans.project_id", "sales_plans.organization_id"],
                name="fk_sales_plan_allocations_plan_id_sales_plans",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("id", name=op.f("pk_sales_plan_allocations")),
            sa.UniqueConstraint(
                "plan_id",
                "month",
                "party_kind",
                "party_id",
                name="uq_sales_plan_allocations_party",
            ),
        )

    _ensure_index(
        "sales_plan_allocations",
        "ix_sales_plan_allocations_organization_id",
        ["organization_id"],
    )
    _ensure_index(
        "sales_plan_allocations",
        "ix_sales_plan_allocations_plan",
        ["plan_id", "month"],
    )

    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("sales_plan_exclusions"):
        op.create_table(
            "sales_plan_exclusions",
            sa.Column("organization_id", sa.Uuid(), nullable=False),
            sa.Column("project_id", sa.Uuid(), nullable=False),
            sa.Column("plan_id", sa.Uuid(), nullable=False),
            sa.Column("unit_id", sa.Uuid(), nullable=False),
            sa.Column("reason", sa.String(length=20), nullable=False),
            sa.Column("note", sa.String(length=300), nullable=True),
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
                "reason IN ('owner_reserved', 'litigation', 'design_hold', "
                "'management_hold', 'handed_over', 'not_for_sale', 'other')",
                name=op.f("ck_sales_plan_exclusions_reason"),
            ),
            sa.ForeignKeyConstraint(
                ["created_by"],
                ["users.id"],
                name=op.f("fk_sales_plan_exclusions_created_by_users"),
                ondelete="SET NULL",
            ),
            sa.ForeignKeyConstraint(
                ["organization_id"],
                ["organizations.id"],
                name=op.f("fk_sales_plan_exclusions_organization_id_organizations"),
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["plan_id", "project_id", "organization_id"],
                ["sales_plans.id", "sales_plans.project_id", "sales_plans.organization_id"],
                name="fk_sales_plan_exclusions_plan_id_sales_plans",
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["unit_id", "organization_id"],
                ["units.id", "units.organization_id"],
                name="fk_sales_plan_exclusions_unit_id_units",
            ),
            sa.PrimaryKeyConstraint("id", name=op.f("pk_sales_plan_exclusions")),
            sa.UniqueConstraint("plan_id", "unit_id", name="uq_sales_plan_exclusions_unit"),
        )

    _ensure_index(
        "sales_plan_exclusions",
        "ix_sales_plan_exclusions_organization_id",
        ["organization_id"],
    )
    _ensure_index(
        "sales_plan_exclusions",
        "ix_sales_plan_exclusions_plan",
        ["plan_id"],
    )

    _set_planning_file_purpose_constraint(
        "purpose IN ('import_xlsx', 'payment_proof', 'settlement_evidence', "
        "'dispute_evidence', 'export')"
    )
    for table in ("sales_plan_allocations", "sales_plan_exclusions"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        _ensure_policy(table)


def downgrade() -> None:
    op.execute("DELETE FROM planning_files WHERE purpose = 'dispute_evidence'")
    _set_planning_file_purpose_constraint(
        "purpose IN ('import_xlsx', 'payment_proof', 'settlement_evidence', 'export')"
    )

    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("sales_plan_exclusions"):
        op.drop_table("sales_plan_exclusions")
    if inspector.has_table("sales_plan_allocations"):
        op.drop_table("sales_plan_allocations")
