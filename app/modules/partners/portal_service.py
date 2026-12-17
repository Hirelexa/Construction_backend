"""The partner portal: one partner reading their own business.

The partner is found from the signed-in person (``partners.portal_user_id``) and from nothing the
browser sends, so there is no id to change and no way to read another partner. A login that is not
linked to a partner reads nothing.
"""

import csv
import io
import uuid
from collections.abc import Iterator, Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, ForbiddenError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.leads.interface import register_partner_lead
from app.modules.partners.models import Partner
from app.modules.partners.portal_schemas import (
    PortalCommissionPage,
    PortalCommissionRow,
    PortalCommissionTotal,
    PortalLeadCreate,
    PortalLeadCreated,
    PortalLeadPage,
    PortalLeadRow,
    PortalMe,
    PortalProject,
    PortalProjectAvailability,
    PortalSummary,
    PortalUnitAvailability,
)
from app.modules.partners.repository import PartnersRepository
from app.modules.partners.schemas import BankOut
from app.modules.partners.service import CATEGORY, _safe_cell

# Commission statuses (accrued, then approved, then paid): what is still owed is everything else.
PAID = "paid"
OWED = ("accrued", "approved")


# A statement is the partner's own rows, newest first, and never more than this many.
STATEMENT_LIMIT = 5000
STATEMENT_COLUMNS = (
    "Date", "Project", "Booking", "Unit", "Buyer", "Gross", "GST", "TDS", "Net payable",
    "Status", "Paid on",
)  # fmt: skip
REJECTED = ("Junk/Invalid", "Lost")


def stage_of(status: str, visits: int, booked: bool) -> str:
    """What a partner sees of a lead: where it stands, not the company's internal stages."""
    if booked:
        return "Booked"
    if status in REJECTED:
        return "Rejected"
    return "Visited" if visits > 0 else "Submitted"


def mask_phone(phone: str | None) -> str | None:
    """Only the last four digits: a partner knows who they brought, the portal need not list it."""
    if not phone:
        return None
    return f"••••••{phone[-4:]}"


