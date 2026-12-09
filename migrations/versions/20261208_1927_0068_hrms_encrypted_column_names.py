"""align sealed HRMS field names with the ORM

Revision ID: 0068
Revises: 0067
Create Date: 2026-12-08 19:27:00

Some databases already have these values under their earlier column names. Rename them in place
so the encrypted data is preserved and the current ORM can read it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0068"
down_revision: str | None = "0067"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _rename_column(table: str, source: str, target: str) -> None:
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}
    if source in columns and target not in columns:
        op.alter_column(table, source, new_column_name=target)
    elif source not in columns and target in columns:
        return
    else:
        raise RuntimeError(
            f"Cannot safely rename {table}.{source} to {target}; found columns: "
            f"{', '.join(sorted(columns))}"
        )


def upgrade() -> None:
    _rename_column("contractor_workers", "id_number_enc", "id_encrypted")
    _rename_column("labour_contractors", "pan_enc", "pan_encrypted")
    _rename_column("labour_contractors", "bank_account_enc", "bank_account_encrypted")


def downgrade() -> None:
    # Nothing to undo. 0059 creates these columns under the names upgrade() settles on, so renaming
    # them back here would leave 0059's downgrade looking for columns that no longer exist. A
    # database that once had the earlier names keeps the current ones, which is what 0059 expects.
    pass
