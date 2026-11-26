"""Response models for the analytics API. Read only: the only inputs are query parameters.

Money is ``Decimal`` and serialises as a JSON string, so JavaScript never rounds it. Ratios are
``Decimal`` shares from 0 to 1 (4 places) and durations are hours (2 places). A number whose
denominator is zero is ``null``, never 0 and never infinity. Every definition is in
docs/ANALYTICS.md.
"""

import uuid
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel

Attribution = Literal["first", "last", "linear"]
# A count: whole leads, or (linear attribution) the leads' shares, 2 places.
Count = int | float
GroupBy = Literal["source", "campaign"]
Interval = Literal["week", "month"]
CampaignKind = Literal["engagement", "acquisition"]
# Where a campaign's people come from: its fixed members (a started engagement campaign), nobody
# yet (an engagement campaign that has not started), or the leads carrying its campaign name.
PeopleBasis = Literal["members", "not_started", "tracking_name", "no_tracking_name"]
SpendBasis = Literal["recorded", "tracked"]


class Funnel(BaseModel):
    """The lead funnel of a set of leads, their spend and what each step costs. ``revenue`` is
    the agreement value of their live bookings; ``roas`` is revenue / spend."""

    leads: Count
    contacted: Count
    qualified: Count
    site_visits: Count
    opportunities: Count
    bookings: Count
    spend: Decimal
    cost_per_lead: Decimal | None
    cost_per_qualified_lead: Decimal | None
    cost_per_booking: Decimal | None
    lead_to_booking_rate: Decimal | None
    revenue: Decimal = Decimal(0)
    roas: Decimal | None = None
    contact_rate: Decimal | None = None  # contacted / leads
    qualification_rate: Decimal | None = None  # qualified / leads


class FirstResponse(BaseModel):
    """How fast a person answered the leads: from a lead's creation to its first answer."""

    responded: int  # leads with an answer so far
    median_hours: Decimal | None
    average_hours: Decimal | None
    within_hour: int
    within_hour_rate: Decimal | None  # of all the leads, answered within 1 hour


class Visits(BaseModel):
    """The site visits of the period's leads (any but cancelled) and how many were no-shows."""

    planned: int
    no_shows: int
    no_show_rate: Decimal | None


class Totals(Funnel):
    first_response: FirstResponse
    visits: Visits | None = None


class OverviewOut(BaseModel):
    date_from: date
    date_to: date  # exclusive
    timezone: str
    current: Totals
    previous_from: date
    previous_to: date  # exclusive: the current period's first day
    previous: Totals


class SourceRow(Funnel):
    key: str | None  # the source id or the normalised campaign name; null: "Other / not set"
    label: str


class SourcesOut(BaseModel):
    date_from: date
    date_to: date  # exclusive
    timezone: str
    attribution: Attribution
    group_by: GroupBy
    rows: list[SourceRow]
    total: Funnel
    folded: int  # groups past the row limit, added into the "Other / not set" row


class TrendPoint(BaseModel):
    start: date  # the bucket's first day, or the period's first day for a partial bucket
    end: date  # exclusive, cut at the period's end
    leads: int
    qualified: int
    site_visits: int
    bookings: int
    spend: Decimal


class TrendOut(BaseModel):
    date_from: date
    date_to: date  # exclusive
    timezone: str
    interval: Interval
    points: list[TrendPoint]


class CampaignRow(BaseModel):
    id: uuid.UUID
    name: str
    kind: CampaignKind
    status: str
    people_basis: PeopleBasis
    people: int
    qualified: int
    site_visits: int
    converted: int
    booked: int
    spend: Decimal | None
    spend_basis: SpendBasis | None
    cost_per_qualified_lead: Decimal | None
    cost_per_booking: Decimal | None
    revenue: Decimal = Decimal(0)
    roas: Decimal | None = None
    # Messages: sent and delivered from the app, or the numbers recorded by hand when larger
    # (a campaign run in outside tools); responded is recorded by hand.
    sent: int = 0
    delivered: int = 0
    responded: int | None = None
    response_rate: Decimal | None = None  # responded / delivered (or sent)