class PartnerPortalService:
    def __init__(self, session: AsyncSession, *, default_region: str) -> None:
        self.session = session
        self.repo = PartnersRepository(session)
        self.region = default_region

    async def partner(self, ctx: AuthContext) -> Partner:
        partner = await self.repo.partner_of_user(ctx.organization.id, ctx.user.id)
        if partner is None:
            raise ForbiddenError(
                "This login is not linked to a partner yet. Ask the company to link it."
            )
        return partner

    async def me(self, ctx: AuthContext) -> PortalMe:
        p = await self.partner(ctx)
        bank = None
        if p.bank_account_last4 is not None and p.bank_ifsc and p.bank_account_holder:
            bank = BankOut(
                bank_name=p.bank_name,
                account_holder=p.bank_account_holder,
                account_last4=p.bank_account_last4,
                ifsc=p.bank_ifsc,
            )
        projects = [
            PortalProject(
                project_id=r.project_id,
                project_name=r.project_name,
                is_active=r.is_active,
                rate_percent=r.rate_percent,
            )
            for r in await self.repo.portal_projects(ctx.organization.id, p.id)
        ]
        return PortalMe(
            id=p.id,
            partner_code=p.partner_code,
            name=p.name,
            company_name=p.company_name,
            email=p.email,
            phone_e164=p.phone_e164,
            status=p.status,
            pan_last4=p.pan_last4,
            bank=bank,
            projects=projects,
        )

    async def summary(self, ctx: AuthContext) -> PortalSummary:
        org = ctx.organization.id
        p = await self.partner(ctx)
        found, _ = await self.repo.analytics(
            org, q=None, project_id=None, limit=1, offset=0, partner_id=p.id
        )
        row = found[0] if found else None
        totals = [
            PortalCommissionTotal(status=r.status, count=r.n, net_payable=Decimal(r.net))
            for r in await self.repo.portal_commission_totals(org, p.id)
        ]
        paid = sum((t.net_payable for t in totals if t.status == PAID), Decimal(0))
        owed = sum((t.net_payable for t in totals if t.status in OWED), Decimal(0))
        return PortalSummary(
            leads=row.leads if row else 0,
            site_visit_leads=row.site_visit_leads if row else 0,
            booked_leads=row.booked_leads if row else 0,
            bookings=row.bookings if row else 0,
            booking_value=Decimal(row.booking_value).quantize(Decimal("0.01"))
            if row
            else Decimal("0.00"),
            commission=totals,
            paid_net=paid,
            outstanding_net=owed,
        )

    async def leads(self, ctx: AuthContext, *, limit: int, offset: int) -> PortalLeadPage:
        p = await self.partner(ctx)
        rows, total = await self.repo.portal_leads(
            ctx.organization.id, p.id, limit=limit, offset=offset
        )
        return PortalLeadPage(
            items=[
                PortalLeadRow(
                    id=r.id,
                    lead_number=r.lead_number,
                    name=f"{r.first_name or ''} {r.last_name or ''}".strip(),
                    phone_masked=mask_phone(r.phone_e164),
                    project_id=r.project_id,
                    project_name=r.project_name,
                    stage=stage_of(r.status, r.site_visit_count, r.booked),
                    site_visit_count=r.site_visit_count,
                    booked=r.booked,
                    created_at=r.created_at,
                )
                for r in rows
            ],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def commissions(
        self, ctx: AuthContext, *, limit: int, offset: int
    ) -> PortalCommissionPage:
        p = await self.partner(ctx)
        rows, total = await self.repo.portal_commissions(
            ctx.organization.id, p.id, limit=limit, offset=offset
        )
        return PortalCommissionPage(
            items=[
                PortalCommissionRow(
                    id=r.id,
                    project_id=r.project_id,
                    project_name=r.project_name,
                    booking_id=r.booking_id,
                    booking_number=r.booking_number,
                    buyer_name=r.buyer_name,
                    unit_number=r.unit_number,
                    gross_amount=r.gross_amount,
                    gst_amount=r.gst_amount,
                    tds_amount=r.tds_amount,
                    net_payable=r.net_payable,
                    status=r.status,
                    paid_at=r.paid_at,
                    created_at=r.created_at,
                )
                for r in rows
            ],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def register_lead(
        self, ctx: AuthContext, client: ClientInfo, data: PortalLeadCreate
    ) -> PortalLeadCreated:
        """The partner registers a customer. The partner is the signed-in one, never a field."""
        org = ctx.organization.id
        p = await self.partner(ctx)
        if p.status != "active":
            raise ForbiddenError(
                "Your partner account is not active, so you cannot register leads."
            )
        open_projects = {
            project for project, _rule, active in await self.repo.empanelments(org, p.id) if active
        }
        if data.project_id not in open_projects:
            raise UnprocessableError("You are not empanelled for that project.")
        first, _, last = data.name.partition(" ")
        result = await register_partner_lead(
            self.session,
            organization_id=org,
            project_id=data.project_id,
            partner_id=p.id,
            partner_label=f"Partner {p.partner_code}",
            actor_id=ctx.user.id,
            first_name=first[:50],
            last_name=last.strip()[:50],
            phone=data.phone,
            email=None,
            note=data.note,
            default_region=self.region,
        )
        if result.lead_number is None:
            await self.session.rollback()
            raise ConflictError("This customer is already registered in that project.")
        await record_audit(
            self.session,
            ctx,
            client,
            category=CATEGORY,
            action="Partner registered a lead",
            detail=f"{result.lead_number} by {p.partner_code}",
        )
        await self.session.commit()
        return PortalLeadCreated(lead_number=result.lead_number)

    async def projects(self, ctx: AuthContext) -> list[PortalProjectAvailability]:
        """The projects the partner is empanelled for and how many units are open to book."""
        org = ctx.organization.id
        p = await self.partner(ctx)
        active = [r for r in await self.repo.portal_projects(org, p.id) if r.is_active]
        by_project: dict[uuid.UUID, list[PortalUnitAvailability]] = {
            r.project_id: [] for r in active
        }
        for r in await self.repo.portal_availability(org, list(by_project)):
            by_project[r.project_id].append(
                PortalUnitAvailability(
                    unit_type=r.unit_type, available=r.available, released=r.released
                )
            )
        return [
            PortalProjectAvailability(
                project_id=r.project_id,
                project_name=r.project_name,
                available=sum(t.available for t in by_project[r.project_id]),
                released=sum(t.released for t in by_project[r.project_id]),
                unit_types=by_project[r.project_id],
            )
            for r in active
        ]

    async def statement(self, ctx: AuthContext, client: ClientInfo) -> Sequence[Row[Any]]:
        """The partner's commission rows for a download, audited like every download."""
        p = await self.partner(ctx)
        rows, _ = await self.repo.portal_commissions(
            ctx.organization.id, p.id, limit=STATEMENT_LIMIT, offset=0
        )
        await record_audit(
            self.session,
            ctx,
            client,
            category=CATEGORY,
            action="Partner downloaded a commission statement",
            detail=f"{p.partner_code}, {len(rows)} rows",
        )
        await self.session.commit()
        return rows


def statement_chunks(rows: Sequence[Row[Any]], batch: int = 500) -> Iterator[str]:
    """The statement as CSV, a batch of rows at a time. Cells are made safe for spreadsheets."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(STATEMENT_COLUMNS)
    for start in range(0, len(rows), batch):
        for r in rows[start : start + batch]:
            writer.writerow(
                [
                    r.created_at.date().isoformat(),
                    _safe_cell(r.project_name),
                    "" if r.booking_number is None else r.booking_number,
                    _safe_cell(r.unit_number),
                    _safe_cell(r.buyer_name),
                    r.gross_amount,
                    r.gst_amount,
                    r.tds_amount,
                    r.net_payable,
                    r.status,
                    r.paid_at.date().isoformat() if r.paid_at else "",
                ]
            )
        yield buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)
    if buffer.tell():
        yield buffer.getvalue()
