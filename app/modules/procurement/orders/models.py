# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Tables of the orders domain (purchase orders, receipts, inspections, supplier returns, the stock
ledger and the invoiceable lots). All are project scoped: ``organization_id`` + ``project_id`` with
the composite project foreign key, so a row can never point at another tenant's project.

* An order belongs to one vendor. A change after issue is a *replacement* order (``previous_id``)
  in the same chain (``root_id``); obligation portions, lots and source reservations are keyed by the
  chain root, so the replacement switches the remaining balances without re-counting history.
* Order line counters (delivered, accepted, ...) are the running position of the effective version;
  the receipts, inspections, returns, lots and the append-only stock movements are the evidence.
* Stock: ``procurement_stock_movements`` is append-only (a reversal is a new row pointing at the one
  it compensates); ``procurement_stock_balances`` is the locked current position per (store, item),
  kept non-negative by constraint; ``procurement_stock_reservations`` holds the reserved bucket with
  its dates so balances can be read as of any day.
* ``procurement_lot_allocations`` is the append-only invoice allocation ledger of accepted lots.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.modules.procurement.common.models import (
    STATUSES,
    org_fk,
    project_fk,
    qty_col,
    rate_col,
    sql_in,
    user_fk,
    zero_money,
)

ORDER_MODES = ("competitive", "direct")
NATURES = ("material", "service")
SOURCE_KINDS = ("requisition", "award")
TERM_KINDS = ("advance", "delivery", "milestone", "balance")
RECEIPT_KINDS = ("goods", "service")
BUCKETS = ("accepted", "quarantine", "rejected")
RETURN_BUCKETS = ("accepted", "rejected")
RESOLUTIONS = ("replace", "credit")
STOCK_KINDS = ("opening", "issue", "transfer", "site_return", "adjust_in", "adjust_out")
MOVEMENT_SOURCES = ("receipt", "inspection", "return", "stock")
SNAPSHOT_KINDS = ("order", "receipt", "inspection", "return", "stock")
OPEN_STATES = ("draft", "submitted", "returned", "approved")


def _qty0() -> Mapped[Decimal]:
    return mapped_column(Numeric(15, 3), server_default="0", default=Decimal(0), nullable=False)


def _tax_rate() -> Mapped[Decimal]:
    return mapped_column(Numeric(10, 8), server_default="0", default=Decimal(0), nullable=False)


def _creator() -> Mapped[uuid.UUID]:
    # a record's preparer is part of its history (maker-checker): never nulled
    return mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)


def _uuids() -> Mapped[list[uuid.UUID]]:
    return mapped_column(ARRAY(Uuid), server_default="{}", default=list, nullable=False)


def _json() -> Mapped[dict[str, Any]]:
    return mapped_column(JSONB, nullable=False)


# --- orders ---------------------------------------------------------------------------------------


