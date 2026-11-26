"""Request and response models for the marketing API.

Money is ``Decimal`` and serialises as a JSON string, so JavaScript never rounds it. Ratios and
costs are ``null`` when the denominator is zero (never 0, never infinity). Inputs forbid unknown
fields, so ``origin`` or ``voided_at`` cannot be sent by a client.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, ClassVar, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Origin = Literal["manual", "invoice", "synced"]
GroupBy = Literal["source", "campaign", "month", "week"]
Campaign = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]
Spend = Annotated[Decimal, Field(gt=0, le=Decimal("1000000000"), max_digits=12, decimal_places=2)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- spend ------------------------------------------------------------------------------------


class SpendCreate(Strict):
    source_id: uuid.UUID
    spend_date: date
    amount: Spend
    campaign: Campaign | None = None
    note: Note | None = None


class SpendUpdate(Strict):
    """Only the campaign and the note can change. ``version`` is the one the client read."""

    nullable_fields: ClassVar[frozenset[str]] = frozenset({"campaign", "note"})
    version: Annotated[int, Field(ge=1)]
    campaign: Campaign | None = None
    note: Note | None = None

    @model_validator(mode="after")
    def _needs_a_change(self) -> Self:
        if not (self.model_fields_set - {"version"}):
            raise ValueError("Provide the campaign or the note to change")
        return self


class SpendVoid(Strict):
    reason: Reason


class AttachmentOut(BaseModel):
    id: uuid.UUID
    file_name: str
    content_type: str
    size_bytes: int
    created_at: datetime


class MarketingAssetOut(BaseModel):
    id: uuid.UUID
    source_id: uuid.UUID | None
    file_name: str
    content_type: str
    size_bytes: int
    created_at: datetime


class MarketingAssetPage(BaseModel):
    items: list[MarketingAssetOut]
    total: int


class SpendOut(BaseModel):
    id: uuid.UUID
    source_id: uuid.UUID
    source_name: str
    spend_date: date
    campaign: str | None
    amount: Decimal
    origin: Origin
    note: str | None
    created_by_label: str
    created_at: datetime
    voided_at: datetime | None
    void_reason: str | None
    version: int
    attachment_count: int


class SpendDetail(SpendOut):
    attachments: list[AttachmentOut]


class SpendPage(BaseModel):
    items: list[SpendOut]
    next_cursor: str | None
    # Of the filtered entries, the ones that are not voided: what the screen's total shows.
    total_amount: Decimal
    entry_count: int


# --- the summary ------------------------------------------------------------------------------


class Metrics(BaseModel):
    leads: int
    junk_leads: int
    qualified_leads: int
    site_visit_leads: int
    converted_leads: int
    booked_leads: int
    spend: Decimal
    cost_per_lead: Decimal | None
    cost_per_qualified_lead: Decimal | None
    cost_per_site_visit: Decimal | None
    cost_per_booking: Decimal | None
    visit_rate: Decimal | None
    # What the live (not cancelled) bookings made by these leads are worth, and the return on the
    # spend: (booking_value - spend) / spend. Null while nothing was spent: no ratio, not zero.
    booking_value: Decimal
    roi: Decimal | None


class ChannelRow(Metrics):
    """One row of the summary: a channel, a campaign, a month or a week, by ``group_by``."""

    key: str | None  # null: leads with no source (or no campaign)
    label: str
    kind: str | None = None  # source rows only
    state: str | None = None  # "Connected", "Built in", "Manual", "Not connected"
    is_active: bool | None = None
    low_volume: bool
    no_leads_yet: bool  # spend with no leads: the finding that matters most


class Funnel(BaseModel):
    leads: int
    site_visits: int
    bookings: int
    spend: Decimal


class SummaryOut(BaseModel):
    date_from: date
    date_to: date  # exclusive
    group_by: GroupBy
    timezone: str
    low_volume_threshold: int
    rows: list[ChannelRow]
    total: Metrics
    funnel: Funnel
    ranking: list[str]  # keys of the rows with spend, cheapest booking first
    best: str | None
    worst: str | None
    previous_from: date | None = None
    previous_to: date | None = None
    previous: Metrics | None = None
