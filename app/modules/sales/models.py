"""Sales tables: opportunities, site visits, cost sheets, bookings. Design reference:
schema/sales.sql (the migrations are the truth).

Every parent link is a composite foreign key that carries ``organization_id``, and where a record
must stay inside one project the link also carries ``project_id``, so the database rejects a booking
that joins a lead of one project to a unit of another. Money is ``numeric(14,2)``, never a float.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import CITEXT, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

STAGE_KINDS = ("open", "won", "lost")
VISIT_STATUSES = ("scheduled", "completed", "no_show", "cancelled")
BOOKING_STATUSES = ("booked", "registered", "cancelled")
BOOKING_EVENTS = ("created", "repriced", "reassigned", "registered", "cancelled")
COUNTER_KINDS = ("opportunity", "cost_sheet", "booking")
MONEY = Numeric(14, 2)


def _sql(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _org(*, index: bool = True) -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), index=index, nullable=False
    )


def _user() -> Mapped[uuid.UUID | None]:
    return mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


def _money(default: bool = True) -> Mapped[Decimal]:
    if default:
        return mapped_column(MONEY, server_default="0", default=Decimal(0))
    return mapped_column(MONEY)


def _in_project(table: str, column: str, name: str) -> ForeignKeyConstraint:
    """A parent that must be in the same project as the child."""
    return ForeignKeyConstraint(
        [column, "project_id", "organization_id"],
        [f"{table}.id", f"{table}.project_id", f"{table}.organization_id"],
        name=name,
    )


class SalesCounter(Base):
    """One row per project and kind. The next number is one atomic upsert."""

    __tablename__ = "sales_counters"
    __table_args__ = (
        CheckConstraint(f"kind IN ({_sql(COUNTER_KINDS)})", name="kind"),
        CheckConstraint("last_number >= 0", name="last_number"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_sales_counters_project_id_projects",
        ),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    organization_id: Mapped[uuid.UUID] = _org()
    kind: Mapped[str] = mapped_column(String(20), primary_key=True)
    last_number: Mapped[int] = mapped_column(BigInteger, server_default="0", default=0)


class OpportunityStage(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Stages are data per project. ``kind`` says whether a stage is open or an end state."""

    __tablename__ = "opportunity_stages"
    __table_args__ = (
        CheckConstraint(f"kind IN ({_sql(STAGE_KINDS)})", name="kind"),
        UniqueConstraint("project_id", "name", name="uq_opportunity_stages_project_id_name"),
        UniqueConstraint("id", "organization_id", name="uq_opportunity_stages_id_organization_id"),
        UniqueConstraint(
            "id", "organization_id", "kind", name="uq_opportunity_stages_id_organization_id_kind"
        ),
        Index(
            "uq_opportunity_stage_end_kind",
            "project_id",
            "kind",
            unique=True,
            postgresql_where=text("kind <> 'open'"),
        ),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_opportunity_stages_project_id_projects",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(60))
    kind: Mapped[str] = mapped_column(String(5), server_default="open", default="open")
    sort_order: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)
    is_active: Mapped[bool] = mapped_column(server_default=text("true"), default=True)


