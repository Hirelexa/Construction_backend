"""project foundation: general information

Extends ``projects`` with the details of the General Information page (legal name, company, type,
development model, full location, schedule, measurement system, financial year, logo and cover).
The name, city, address and status already there are part of the page, so nothing is kept twice.
Every new column is optional except ``project_number``, the number in the project's "PRJ-0001" id:
existing projects are numbered in the order they were made, per organization.

Revision ID: 0102
Revises: 0101
Create Date: 2026-12-19 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0102"
down_revision: str | None = "0101"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PROJECT_TYPES = (
    "residential_apartments",
    "residential_villas",
    "plotted_development",
    "office_buildings",
    "retail",
    "industrial",
    "infrastructure",
    "institutional",
    "mixed_use",
)
DEVELOPMENT_MODELS = (
    "joint_development",
    "owned_development",
    "lease",
    "contract_development",
)
MEASUREMENT_SYSTEMS = ("metric", "imperial")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IS NULL OR {column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _columns() -> list[sa.Column[object]]:
    return [
        sa.Column("legal_name", sa.String(200)),
        sa.Column("company", sa.String(120)),
        sa.Column("business_unit", sa.String(120)),
        sa.Column("project_type", sa.String(30)),
        sa.Column("development_model", sa.String(30)),
        sa.Column("description", sa.String(2000)),
        sa.Column("country", sa.String(80)),
        sa.Column("state", sa.String(80)),
        sa.Column("district", sa.String(80)),
        sa.Column("locality", sa.String(120)),
        sa.Column("pin_code", sa.String(10)),
        sa.Column("latitude", sa.Numeric(9, 6)),
        sa.Column("longitude", sa.Numeric(9, 6)),
        sa.Column("planned_start_date", sa.Date()),
        sa.Column("planned_completion_date", sa.Date()),
        sa.Column("actual_start_date", sa.Date()),
        sa.Column("measurement_system", sa.String(10)),
        sa.Column("financial_year", sa.String(7)),
        sa.Column("logo_key", sa.String(200)),
        sa.Column("logo_content_type", sa.String(20)),
        sa.Column("logo_version", sa.Integer(), server_default="0", nullable=False),
        sa.Column("cover_key", sa.String(200)),
        sa.Column("cover_content_type", sa.String(20)),
        sa.Column("cover_version", sa.Integer(), server_default="0", nullable=False),
    ]


def upgrade() -> None:
    op.add_column("projects", sa.Column("project_number", sa.Integer()))
    for column in _columns():
        op.add_column("projects", column)
    op.execute(
        """
        UPDATE projects SET project_number = numbered.n
        FROM (
            SELECT id, row_number() OVER (
                PARTITION BY organization_id ORDER BY created_at, id
            ) AS n
            FROM projects
        ) AS numbered
        WHERE projects.id = numbered.id
        """
    )
    op.alter_column("projects", "project_number", nullable=False)
    op.create_unique_constraint(
        op.f("uq_projects_organization_id_project_number"),
        "projects",
        ["organization_id", "project_number"],
    )
    checks = {
        "project_type": _in("project_type", PROJECT_TYPES),
        "development_model": _in("development_model", DEVELOPMENT_MODELS),
        "measurement_system": _in("measurement_system", MEASUREMENT_SYSTEMS),
        "latitude": "latitude IS NULL OR latitude BETWEEN -90 AND 90",
        "longitude": "longitude IS NULL OR longitude BETWEEN -180 AND 180",
        "planned_dates": (
            "planned_start_date IS NULL OR planned_completion_date IS NULL "
            "OR planned_completion_date >= planned_start_date"
        ),
        "logo": "(logo_key IS NULL) = (logo_content_type IS NULL)",
        "cover": "(cover_key IS NULL) = (cover_content_type IS NULL)",
    }
    for name, condition in checks.items():
        op.create_check_constraint(op.f(f"ck_projects_{name}"), "projects", condition)


def downgrade() -> None:
    for name in (
        "cover",
        "logo",
        "planned_dates",
        "longitude",
        "latitude",
        "measurement_system",
        "development_model",
        "project_type",
    ):
        op.drop_constraint(op.f(f"ck_projects_{name}"), "projects", type_="check")
    op.drop_constraint(
        op.f("uq_projects_organization_id_project_number"), "projects", type_="unique"
    )
    for column in reversed(_columns()):
        op.drop_column("projects", column.name)
    op.drop_column("projects", "project_number")