class ProcurementOrder(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "procurement_orders"
    __table_args__ = (
        project_fk("procurement_orders"),
        CheckConstraint(sql_in("status", STATUSES), name="status"),
        CheckConstraint(sql_in("mode", ORDER_MODES), name="mode"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint("mode <> 'direct' OR justification IS NOT NULL", name="direct_justified"),
        CheckConstraint(
            "previous_id IS NULL OR amendment_reason IS NOT NULL", name="amendment_reasoned"
        ),
        CheckConstraint("previous_id IS NULL OR previous_id <> id", name="not_self"),
        CheckConstraint(
            "base >= 0 AND tax >= 0 AND charges >= 0 AND gross = base + tax + charges", name="money"
        ),
        UniqueConstraint("project_id", "reference", name="uq_procurement_orders_reference"),
        # one live replacement per predecessor
        Index(
            "uq_procurement_orders_live_replacement",
            "previous_id",
            unique=True,
            postgresql_where="previous_id IS NOT NULL AND status NOT IN ('cancelled', 'rejected')",
        ),
        Index("ix_procurement_orders_list", "project_id", "ordered_on", "id"),
        Index("ix_procurement_orders_vendor", "project_id", "vendor_id", "status"),
        Index("ix_procurement_orders_root", "project_id", "root_id"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    reference: Mapped[str] = mapped_column(String(60), nullable=False)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1, nullable=False)
    status: Mapped[str] = mapped_column(String(16), server_default="draft", default="draft")
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID] = _creator()
    submitted_by: Mapped[uuid.UUID | None] = user_fk()
    # the responsible buyer (P11 delivery tracking); the preparer unless reassigned
    buyer_id: Mapped[uuid.UUID | None] = user_fk()
    vendor_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    root_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_orders.id", ondelete="RESTRICT"), nullable=False
    )
    previous_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("procurement_orders.id", ondelete="RESTRICT")
    )
    mode: Mapped[str] = mapped_column(String(12), nullable=False)
    ordered_on: Mapped[date] = mapped_column(Date, nullable=False)
    justification: Mapped[str | None] = mapped_column(String(1000))
    amendment_reason: Mapped[str | None] = mapped_column(String(1000))
    policy_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    policy_version: Mapped[int | None] = mapped_column(Integer)
    base: Mapped[Decimal] = zero_money()
    tax: Mapped[Decimal] = zero_money()
    charges: Mapped[Decimal] = zero_money()
    gross: Mapped[Decimal] = zero_money()
    data: Mapped[dict[str, Any]] = _json()  # the Rc5Order of this version, as submitted
    department_ids: Mapped[list[uuid.UUID]] = _uuids()
    committed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # once
    issued_on: Mapped[date | None] = mapped_column(Date)
    closed_on: Mapped[date | None] = mapped_column(Date)
    close_reason: Mapped[str | None] = mapped_column(String(1000))
    late: Mapped[bool] = mapped_column(Boolean, server_default="false", default=False)