class Opportunity(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A lead that became a sales pursuit. One per lead, forever."""

    __tablename__ = "opportunities"
    __table_args__ = (
        CheckConstraint(f"outcome IN ({_sql(STAGE_KINDS)})", name="outcome"),
        CheckConstraint("expected_value >= 0", name="expected_value"),
        CheckConstraint("(outcome = 'open') = (closed_at IS NULL)", name="closed"),
        CheckConstraint("outcome <> 'lost' OR lost_reason IS NOT NULL", name="lost_reason"),
        UniqueConstraint(
            "project_id", "opportunity_number", name="uq_opportunities_project_id_number"
        ),
        UniqueConstraint("lead_id", name="uq_opportunities_lead_id"),
        UniqueConstraint("id", "organization_id", name="uq_opportunities_id_organization_id"),
        Index("ix_opportunities_stage", "project_id", "stage_id", text("created_at DESC")),
        Index(
            "ix_opportunities_owner",
            "project_id",
            "owner_id",
            postgresql_where=text("outcome = 'open'"),
        ),
        Index("ix_opportunities_keyset", "project_id", text("created_at DESC"), text("id DESC")),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_opportunities_project_id_projects",
        ),
        _in_project("leads", "lead_id", "fk_opportunities_lead_id_leads"),
        ForeignKeyConstraint(
            ["stage_id", "organization_id", "outcome"],
            [
                "opportunity_stages.id",
                "opportunity_stages.organization_id",
                "opportunity_stages.kind",
            ],
            name="fk_opportunities_stage_id_opportunity_stages",
        ),
        ForeignKeyConstraint(
            ["unit_type_id", "organization_id"],
            ["unit_types.id", "unit_types.organization_id"],
            name="fk_opportunities_unit_type_id_unit_types",
        ),
        _in_project("units", "unit_id", "fk_opportunities_unit_id_units"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    opportunity_number: Mapped[int] = mapped_column(BigInteger)
    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    stage_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    outcome: Mapped[str] = mapped_column(String(5), server_default="open", default="open")
    owner_id: Mapped[uuid.UUID | None] = _user()
    unit_type_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    unit_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    expected_value: Mapped[Decimal | None] = mapped_column(MONEY)
    expected_close_date: Mapped[date | None] = mapped_column(Date)
    lost_reason: Mapped[str | None] = mapped_column(String(200))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_trigger: Mapped[str] = mapped_column(
        String(30), server_default="manual", default="manual"
    )
    created_by: Mapped[uuid.UUID | None] = _user()
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)


class OpportunityStageHistory(UUIDPrimaryKeyMixin, Base):
    """Append-only record of stage changes (a trigger refuses update and delete)."""

    __tablename__ = "opportunity_stage_history"
    __table_args__ = (
        Index("ix_opportunity_stage_history", "opportunity_id", text("created_at DESC")),
        ForeignKeyConstraint(
            ["opportunity_id", "organization_id"],
            ["opportunities.id", "opportunities.organization_id"],
            ondelete="RESTRICT",
            name="fk_opportunity_stage_history_opportunity_id_opportunities",
        ),
        ForeignKeyConstraint(
            ["from_stage_id", "organization_id"],
            ["opportunity_stages.id", "opportunity_stages.organization_id"],
            name="fk_opportunity_stage_history_from_stage_id_opportunity_stages",
        ),
        ForeignKeyConstraint(
            ["to_stage_id", "organization_id"],
            ["opportunity_stages.id", "opportunity_stages.organization_id"],
            name="fk_opportunity_stage_history_to_stage_id_opportunity_stages",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    opportunity_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    from_stage_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    to_stage_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    changed_by: Mapped[uuid.UUID | None] = _user()
    changed_by_label: Mapped[str] = mapped_column(String(150))
    reason: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )


class SiteVisit(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "site_visits"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql(VISIT_STATUSES)})", name="status"),
        CheckConstraint("(status = 'completed') = (completed_at IS NOT NULL)", name="completed"),
        Index("ix_site_visits_schedule", "project_id", "scheduled_at"),
        Index("ix_site_visits_lead", "lead_id", text("scheduled_at DESC")),
        Index(
            "ix_site_visits_host_open",
            "host_id",
            "scheduled_at",
            postgresql_where=text("status = 'scheduled'"),
        ),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_site_visits_project_id_projects",
        ),
        _in_project("leads", "lead_id", "fk_site_visits_lead_id_leads"),
        _in_project("units", "unit_id", "fk_site_visits_unit_id_units"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    unit_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    host_id: Mapped[uuid.UUID | None] = _user()
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(10), server_default="scheduled", default="scheduled")
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome_note: Mapped[str | None] = mapped_column(String(500))
    created_by: Mapped[uuid.UUID | None] = _user()
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)
    opportunity_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("opportunities.id", ondelete="SET NULL")
    )
    visit_type: Mapped[str] = mapped_column(String(20), server_default="first", default="first")
    reschedule_count: Mapped[int] = mapped_column(Integer, server_default="0", default=0)
    check_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    check_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    check_in_meta: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )
    feedback_rating: Mapped[int | None] = mapped_column(SmallInteger)


class OpportunityNegotiation(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "opportunity_negotiations"
    __table_args__ = (Index("ix_opportunity_negotiations_opp", "opportunity_id"),)

    organization_id: Mapped[uuid.UUID] = _org(index=False)
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    opportunity_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("opportunities.id", ondelete="CASCADE"), nullable=False
    )
    cost_sheet_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    unit_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    requested_discount: Mapped[Decimal] = mapped_column(
        Numeric(14, 2), server_default="0", default=Decimal("0")
    )
    approved_discount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    status: Mapped[str] = mapped_column(String(24), server_default="pending", default="pending")
    approver_id: Mapped[uuid.UUID | None] = _user()
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


_TOTAL = (
    "base_price + floor_rise_amount + view_charge_amount + parking_amount "
    "+ other_charges_amount - discount_amount"
)


class CostSheet(UUIDPrimaryKeyMixin, Base):
    """A quote for one flat for one lead. Never edited: a changed quote is a new sheet."""

    __tablename__ = "cost_sheets"
    __table_args__ = (
        CheckConstraint("base_price >= 0", name="base_price"),
        CheckConstraint("floor_rise_amount >= 0", name="floor_rise_amount"),
        CheckConstraint("view_charge_amount >= 0", name="view_charge_amount"),
        CheckConstraint("parking_amount >= 0", name="parking_amount"),
        CheckConstraint("other_charges_amount >= 0", name="other_charges_amount"),
        CheckConstraint("discount_amount >= 0", name="discount_amount"),
        CheckConstraint("total_amount >= 0", name="total"),
        UniqueConstraint("project_id", "sheet_number", name="uq_cost_sheets_project_id_number"),
        UniqueConstraint("id", "organization_id", name="uq_cost_sheets_id_organization_id"),
        Index("ix_cost_sheets_lead", "lead_id", text("created_at DESC")),
        Index("ix_cost_sheets_unit", "unit_id"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_cost_sheets_project_id_projects",
        ),
        _in_project("leads", "lead_id", "fk_cost_sheets_lead_id_leads"),
        _in_project("units", "unit_id", "fk_cost_sheets_unit_id_units"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    sheet_number: Mapped[int] = mapped_column(BigInteger)
    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    unit_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    base_price: Mapped[Decimal] = _money(False)
    floor_rise_amount: Mapped[Decimal] = _money()
    view_charge_amount: Mapped[Decimal] = _money()
    parking_amount: Mapped[Decimal] = _money()
    other_charges_amount: Mapped[Decimal] = _money()
    discount_amount: Mapped[Decimal] = _money()
    total_amount: Mapped[Decimal] = mapped_column(
        MONEY, Computed(_TOTAL, persisted=True), nullable=True
    )
    valid_until: Mapped[date | None] = mapped_column(Date)
    created_by: Mapped[uuid.UUID | None] = _user()
    created_at: Mapped[datetime] = _created_at()


class Booking(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The sale of one unit to one buyer. The unit's price is copied here when it is booked."""

    __tablename__ = "bookings"
    __table_args__ = (
        CheckConstraint(f"status IN ({_sql(BOOKING_STATUSES)})", name="status"),
        CheckConstraint("base_price >= 0", name="base_price"),
        CheckConstraint("floor_rise_amount >= 0", name="floor_rise_amount"),
        CheckConstraint("view_charge_amount >= 0", name="view_charge_amount"),
        CheckConstraint("parking_amount >= 0", name="parking_amount"),
        CheckConstraint("other_charges_amount >= 0", name="other_charges_amount"),
        CheckConstraint("discount_amount >= 0", name="discount_amount"),
        CheckConstraint("token_amount >= 0", name="token_amount"),
        CheckConstraint("agreement_value > 0", name="agreement_positive"),
        CheckConstraint("token_amount <= agreement_value", name="token_within_value"),
        CheckConstraint("gst_rate >= 0 AND gst_rate <= 100", name="gst_rate"),
        CheckConstraint(
            "parking_type IN ('open', 'covered', 'side_by_side', 'back_to_back', 'package')",
            name="parking_type",
        ),
        CheckConstraint(
            "parking_level IS NULL OR (parking_level ~ '^B[0-9]{1,2}(\\+B[0-9]{1,2}){0,3}$' "
            "AND parking_type IS NOT NULL)",
            name="parking_level",
        ),
        CheckConstraint(
            "jsonb_typeof(signatures) = 'object' AND octet_length(signatures::text) <= 4096",
            name="signatures",
        ),
        CheckConstraint(
            "terms_snapshot IS NULL OR (jsonb_typeof(terms_snapshot) = 'array' "
            "AND octet_length(terms_snapshot::text) <= 20000)",
            name="terms_snapshot",
        ),
        CheckConstraint(
            "cancellation_charge IS NULL OR (cancellation_charge >= 0 AND status = 'cancelled')",
            name="cancellation_charge",
        ),
        CheckConstraint("parking_slots >= 1 AND parking_slots <= 20", name="parking_slots"),
        CheckConstraint(
            "(parking_type IS NULL) = (parking_slots IS NULL)", name="parking_entitlement"
        ),
        CheckConstraint("(status = 'registered') = (registered_on IS NOT NULL)", name="registered"),
        CheckConstraint(
            "(status = 'cancelled') = (cancelled_at IS NOT NULL) "
            "AND (status <> 'cancelled' OR cancel_reason IS NOT NULL)",
            name="cancelled",
        ),
        UniqueConstraint(
            "project_id", "booking_number", name="uq_bookings_project_id_booking_number"
        ),
        UniqueConstraint("id", "organization_id", name="uq_bookings_id_organization_id"),
        UniqueConstraint("id", "project_id", "organization_id", name="uq_bookings_id_project"),
        Index(
            "uq_bookings_one_live_per_unit",
            "unit_id",
            unique=True,
            postgresql_where=text("status <> 'cancelled'"),
        ),
        Index("ix_bookings_project_status", "project_id", "status"),
        Index("ix_bookings_keyset", "project_id", text("booked_on DESC"), text("id DESC")),
        Index(
            "ix_bookings_executive",
            "sales_executive_id",
            text("booked_on DESC"),
            postgresql_where=text("status <> 'cancelled'"),
        ),
        Index("ix_bookings_lead", "lead_id"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            name="fk_bookings_project_id_projects",
        ),
        _in_project("units", "unit_id", "fk_bookings_unit_id_units"),
        _in_project("leads", "lead_id", "fk_bookings_lead_id_leads"),
        ForeignKeyConstraint(
            ["opportunity_id", "organization_id"],
            ["opportunities.id", "opportunities.organization_id"],
            name="fk_bookings_opportunity_id_opportunities",
        ),
        ForeignKeyConstraint(
            ["cost_sheet_id", "organization_id"],
            ["cost_sheets.id", "cost_sheets.organization_id"],
            name="fk_bookings_cost_sheet_id_cost_sheets",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    booking_number: Mapped[int] = mapped_column(BigInteger)
    unit_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    lead_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    opportunity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    cost_sheet_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(String(10), server_default="booked", default="booked")
    booked_on: Mapped[date] = mapped_column(Date)
    sales_executive_id: Mapped[uuid.UUID | None] = _user()
    buyer_name: Mapped[str] = mapped_column(String(200))
    buyer_phone_e164: Mapped[str | None] = mapped_column(String(20))
    buyer_email: Mapped[str | None] = mapped_column(CITEXT)
    base_price: Mapped[Decimal] = _money(False)
    floor_rise_amount: Mapped[Decimal] = _money()
    view_charge_amount: Mapped[Decimal] = _money()
    parking_amount: Mapped[Decimal] = _money()
    other_charges_amount: Mapped[Decimal] = _money()
    discount_amount: Mapped[Decimal] = _money()
    agreement_value: Mapped[Decimal] = mapped_column(
        MONEY, Computed(_TOTAL, persisted=True), nullable=True
    )
    token_amount: Mapped[Decimal] = _money()
    registered_on: Mapped[date | None] = mapped_column(Date)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_by: Mapped[uuid.UUID | None] = _user()
    cancel_reason: Mapped[str | None] = mapped_column(String(300))
    # The booking form's terms (docs/SALES_REQUIREMENTS.md): the GST rate the server applied, the
    # parking entitlement (bays are allotted later through Inventory), and what the buyer agreed to.
    gst_rate: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    parking_type: Mapped[str | None] = mapped_column(String(20))
    parking_slots: Mapped[int | None] = mapped_column(SmallInteger)
    terms_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    terms_accepted_by: Mapped[uuid.UUID | None] = _user()
    form_signed: Mapped[bool] = mapped_column(server_default=text("false"), default=False)
    internal_notes: Mapped[str | None] = mapped_column(String(1000))
    aos_due_on: Mapped[date | None] = mapped_column(Date)
    # The printed form: the basement level of the parking, the sign-offs ({role: {by, name, at}}),
    # the terms the customer accepted (as worded then) and the charge levied on cancellation.
    parking_level: Mapped[str | None] = mapped_column(String(20))
    parking_size: Mapped[str | None] = mapped_column(String(40))  # e.g. "9 x 18 ft", for the AOS
    signatures: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )
    terms_snapshot: Mapped[list[Any] | None] = mapped_column(JSONB(none_as_null=True))
    cancellation_charge: Mapped[Decimal | None] = mapped_column(MONEY)
    workflow_step: Mapped[str] = mapped_column(
        String(40), server_default="temp_reserve", default="temp_reserve"
    )
    booking_approval_status: Mapped[str] = mapped_column(
        String(24), server_default="pending", default="pending"
    )
    approved_by: Mapped[uuid.UUID | None] = _user()
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    aos_registered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    aos_document_number: Mapped[str | None] = mapped_column(String(80))
    sale_deed_registered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sale_deed_number: Mapped[str | None] = mapped_column(String(80))
    handover_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    handover_checklist: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )
    created_by: Mapped[uuid.UUID | None] = _user()
    version: Mapped[int] = mapped_column(Integer, server_default="1", default=1)


class BookingDraft(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A person's unfinished booking form for a project: one per person and project. The unit it
    names is held for that person while the draft lives. PAN and Aadhaar are never stored here."""

    __tablename__ = "booking_drafts"
    __table_args__ = (
        CheckConstraint("octet_length(payload::text) <= 20000", name="payload_size"),
        UniqueConstraint("project_id", "user_id", name="uq_booking_drafts_project_id_user_id"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_booking_drafts_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["lead_id", "project_id", "organization_id"],
            ["leads.id", "leads.project_id", "leads.organization_id"],
            ondelete="CASCADE",
            name="fk_booking_drafts_lead_id_leads",
        ),
        ForeignKeyConstraint(
            ["unit_id", "project_id", "organization_id"],
            ["units.id", "units.project_id", "units.organization_id"],
            ondelete="CASCADE",
            name="fk_booking_drafts_unit_id_units",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    lead_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    unit_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))


class ChargeLine(UUIDPrimaryKeyMixin, Base):
    """A named charge behind ``other_charges_amount``. Belongs to a cost sheet or a booking."""

    __tablename__ = "charge_lines"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount"),
        CheckConstraint("num_nonnulls(cost_sheet_id, booking_id) = 1", name="one_parent"),
        Index(
            "ix_charge_lines_cost_sheet",
            "cost_sheet_id",
            postgresql_where=text("cost_sheet_id IS NOT NULL"),
        ),
        Index(
            "ix_charge_lines_booking",
            "booking_id",
            postgresql_where=text("booking_id IS NOT NULL"),
        ),
        ForeignKeyConstraint(
            ["cost_sheet_id", "organization_id"],
            ["cost_sheets.id", "cost_sheets.organization_id"],
            ondelete="CASCADE",
            name="fk_charge_lines_cost_sheet_id_cost_sheets",
        ),
        ForeignKeyConstraint(
            ["booking_id", "organization_id"],
            ["bookings.id", "bookings.organization_id"],
            ondelete="RESTRICT",
            name="fk_charge_lines_booking_id_bookings",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    cost_sheet_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    booking_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(100))
    amount: Mapped[Decimal] = mapped_column(MONEY)
    sort_order: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)


class BookingEvent(UUIDPrimaryKeyMixin, Base):
    """Append-only record of what happened to a booking (a trigger refuses update and delete)."""

    __tablename__ = "booking_events"
    __table_args__ = (
        CheckConstraint(f"event IN ({_sql(BOOKING_EVENTS)})", name="event"),
        CheckConstraint("octet_length(detail::text) <= 4096", name="detail_size"),
        Index("ix_booking_events_booking", "booking_id", text("created_at DESC")),
        ForeignKeyConstraint(
            ["booking_id", "organization_id"],
            ["bookings.id", "bookings.organization_id"],
            ondelete="RESTRICT",
            name="fk_booking_events_booking_id_bookings",
        ),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    booking_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    event: Mapped[str] = mapped_column(String(20))
    actor_id: Mapped[uuid.UUID | None] = _user()
    actor_label: Mapped[str] = mapped_column(String(150))
    detail: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )


class SalesTarget(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """How many flats a tower is to sell in a month (the first day of the month), and the
    average price per sq ft aimed for. Units not sold are added to the next month's target."""

    __tablename__ = "sales_targets"
    __table_args__ = (
        UniqueConstraint("tower_id", "month", name="uq_sales_targets_tower_id_month"),
        CheckConstraint("extract(day FROM month) = 1", name="month"),
        CheckConstraint("target_units >= 0", name="target_units"),
        CheckConstraint("avg_price >= 0", name="avg_price"),
        ForeignKeyConstraint(
            ["project_id", "organization_id"],
            ["projects.id", "projects.organization_id"],
            ondelete="CASCADE",
            name="fk_sales_targets_project_id_projects",
        ),
        ForeignKeyConstraint(
            ["tower_id", "organization_id"],
            ["towers.id", "towers.organization_id"],
            ondelete="CASCADE",
            name="fk_sales_targets_tower_id_towers",
        ),
        # Rows published by an active sales plan belong to it; the legacy PUT leaves them alone.
        ForeignKeyConstraint(
            ["plan_id", "organization_id"],
            ["sales_plans.id", "sales_plans.organization_id"],
            ondelete="RESTRICT",
            name="fk_sales_targets_plan_id_sales_plans",
        ),
        Index("ix_sales_targets_project_month", "project_id", "month"),
    )

    organization_id: Mapped[uuid.UUID] = _org()
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    tower_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    month: Mapped[date] = mapped_column(Date)
    target_units: Mapped[int] = mapped_column(SmallInteger)
    avg_price: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    plan_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    updated_by: Mapped[uuid.UUID | None] = _user()
