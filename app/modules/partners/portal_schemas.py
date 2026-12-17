"""Response models of the partner portal. Everything here is about the signed-in partner only.

The phone number of a lead is masked to its last four digits, and the PAN and bank account to
their last four characters: the portal shows a partner their own business, not a customer list.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.modules.partners.schemas import BankOut, PartnerStatus


class PortalProject(BaseModel):
    project_id: uuid.UUID
    project_name: str
    is_active: bool
    rate_percent: Decimal | None


class PortalMe(BaseModel):
    id: uuid.UUID
    partner_code: str
    name: str
    company_name: str | None
    email: str | None
    phone_e164: str | None
    status: PartnerStatus
    pan_last4: str | None
    bank: BankOut | None
    projects: list[PortalProject]


class PortalCommissionTotal(BaseModel):
    status: str
    count: int
    net_payable: Decimal


class PortalSummary(BaseModel):
    leads: int
    site_visit_leads: int
    booked_leads: int
    bookings: int
    booking_value: Decimal
    # Commission by status (accrued, approved, paid), and the two numbers a partner asks first.
    commission: list[PortalCommissionTotal]
    paid_net: Decimal
    outstanding_net: Decimal


class PortalLeadRow(BaseModel):
    id: uuid.UUID
    lead_number: int
    name: str
    phone_masked: str | None
    project_id: uuid.UUID
    project_name: str | None
    # What a partner is told, not the company's internal pipeline stage.
    stage: Literal["Submitted", "Visited", "Booked", "Rejected"]
    site_visit_count: int
    booked: bool
    created_at: datetime


class PortalLeadPage(BaseModel):
    items: list[PortalLeadRow]
    total: int
    limit: int
    offset: int


class PortalCommissionRow(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    project_name: str | None
    booking_id: uuid.UUID | None
    booking_number: int | None
    buyer_name: str | None
    unit_number: str | None
    gross_amount: Decimal
    gst_amount: Decimal
    tds_amount: Decimal
    net_payable: Decimal
    status: str
    paid_at: datetime | None
    created_at: datetime


class PortalCommissionPage(BaseModel):
    items: list[PortalCommissionRow]
    total: int
    limit: int
    offset: int


class PortalLink(BaseModel):
    """Staff link a partner to the login that uses the portal, or clear it with ``null``."""

    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID | None = Field(description="The person's id from the Users list.")


class PortalLeadCreate(BaseModel):
    """A partner registers a customer in a project they are empanelled for."""

    model_config = ConfigDict(extra="forbid")

    project_id: uuid.UUID
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    phone: Annotated[str, StringConstraints(strip_whitespace=True, min_length=7, max_length=20)]
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None


class PortalLeadCreated(BaseModel):
    lead_number: str


class PortalUnitAvailability(BaseModel):
    unit_type: str
    available: int
    released: int


class PortalProjectAvailability(BaseModel):
    project_id: uuid.UUID
    project_name: str
    available: int
    released: int
    unit_types: list[PortalUnitAvailability]
