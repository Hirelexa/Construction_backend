"""invoice corrections: an Administrator may edit what an invoice says and asks for

Revision ID: 0091
Revises: 0090
Create Date: 2026-12-17 10:00:00

Until now the database refused every change to an invoice except the running total and voiding. An
Administrator can now correct the buyer's name and address, the description, the amount, the tax and
the due date (the service checks who, and writes the audit entry). The number, the issue date, the
booking and the milestone stay fixed, and so does everything on a void invoice.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0091"
down_revision: str | None = "0090"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RUNNING = (
    "'received_amount', 'voided_at', 'voided_by', 'void_reason', 'updated_at', 'tax_amount', "
    "'total_amount'"
)
CORRECTABLE = (
    "'billed_to_name', 'billed_to_address', 'milestone_name', 'share_percent', 'taxable_amount', "
    "'tax_percent', 'due_date'"
)


def upgrade() -> None:
    op.execute("DROP TRIGGER invoices_frozen ON invoices")
    op.execute(
        "CREATE TRIGGER invoices_frozen BEFORE UPDATE ON invoices FOR EACH ROW "
        f"EXECUTE FUNCTION finance_record_frozen({RUNNING}, {CORRECTABLE})"
    )
    op.execute(
        "CREATE TRIGGER invoices_void_frozen BEFORE UPDATE ON invoices FOR EACH ROW "
        f"WHEN (OLD.voided_at IS NOT NULL) EXECUTE FUNCTION finance_record_frozen({RUNNING})"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER invoices_void_frozen ON invoices")
    op.execute("DROP TRIGGER invoices_frozen ON invoices")
    op.execute(
        "CREATE TRIGGER invoices_frozen BEFORE UPDATE ON invoices FOR EACH ROW "
        f"EXECUTE FUNCTION finance_record_frozen({RUNNING})"
    )