class ProcurementOrderLine(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "procurement_order_lines"
    __table_args__ = (
        project_fk("procurement_order_lines"),
        CheckConstraint(sql_in("nature", NATURES), name="nature"),
        CheckConstraint(sql_in("source_kind", SOURCE_KINDS), name="source_kind"),
        CheckConstraint(
            "source_kind <> 'award' OR (award_id IS NOT NULL AND award_line_key IS NOT NULL)",
            name="award_source",
        ),
        CheckConstraint(
            "quantity > 0 AND rate >= 0 AND discount >= 0 AND tax_rate >= 0 AND tax_rate <= 1"
            " AND freight >= 0 AND other >= 0 AND base >= 0 AND tax >= 0",
            name="inputs",
        ),
        CheckConstraint("gross = base + tax + freight + other", name="gross"),
        CheckConstraint(
            "delivered >= 0 AND damaged >= 0 AND accepted >= 0 AND rejected >= 0"
            " AND returned_accepted >= 0 AND returned_rejected >= 0 AND reopened >= 0"
            " AND billed >= 0 AND reserved >= 0 AND converted_qty >= 0 AND converted_amount >= 0",
            name="counters",
        ),
        CheckConstraint("damaged <= delivered", name="damaged_subset"),
        CheckConstraint("accepted + rejected + damaged <= delivered", name="checked_subset"),
        CheckConstraint("returned_accepted <= accepted", name="returned_accepted"),
        CheckConstraint("returned_rejected <= rejected + damaged", name="returned_rejected"),
        CheckConstraint("billed <= accepted", name="billed_accepted"),
        CheckConstraint("delivered <= quantity + reopened", name="no_over_receipt"),
        UniqueConstraint("order_id", "line_key", name="uq_procurement_order_lines_key"),
        Index("ix_procurement_order_lines_item", "project_id", "item_id"),
        Index("ix_procurement_order_lines_requisition", "project_id", "requisition_id"),
        Index("ix_procurement_order_lines_award", "project_id", "award_id"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    nature: Mapped[str] = mapped_column(String(10), nullable=False)
    unit: Mapped[str] = mapped_column(String(40), nullable=False)
    source_kind: Mapped[str] = mapped_column(String(12), nullable=False)
    requisition_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    requisition_line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    requisition_version: Mapped[int] = mapped_column(Integer, nullable=False)
    award_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    award_line_key: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    award_version: Mapped[int | None] = mapped_column(Integer)
    quantity: Mapped[Decimal] = qty_col()
    rate: Mapped[Decimal] = rate_col()
    discount: Mapped[Decimal] = zero_money()
    tax_code: Mapped[str | None] = mapped_column(String(60))
    tax_rate: Mapped[Decimal] = _tax_rate()
    freight: Mapped[Decimal] = zero_money()
    other: Mapped[Decimal] = zero_money()
    base: Mapped[Decimal] = zero_money()
    tax: Mapped[Decimal] = zero_money()
    gross: Mapped[Decimal] = zero_money()
    delivery_on: Mapped[date] = mapped_column(Date, nullable=False)
    needed_on: Mapped[date | None] = mapped_column(Date)
    store_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    department_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    cost_code_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    cost_center_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    budget_plan_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    budget_line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    budget_month: Mapped[date] = mapped_column(Date, nullable=False)
    wbs_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    boq_line_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # running position of the effective version (carried to a replacement on its issue)
    delivered: Mapped[Decimal] = _qty0()
    damaged: Mapped[Decimal] = _qty0()
    accepted: Mapped[Decimal] = _qty0()
    rejected: Mapped[Decimal] = _qty0()  # rejected at inspection (damaged is kept apart)
    returned_accepted: Mapped[Decimal] = _qty0()
    returned_rejected: Mapped[Decimal] = _qty0()
    reopened: Mapped[Decimal] = _qty0()  # returned for replacement: deliverable again, once
    billed: Mapped[Decimal] = _qty0()
    reserved: Mapped[Decimal] = _qty0()  # what this chain line holds on its approved source
    converted_qty: Mapped[Decimal] = _qty0()  # PR earmark converted by this chain line
    converted_amount: Mapped[Decimal] = zero_money()
    late_days: Mapped[int] = mapped_column(Integer, server_default="0", default=0, nullable=False)


class ProcurementOrderTerm(UUIDPrimaryKeyMixin, Base):
    """Advance, delivery, milestone and balance terms; they reconcile exactly to the gross."""

    __tablename__ = "procurement_order_terms"
    __table_args__ = (
        project_fk("procurement_order_terms"),
        CheckConstraint(sql_in("kind", TERM_KINDS), name="kind"),
        CheckConstraint("amount >= 0", name="amount"),
        UniqueConstraint("order_id", "term_key", name="uq_procurement_order_terms_key"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    term_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    due_on: Mapped[date] = mapped_column(Date, nullable=False)
    amount: Mapped[Decimal] = zero_money()


# --- receipts and inspections ---------------------------------------------------------------------


class ProcurementReceipt(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "procurement_receipts"
    __table_args__ = (
        project_fk("procurement_receipts"),
        CheckConstraint(sql_in("status", STATUSES), name="status"),
        CheckConstraint(sql_in("kind", RECEIPT_KINDS), name="kind"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint("kind = 'service' OR store_id IS NOT NULL", name="goods_store"),
        CheckConstraint("kind = 'goods' OR store_id IS NULL", name="service_no_store"),
        UniqueConstraint("project_id", "reference", name="uq_procurement_receipts_reference"),
        # one delivery per supplier, order chain and supplier reference
        Index(
            "uq_procurement_receipts_delivery",
            "project_id",
            "vendor_id",
            "root_order_id",
            "delivery_reference_norm",
            unique=True,
            postgresql_where="status NOT IN ('cancelled', 'rejected', 'reversed')",
        ),
        Index("ix_procurement_receipts_list", "project_id", "received_on", "id"),
        Index("ix_procurement_receipts_order", "project_id", "root_order_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    reference: Mapped[str] = mapped_column(String(60), nullable=False)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1, nullable=False)
    status: Mapped[str] = mapped_column(String(16), server_default="draft", default="draft")
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID] = _creator()
    submitted_by: Mapped[uuid.UUID | None] = user_fk()
    order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_orders.id", ondelete="RESTRICT"), nullable=False
    )
    order_version: Mapped[int] = mapped_column(Integer, nullable=False)
    root_order_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    vendor_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    store_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    received_on: Mapped[date] = mapped_column(Date, nullable=False)
    delivery_reference: Mapped[str] = mapped_column(String(500), nullable=False)
    delivery_reference_norm: Mapped[str] = mapped_column(String(500), nullable=False)
    gate_entry: Mapped[str | None] = mapped_column(String(500))
    data: Mapped[dict[str, Any]] = _json()
    department_ids: Mapped[list[uuid.UUID]] = _uuids()
    posted_on: Mapped[date | None] = mapped_column(Date)
    reversed_on: Mapped[date | None] = mapped_column(Date)


class ProcurementReceiptLine(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "procurement_receipt_lines"
    __table_args__ = (
        project_fk("procurement_receipt_lines"),
        CheckConstraint(sql_in("nature", NATURES), name="nature"),
        CheckConstraint(
            "delivered > 0 AND damaged >= 0 AND accepted >= 0 AND rejected >= 0"
            " AND returned_accepted >= 0 AND returned_rejected >= 0",
            name="quantities",
        ),
        CheckConstraint("damaged <= delivered", name="damaged_subset"),
        CheckConstraint("accepted + rejected + damaged <= delivered", name="checked_subset"),
        CheckConstraint("returned_accepted <= accepted", name="returned_accepted"),
        CheckConstraint("returned_rejected <= rejected + damaged", name="returned_rejected"),
        UniqueConstraint("receipt_id", "line_key", name="uq_procurement_receipt_lines_key"),
        UniqueConstraint(
            "receipt_id", "order_line_key", name="uq_procurement_receipt_lines_order_line"
        ),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    receipt_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_receipts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    order_line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    nature: Mapped[str] = mapped_column(String(10), nullable=False)
    delivered: Mapped[Decimal] = qty_col()
    damaged: Mapped[Decimal] = _qty0()
    accepted: Mapped[Decimal] = _qty0()
    rejected: Mapped[Decimal] = _qty0()
    returned_accepted: Mapped[Decimal] = _qty0()
    returned_rejected: Mapped[Decimal] = _qty0()
    auto_accepted: Mapped[bool] = mapped_column(Boolean, server_default="false", default=False)
    batch: Mapped[str | None] = mapped_column(String(500))
    expires_on: Mapped[date | None] = mapped_column(Date)


class ProcurementInspection(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "procurement_inspections"
    __table_args__ = (
        project_fk("procurement_inspections"),
        CheckConstraint(sql_in("status", STATUSES), name="status"),
        CheckConstraint("version >= 1", name="version"),
        UniqueConstraint("project_id", "reference", name="uq_procurement_inspections_reference"),
        # no duplicate inspection: one open inspection per receipt at a time
        Index(
            "uq_procurement_inspections_open",
            "receipt_id",
            unique=True,
            postgresql_where="status IN ('draft', 'submitted', 'returned', 'approved')",
        ),
        Index("ix_procurement_inspections_list", "project_id", "inspected_on", "id"),
        Index("ix_procurement_inspections_receipt", "project_id", "receipt_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    reference: Mapped[str] = mapped_column(String(60), nullable=False)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1, nullable=False)
    status: Mapped[str] = mapped_column(String(16), server_default="draft", default="draft")
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID] = _creator()
    submitted_by: Mapped[uuid.UUID | None] = user_fk()
    receipt_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_receipts.id", ondelete="RESTRICT"), nullable=False
    )
    receipt_version: Mapped[int] = mapped_column(Integer, nullable=False)
    order_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    root_order_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    vendor_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    inspected_on: Mapped[date] = mapped_column(Date, nullable=False)
    data: Mapped[dict[str, Any]] = _json()
    department_ids: Mapped[list[uuid.UUID]] = _uuids()
    posted_on: Mapped[date | None] = mapped_column(Date)
    reversed_on: Mapped[date | None] = mapped_column(Date)


class ProcurementInspectionLine(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "procurement_inspection_lines"
    __table_args__ = (
        project_fk("procurement_inspection_lines"),
        CheckConstraint(
            "accepted >= 0 AND rejected >= 0 AND accepted + rejected > 0", name="quantities"
        ),
        CheckConstraint("rejected = 0 OR reason IS NOT NULL", name="rejection_reasoned"),
        UniqueConstraint("inspection_id", "line_key", name="uq_procurement_inspection_lines_key"),
        UniqueConstraint(
            "inspection_id", "receipt_line_id", name="uq_procurement_inspection_lines_receipt_line"
        ),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    inspection_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("procurement_inspections.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    receipt_line_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_receipt_lines.id", ondelete="RESTRICT"), nullable=False
    )
    receipt_line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    order_line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    accepted: Mapped[Decimal] = _qty0()
    rejected: Mapped[Decimal] = _qty0()
    reason: Mapped[str | None] = mapped_column(String(500))


# --- supplier returns -----------------------------------------------------------------------------


class ProcurementReturn(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "procurement_returns"
    __table_args__ = (
        project_fk("procurement_returns"),
        CheckConstraint(sql_in("status", STATUSES), name="status"),
        CheckConstraint(sql_in("resolution", RESOLUTIONS), name="resolution"),
        CheckConstraint("version >= 1", name="version"),
        UniqueConstraint("project_id", "reference", name="uq_procurement_returns_reference"),
        Index("ix_procurement_returns_list", "project_id", "returned_on", "id"),
        Index("ix_procurement_returns_vendor", "project_id", "vendor_id", "status"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    reference: Mapped[str] = mapped_column(String(60), nullable=False)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1, nullable=False)
    status: Mapped[str] = mapped_column(String(16), server_default="draft", default="draft")
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID] = _creator()
    submitted_by: Mapped[uuid.UUID | None] = user_fk()
    vendor_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    returned_on: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str] = mapped_column(String(1000), nullable=False)
    resolution: Mapped[str] = mapped_column(String(8), nullable=False)
    data: Mapped[dict[str, Any]] = _json()
    department_ids: Mapped[list[uuid.UUID]] = _uuids()
    posted_on: Mapped[date | None] = mapped_column(Date)
    reversed_on: Mapped[date | None] = mapped_column(Date)


class ProcurementReturnLine(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "procurement_return_lines"
    __table_args__ = (
        project_fk("procurement_return_lines"),
        CheckConstraint(sql_in("from_bucket", RETURN_BUCKETS), name="from_bucket"),
        CheckConstraint(
            "quantity > 0 AND billed_quantity >= 0 AND billed_quantity <= quantity"
            " AND reopened >= 0 AND reopened <= quantity",
            name="quantities",
        ),
        CheckConstraint(
            "from_bucket = 'accepted' OR billed_quantity = 0", name="rejected_unbilled"
        ),
        UniqueConstraint("return_id", "line_key", name="uq_procurement_return_lines_key"),
        Index("ix_procurement_return_lines_receipt_line", "project_id", "receipt_line_id"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    return_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_returns.id", ondelete="CASCADE"), nullable=False, index=True
    )
    line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    receipt_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    receipt_line_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_receipt_lines.id", ondelete="RESTRICT"), nullable=False
    )
    receipt_line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    root_order_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    order_line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    from_bucket: Mapped[str] = mapped_column(String(10), nullable=False)
    quantity: Mapped[Decimal] = qty_col()
    invoice_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    invoice_line_key: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    billed_quantity: Mapped[Decimal] = _qty0()  # of this line, already billed when it was posted
    reopened: Mapped[Decimal] = _qty0()  # deliverable again for a replacement (set once on post)


# --- stock documents, ledger and reservations ----------------------------------------------------


class ProcurementStockDocument(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "procurement_stock_documents"
    __table_args__ = (
        project_fk("procurement_stock_documents"),
        CheckConstraint(sql_in("status", STATUSES), name="status"),
        CheckConstraint(sql_in("kind", STOCK_KINDS), name="kind"),
        CheckConstraint("version >= 1", name="version"),
        CheckConstraint(
            "(kind = 'transfer' AND destination_id IS NOT NULL AND destination_id <> store_id)"
            " OR (kind <> 'transfer' AND destination_id IS NULL)",
            name="transfer_destination",
        ),
        UniqueConstraint(
            "project_id", "reference", name="uq_procurement_stock_documents_reference"
        ),
        Index("ix_procurement_stock_documents_list", "project_id", "moved_on", "id"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    reference: Mapped[str] = mapped_column(String(60), nullable=False)
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1, nullable=False)
    status: Mapped[str] = mapped_column(String(16), server_default="draft", default="draft")
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID] = _creator()
    submitted_by: Mapped[uuid.UUID | None] = user_fk()
    kind: Mapped[str] = mapped_column(String(12), nullable=False)
    moved_on: Mapped[date] = mapped_column(Date, nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    destination_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reason: Mapped[str] = mapped_column(String(1000), nullable=False)
    data: Mapped[dict[str, Any]] = _json()
    department_ids: Mapped[list[uuid.UUID]] = _uuids()
    posted_on: Mapped[date | None] = mapped_column(Date)
    reversed_on: Mapped[date | None] = mapped_column(Date)


class ProcurementStockLine(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "procurement_stock_lines"
    __table_args__ = (
        project_fk("procurement_stock_lines"),
        CheckConstraint("quantity > 0", name="quantity"),
        CheckConstraint("unit_cost IS NULL OR unit_cost >= 0", name="unit_cost"),
        UniqueConstraint("document_id", "line_key", name="uq_procurement_stock_lines_key"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("procurement_stock_documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    quantity: Mapped[Decimal] = qty_col()
    receipt_line_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("procurement_receipt_lines.id", ondelete="RESTRICT")
    )
    unit_cost: Mapped[Decimal | None] = rate_col(nullable=True)
    department_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    cost_code_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    cost_center_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    budget_plan_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    budget_line_key: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    budget_month: Mapped[date | None] = mapped_column(Date)
    wbs_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    boq_line_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class ProcurementStockMovement(UUIDPrimaryKeyMixin, Base):
    """Append-only. A reversal is a new row in the opposite direction pointing at its original;
    a transfer is two rows (out at the source store, in at the destination) sharing ``pair_id``."""

    __tablename__ = "procurement_stock_movements"
    __table_args__ = (
        project_fk("procurement_stock_movements"),
        CheckConstraint(sql_in("bucket", BUCKETS), name="bucket"),
        CheckConstraint("direction IN ('in', 'out')", name="direction"),
        CheckConstraint(sql_in("source_kind", MOVEMENT_SOURCES), name="source_kind"),
        CheckConstraint("entry IN ('post', 'reverse')", name="entry"),
        CheckConstraint("leg IS NULL OR leg IN ('out', 'in')", name="leg"),
        CheckConstraint("quantity > 0", name="quantity"),
        CheckConstraint("(entry = 'reverse') = (reverses_id IS NOT NULL)", name="reversal_link"),
        # idempotent posting: one movement per source line, store, bucket, direction and entry
        UniqueConstraint(
            "project_id",
            "source_kind",
            "source_id",
            "source_line_key",
            "store_id",
            "bucket",
            "direction",
            "entry",
            name="uq_procurement_stock_movements_source",
        ),
        Index(
            "uq_procurement_stock_movements_reverses",
            "reverses_id",
            unique=True,
            postgresql_where="reverses_id IS NOT NULL",
        ),
        Index(
            "ix_procurement_stock_movements_ledger", "project_id", "store_id", "item_id", "moved_on"
        ),
        Index("ix_procurement_stock_movements_list", "project_id", "moved_on", "id"),
        Index("ix_procurement_stock_movements_source", "project_id", "source_kind", "source_id"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    moved_on: Mapped[date] = mapped_column(Date, nullable=False)
    bucket: Mapped[str] = mapped_column(String(10), nullable=False)
    direction: Mapped[str] = mapped_column(String(3), nullable=False)
    quantity: Mapped[Decimal] = qty_col()
    source_kind: Mapped[str] = mapped_column(String(12), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    source_version: Mapped[int] = mapped_column(Integer, nullable=False)
    source_line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    entry: Mapped[str] = mapped_column(String(8), server_default="post", default="post")
    leg: Mapped[str | None] = mapped_column(String(3))
    pair_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reverses_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("procurement_stock_movements.id", ondelete="RESTRICT")
    )
    actor_id: Mapped[uuid.UUID | None] = user_fk()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ProcurementStockBalance(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The current position per store and item, locked (in stable store, item order) by every
    movement; never negative, reserved never above accepted."""

    __tablename__ = "procurement_stock_balances"
    __table_args__ = (
        project_fk("procurement_stock_balances"),
        CheckConstraint(
            "accepted >= 0 AND quarantine >= 0 AND rejected >= 0 AND reserved >= 0",
            name="nonnegative",
        ),
        CheckConstraint("reserved <= accepted", name="reserved_accepted"),
        UniqueConstraint(
            "project_id", "store_id", "item_id", name="uq_procurement_stock_balances_pair"
        ),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    accepted: Mapped[Decimal] = _qty0()
    quarantine: Mapped[Decimal] = _qty0()
    rejected: Mapped[Decimal] = _qty0()
    reserved: Mapped[Decimal] = _qty0()


class ProcurementStockReservation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Accepted stock held for an approved outbound document (site issue, transfer, adjustment out,
    supplier return) until it posts or is cancelled; dated so the reserved bucket reads as of a day."""

    __tablename__ = "procurement_stock_reservations"
    __table_args__ = (
        project_fk("procurement_stock_reservations"),
        CheckConstraint("quantity > 0", name="quantity"),
        CheckConstraint(sql_in("source_kind", MOVEMENT_SOURCES), name="source_kind"),
        CheckConstraint(
            "released_on IS NULL OR release_reason IN ('posted', 'cancelled', 'rejected')",
            name="release_reason",
        ),
        UniqueConstraint(
            "project_id",
            "source_kind",
            "source_id",
            "source_line_key",
            "store_id",
            name="uq_procurement_stock_reservations_source",
        ),
        Index("ix_procurement_stock_reservations_pair", "project_id", "store_id", "item_id"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    quantity: Mapped[Decimal] = qty_col()
    source_kind: Mapped[str] = mapped_column(String(12), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    source_line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    reserved_on: Mapped[date] = mapped_column(Date, nullable=False)
    released_on: Mapped[date | None] = mapped_column(Date)
    release_reason: Mapped[str | None] = mapped_column(String(10))


# --- invoiceable lots and the allocation ledger --------------------------------------------------


class ProcurementLot(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One accepted quantity of one order line (an auto-acceptance, an inspection line or a service
    acceptance). Invoices allocate lots oldest first; returns reduce them."""

    __tablename__ = "procurement_lots"
    __table_args__ = (
        project_fk("procurement_lots"),
        CheckConstraint("status IN ('active', 'reversed')", name="status"),
        CheckConstraint(
            "accepted > 0 AND returned >= 0 AND billed >= 0 AND returned <= accepted AND billed <= accepted",
            name="quantities",
        ),
        UniqueConstraint(
            "project_id", "source_id", "receipt_line_key", name="uq_procurement_lots_source"
        ),
        Index(
            "ix_procurement_lots_line",
            "project_id",
            "root_order_id",
            "line_key",
            "accepted_on",
            "id",
        ),
        Index("ix_procurement_lots_receipt", "project_id", "receipt_id"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    root_order_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, nullable=False
    )  # the version it was received on
    line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)  # the order line
    receipt_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_receipts.id", ondelete="RESTRICT"), nullable=False
    )
    receipt_line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    inspection_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("procurement_inspections.id", ondelete="RESTRICT")
    )
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)  # receipt or inspection
    accepted_on: Mapped[date] = mapped_column(Date, nullable=False)
    accepted: Mapped[Decimal] = qty_col()
    returned: Mapped[Decimal] = _qty0()
    billed: Mapped[Decimal] = _qty0()
    status: Mapped[str] = mapped_column(String(10), server_default="active", default="active")


class ProcurementLotAllocation(UUIDPrimaryKeyMixin, Base):
    """Append-only: an invoice's allocation of a lot (positive) or its release (negative, pointing
    at the allocation it releases)."""

    __tablename__ = "procurement_lot_allocations"
    __table_args__ = (
        project_fk("procurement_lot_allocations"),
        CheckConstraint("quantity <> 0", name="quantity"),
        CheckConstraint("(quantity < 0) = (releases_id IS NOT NULL)", name="release_link"),
        Index(
            "uq_procurement_lot_allocations_release",
            "releases_id",
            unique=True,
            postgresql_where="releases_id IS NOT NULL",
        ),
        Index("ix_procurement_lot_allocations_invoice", "project_id", "invoice_id"),
        Index("ix_procurement_lot_allocations_line", "project_id", "root_order_id", "line_key"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    lot_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("procurement_lots.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    invoice_version: Mapped[int] = mapped_column(Integer, nullable=False)
    root_order_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    line_key: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(15, 3), nullable=False)
    releases_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("procurement_lot_allocations.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


# --- revision history -----------------------------------------------------------------------------


class ProcurementSupplySnapshot(UUIDPrimaryKeyMixin, Base):
    """Immutable copy of each saved version of an order, receipt, inspection, return or stock
    document (full replacement of a draft keeps its history)."""

    __tablename__ = "procurement_supply_snapshots"
    __table_args__ = (
        project_fk("procurement_supply_snapshots"),
        CheckConstraint(sql_in("kind", SNAPSHOT_KINDS), name="kind"),
        UniqueConstraint(
            "kind", "record_id", "version", name="uq_procurement_supply_snapshots_version"
        ),
        Index("ix_procurement_supply_snapshots_record", "project_id", "record_id", "version"),
    )

    organization_id: Mapped[uuid.UUID] = org_fk()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    kind: Mapped[str] = mapped_column(String(12), nullable=False)
    record_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    data: Mapped[dict[str, Any]] = _json()
    reason: Mapped[str | None] = mapped_column(String(1000))
    actor_id: Mapped[uuid.UUID | None] = user_fk()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


__all__ = [
    "OPEN_STATES",
    "ProcurementInspection",
    "ProcurementInspectionLine",
    "ProcurementLot",
    "ProcurementLotAllocation",
    "ProcurementOrder",
    "ProcurementOrderLine",
    "ProcurementOrderTerm",
    "ProcurementReceipt",
    "ProcurementReceiptLine",
    "ProcurementReturn",
    "ProcurementReturnLine",
    "ProcurementStockBalance",
    "ProcurementStockDocument",
    "ProcurementStockLine",
    "ProcurementStockMovement",
    "ProcurementStockReservation",
    "ProcurementSupplySnapshot",
]
