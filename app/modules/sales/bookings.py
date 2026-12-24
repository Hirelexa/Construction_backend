"""Bookings. Commits happen here, once per use case.

Creating a booking is one transaction in which everything happens or nothing does: the unit moves
to booked through the inventory interface, any hold is released as converted, the number is taken
from an atomic counter, the price is copied from the unit (or a cost sheet), parking is allotted,
the buyer is copied from the lead, the opportunity moves to won and the lead is rated Booked, and
the ``created`` event and the audit entry are written. A retry with the same Idempotency-Key
returns the first booking. Even without the key the database refuses a second live booking for a
unit (a partial unique index), so the worst case is a 409.

Cancellation is one function in one transaction (``_cancel``), so everything a booking touched is
put back together. A registered booking cannot be cancelled here.
"""

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.automations.outbox import emit_domain_event
from app.modules.finance.interface import record_booking_receipt
from app.modules.inventory.booking import (
    allot_package,
    allot_parking,
    book_unit,
    check_package,
    parking_package,
    parking_quote,
    register_unit,
    release_unit,
    unit_price,
)
from app.modules.leads.interface import set_rating
from app.modules.notifications.interface import notify
from app.modules.owners.interface import ApplicantData, save_applicants, save_deposits
from app.modules.planhub.support import project_today
from app.modules.projects.interface import booking_terms_settings
from app.modules.sales.base import SalesBase
from app.modules.sales.models import Booking, ChargeLine
from app.modules.sales.pricing import Price, build_price, money
from app.modules.sales.repository import BookingFilters, decode_cursor, number
from app.modules.sales.schemas import (
    BookingActionRequest,
    BookingCreate,
    BookingDetail,
    BookingEventOut,
    BookingPage,
    BookingTermsOut,
    ChargeLineIn,
    ChargeLineOut,
    StatRow,
    StatsOut,
)
from app.modules.sales.service import booking_row
from app.modules.sales.terms import (
    AOS_DUE_DAYS,
    AOS_SHARE_PERCENT,
    DEFAULT_CANCELLATION_CHARGE,
    default_terms,
)

EVENT_LIMIT = 100
_CONSTRAINTS = {
    "uq_bookings_one_live_per_unit": "This unit already has a live booking.",
    "ck_bookings_token_within_value": "The token amount cannot be more than the agreement value.",
    "ck_bookings_agreement_positive": "The agreement value must be more than zero.",
    "fk_bookings_lead_id_leads": "The lead is not in this project.",
    "fk_bookings_unit_id_units": "The unit is not in this project.",
}


def _conflict(exc: IntegrityError) -> Exception:
    text = str(exc.orig)
    for name, message in _CONSTRAINTS.items():
        if name in text:
            return ConflictError(message) if name.startswith("uq_") else UnprocessableError(message)
    raise exc


def _event(
    org: uuid.UUID,
    booking_id: uuid.UUID,
    event: str,
    ctx: AuthContext,
    detail: dict[str, Any],
) -> dict[str, Any]:
    return {
        "id": uuid.uuid4(),
        "organization_id": org,
        "booking_id": booking_id,
        "event": event,
        "actor_id": ctx.user.id,
        "actor_label": ctx.user.name,
        "detail": detail,
    }


def _money_detail(**values: Decimal | None) -> dict[str, Any]:
    return {k: (None if v is None else f"{v:.2f}") for k, v in values.items()}


def _fingerprint(data: BookingCreate) -> dict[str, Any]:
    """What identifies a request for its Idempotency-Key. A PAN is reduced to "given or not": it is
    never written to the key table, not even as a hash."""
    body = data.model_dump(mode="json")
    for applicant in body.get("applicants", []):
        applicant["pan"] = bool(applicant.get("pan"))
    return body


def _receipt_key(booking_key: str) -> str:
    """The receipt's own idempotency key, derived from the booking's (safe characters only)."""
    return "bk-" + hashlib.sha256(booking_key.encode()).hexdigest()[:40]


_BAY_TYPES = {"side_by_side": "side by side", "back_to_back": "back to back"}


@dataclass(frozen=True)
class _Entitlement:
    """The parking sold with the flat, as the booking keeps it."""

    type: str
    level: str | None
    size: str | None
    slots: int
    amount: Decimal


def _parking_line(parking: _Entitlement) -> ChargeLineIn:
    plural = "s" if parking.slots != 1 else ""
    where = f"{parking.level.replace('+', ' + ')}, " if parking.level else ""
    if parking.type == "package":
        return ChargeLineIn(
            name=f"Car parking ({where}{parking.slots} slot{plural})", amount=parking.amount
        )
    kind = _BAY_TYPES.get(parking.type, parking.type)
    return ChargeLineIn(
        name=f"Car parking ({where}{kind}, {parking.slots} slot{plural})", amount=parking.amount
    )


def _signature(ctx: AuthContext, at: datetime) -> dict[str, str]:
    """Who ticked a signature box, and when."""
    return {"by": str(ctx.user.id), "name": ctx.user.name, "at": at.isoformat()}


class BookingService(SalesBase):
    def __init__(self, session: AsyncSession, settings: Settings | None = None) -> None:
        super().__init__(session)
        self.settings = settings

    # --- reads ---------------------------------------------------------------------------------

    async def list_bookings(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        filters: BookingFilters,
        *,
        limit: int,
        cursor: str | None,
    ) -> BookingPage:
        org = await self._project(ctx, project_id)
        if cursor:
            decode_cursor(cursor)
        rows, next_cursor = await self.repo.list_bookings(
            org, project_id, filters, self.viewer(ctx), limit=limit, cursor=cursor
        )
        return BookingPage(items=[booking_row(r) for r in rows], next_cursor=next_cursor)

    async def stats(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        filters: BookingFilters,
        group_by: str,
    ) -> StatsOut:
        org = await self._project(ctx, project_id)
        rows = await self.repo.booking_stats(org, project_id, filters, self.viewer(ctx), group_by)
        return StatsOut(
            group_by=group_by,
            total=sum(r[2] for r in rows),
            total_value=sum((r[3] for r in rows), Decimal(0)),
            rows=[StatRow(key=k, label=lab, count=c, total_value=v) for k, lab, c, v in rows],
        )

    async def detail(
        self, ctx: AuthContext, project_id: uuid.UUID, booking_id: uuid.UUID
    ) -> BookingDetail:
        org = await self._project(ctx, project_id)
        row = await self.repo.booking_row(org, project_id, booking_id, self.viewer(ctx))
        if row is None:
            raise NotFoundError("Booking not found.")
        booking = await self.repo.lock_booking(org, project_id, booking_id, self.viewer(ctx))
        assert booking is not None  # noqa: S101 - seen a moment ago
        lead = await self.repo.lead_number(org, booking.lead_id)
        lines = await self.repo.charge_lines(org, booking_id=booking_id)
        events = await self.repo.events(org, booking_id, EVENT_LIMIT)
        return BookingDetail(
            **booking_row(row).model_dump(),
            version=booking.version,
            project_id=booking.project_id,
            opportunity_id=booking.opportunity_id,
            cost_sheet_id=booking.cost_sheet_id,
            lead_number=lead or "",
            # The buyer's contact is returned only to someone who can view the booking.
            buyer_phone=booking.buyer_phone_e164,
            buyer_email=booking.buyer_email,
            base_price=booking.base_price,
            floor_rise_amount=booking.floor_rise_amount,
            view_charge_amount=booking.view_charge_amount,
            parking_amount=booking.parking_amount,
            other_charges_amount=booking.other_charges_amount,
            discount_amount=booking.discount_amount,
            charge_lines=[ChargeLineOut(name=ln.name, amount=ln.amount) for ln in lines],
            cancelled_at=booking.cancelled_at,
            cancel_reason=booking.cancel_reason,
            gst_rate=booking.gst_rate,
            parking_type=booking.parking_type,
            parking_slots=booking.parking_slots,
            terms_accepted_at=booking.terms_accepted_at,
            form_signed=booking.form_signed,
            internal_notes=booking.internal_notes,
            aos_due_on=booking.aos_due_on,
            parking_level=booking.parking_level,
            parking_size=booking.parking_size,
            signatures=booking.signatures or {},
            terms_snapshot=booking.terms_snapshot,
            cancellation_charge=booking.cancellation_charge,
            events=[
                BookingEventOut(
                    event=e.event,
                    actor_label=e.actor_label,
                    detail=e.detail,
                    created_at=e.created_at,
                )
                for e in events
            ],
        )

    async def booking_terms(self, ctx: AuthContext, project_id: uuid.UUID) -> BookingTermsOut:
        """The terms the booking form shows: the project's own, or the default terms."""
        org = await self._project(ctx, project_id)
        found = await booking_terms_settings(self.session, org, project_id)
        if found is None:  # pragma: no cover - the project was found a moment ago
            raise NotFoundError("Project not found.")
        charge = found.cancellation_charge
        if charge is None:
            charge = DEFAULT_CANCELLATION_CHARGE
        return BookingTermsOut(
            terms=found.terms or default_terms(ctx.organization.name, charge),
            custom=found.terms is not None,
            aos_days=AOS_DUE_DAYS,
            aos_share_percent=AOS_SHARE_PERCENT,
            cancellation_charge=charge,
        )

    # --- create --------------------------------------------------------------------------------

    async def create(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        data: BookingCreate,
        idempotency_key: str,
    ) -> tuple[int, BookingDetail]:
        org = await self._project(ctx, project_id)
        self._check_sections(ctx, data)
        key = self.repo.scoped_key("sales:booking", org, idempotency_key)
        fresh, stored = await self.repo.claim_key(key, self.repo.request_hash(_fingerprint(data)))
        if not fresh:
            if stored and stored.get("reused"):
                raise ConflictError("This Idempotency-Key was used with a different request.")
            return 200, await self.detail(ctx, project_id, uuid.UUID(str((stored or {})["id"])))

        lead = await self._lead(ctx, project_id, data.lead_id)
        executive = data.sales_executive_id or ctx.user.id
        if executive != ctx.user.id:
            if "sales:manage_bookings" not in ctx.permissions:
                raise ForbiddenError("Choosing the sales executive is a manager action.")
            if executive not in await self.repo.active_user_ids(org, [executive]):
                raise UnprocessableError("The sales executive is not an active user.")

        sheet = None
        sheet_lines: list[ChargeLine] = []
        if data.cost_sheet_id is not None:
            sheet = await self.repo.get_sheet(org, project_id, data.cost_sheet_id)
            if sheet is None or sheet.unit_id != data.unit_id or sheet.lead_id != data.lead_id:
                raise UnprocessableError("The cost sheet is not for this unit and lead.")
            sheet_lines = await self.repo.charge_lines(org, cost_sheet_id=sheet.id)

        opportunity = await self.repo.opportunity_of_lead(org, data.lead_id)
        if opportunity is not None and opportunity.outcome == "lost":
            raise ConflictError("The opportunity is lost. Reopen it before booking.")
        lines: list[ChargeLineIn] = list(data.charge_lines) or [
            ChargeLineIn(name=ln.name, amount=ln.amount) for ln in sheet_lines
        ]
        discount = (
            data.discount_amount
            if "discount_amount" in data.model_fields_set or sheet is None
            else sheet.discount_amount
        )

        # Refuse a bad request before anything is written: check the unit, the bays and the price
        # as they are now. The price that is stored is worked out again from the booked unit.
        preview = await unit_price(self.session, org, project_id, data.unit_id)
        if preview is None:
            raise NotFoundError("Unit not found.")
        if preview.status in ("booked", "registered"):
            raise ConflictError("The unit is not available for booking.")
        parking: _Entitlement | None = None
        if data.cost is not None and data.cost.parking is not None:
            given = data.cost.parking
            parking = _Entitlement(given.type, given.level, given.size, given.slots, given.amount)
        elif data.cost is not None and data.cost.parking_option_id is not None:
            package = await parking_package(
                self.session, org, project_id, data.cost.parking_option_id
            )
            if package is None:
                raise UnprocessableError("That parking package is not priced in this project.")
            parking = _Entitlement("package", package.code, None, package.cars, package.price)
            await check_package(self.session, org, project_id, data.unit_id, package.code)
        if parking is not None and data.parking_slot_ids:
            raise UnprocessableError("Choose parking bays or a parking amount, not both.")
        quote = await parking_quote(self.session, org, project_id, data.parking_slot_ids)

        if preview.additional_price_amount > 0:
            lines = [
                *lines,
                ChargeLineIn(
                    name=preview.additional_price_reason or "Additional price",
                    amount=preview.additional_price_amount,
                ),
            ]
        # The booking form's cost sheet: the server works out what the screen shows.
        form = data.cost
        gst_rate = form.gst_rate if form is not None else None
        if form is not None and form.unit_cost is not None:
            if sheet is not None or "discount_amount" in data.model_fields_set:
                raise UnprocessableError("Give the unit cost or a discount, not both.")
            listed = (
                preview.base_price
                + preview.floor_rise_amount
                + preview.view_charge_amount
                + preview.additional_price_amount
            )
            if form.unit_cost > listed:
                raise UnprocessableError(
                    f"The unit cost cannot be more than the unit's listed price ({listed:,.2f})."
                )
            discount = listed - form.unit_cost
        if parking is not None:
            lines = [*lines, _parking_line(parking)]
        token = data.token_amount
        if data.payment is not None:
            if data.token_amount > 0 and data.token_amount != data.payment.amount:
                raise UnprocessableError("The token amount and the payment amount must match.")
            token = data.payment.amount

        def price_from(source: Any, parking_amount: Decimal) -> tuple[Price, list[ChargeLineIn]]:
            def build(extra: list[ChargeLineIn]) -> Price:
                return build_price(
                    base_price=source.base_price,
                    floor_rise_amount=source.floor_rise_amount,
                    view_charge_amount=source.view_charge_amount,
                    parking_amount=parking_amount,
                    charge_amounts=[ln.amount for ln in [*lines, *extra]],
                    discount_amount=discount,
                )

            price = build([])
            all_lines = list(lines)
            if gst_rate:
                gst = money(price.total * gst_rate / 100)
                if gst > 0:
                    all_lines.append(
                        ChargeLineIn(name=f"GST ({gst_rate.normalize():f}%)", amount=gst)
                    )
                    price = build(all_lines[len(lines) :])
            if token > price.total:
                raise UnprocessableError(
                    "The token amount cannot be more than the agreement value."
                )
            return price, all_lines

        price_from(sheet if sheet is not None else preview, quote.amount)

        # 1-2. The unit moves to booked and any hold is released as converted. Zero rows is a 409.
        manager = bool({"sales:manage_bookings", "inventory:manage"} & ctx.permissions)
        unit = await book_unit(
            self.session,
            org=org,
            project=project_id,
            unit_id=data.unit_id,
            actor_id=ctx.user.id,
            actor_label=ctx.user.name,
            may_take_others_hold=manager,
            reason=f"Booked for {lead.lead_number}",
        )
        # 3. The next number for the project, from an atomic counter.
        booking_number = await self.repo.next_number(org, project_id, "booking")
        # 5. Parking is allotted under the inventory rules; the amount is what the bays add.
        parking_amount = await allot_parking(
            self.session,
            org=org,
            project=project_id,
            unit_id=data.unit_id,
            slot_ids=data.parking_slot_ids,
        )
        # A parking package takes its bays now, the lowest free ones on each level it names. The
        # package's price is already a charge line, so the bays add nothing to the amount.
        if parking is not None and parking.type == "package" and parking.level:
            await allot_package(
                self.session,
                org=org,
                project=project_id,
                unit_id=data.unit_id,
                code=parking.level,
            )
        # 4. The price comes from the unit, or from the chosen cost sheet, plus the chosen lines.
        price, final_lines = price_from(sheet if sheet is not None else unit, parking_amount)

        # 6. The buyer's name and contact are copied from the lead; the terms come from the form.
        booked_on = data.booked_on or await project_today(self.session, org, project_id)
        terms = data.terms
        accepted = terms is not None and terms.accepted
        now = datetime.now(UTC)
        # The booking keeps the terms as they were worded when the customer accepted them.
        snapshot = (await self.booking_terms(ctx, project_id)).terms if accepted else None
        signed_boxes = sorted(set(terms.signatures)) if terms is not None else []
        booking = Booking(
            organization_id=org,
            project_id=project_id,
            booking_number=booking_number,
            unit_id=data.unit_id,
            lead_id=data.lead_id,
            cost_sheet_id=data.cost_sheet_id,
            booked_on=booked_on,
            sales_executive_id=executive,
            buyer_name=lead.name or lead.lead_number,
            buyer_phone_e164=lead.phone,
            buyer_email=lead.email,
            base_price=price.base_price,
            floor_rise_amount=price.floor_rise_amount,
            view_charge_amount=price.view_charge_amount,
            parking_amount=price.parking_amount,
            other_charges_amount=price.other_charges_amount,
            discount_amount=price.discount_amount,
            token_amount=token,
            gst_rate=gst_rate,
            parking_type=parking.type if parking is not None else None,
            parking_level=parking.level if parking is not None else None,
            parking_size=parking.size if parking is not None else None,
            parking_slots=parking.slots if parking is not None else None,
            terms_accepted_at=now if accepted else None,
            terms_accepted_by=ctx.user.id if accepted else None,
            terms_snapshot=snapshot,
            signatures={role: _signature(ctx, now) for role in signed_boxes},
            form_signed=bool(terms is not None and terms.signed) or "applicant_1" in signed_boxes,
            internal_notes=terms.notes if terms is not None else None,
            aos_due_on=booked_on + timedelta(days=AOS_DUE_DAYS),
            created_by=ctx.user.id,
        )
        if opportunity is not None:
            booking.opportunity_id = opportunity.id
        try:
            async with self.session.begin_nested():
                self.session.add(booking)
                await self.session.flush()
        except IntegrityError as exc:
            raise _conflict(exc) from exc
        await self._write_lines(org, booking.id, final_lines)
        await self._changed(booking, org, project_id)

        # 7. The opportunity moves to won and the lead is rated Booked.
        previous_stage = None
        if opportunity is not None and opportunity.outcome == "open":
            previous_stage = await self._win(ctx, org, project_id, opportunity)
        previous_rating = lead.rating
        await set_rating(
            self.session,
            org=org,
            lead_id=lead.id,
            rating="Booked",
            actor_id=ctx.user.id,
            actor_label=ctx.user.name,
            note=f"Rating set to Booked by booking {number('BK', booking.booking_number)}",
        )
        from sqlalchemy import text as sa_text

        await self.session.execute(
            sa_text(
                "UPDATE leads SET status = 'Converted to Opportunity' "
                "WHERE id = :lid AND organization_id = :oid "
                "  AND status IN ('Not Contacted', 'Active', 'Interested', 'Requested Callback')"
            ),
            {"lid": lead.id, "oid": org},
        )

        # The form's other sections, in the same transaction: the buyers, the deposits and the
        # receipt for the booking amount. Any refusal here undoes the whole booking.
        receipt = await self._form_sections(ctx, client, project_id, booking.id, data, key)
        await self.repo.delete_draft(org, project_id, ctx.user.id)

        # 8. The created event (it keeps what cancellation needs to put things back) and the audit.
        await self.repo.add_event(
            [
                _event(
                    org,
                    booking.id,
                    "created",
                    ctx,
                    {
                        "previous_rating": previous_rating,
                        "previous_stage_id": str(previous_stage) if previous_stage else None,
                        "cost_sheet_id": str(data.cost_sheet_id) if data.cost_sheet_id else None,
                        "receipt_number": receipt,
                        **_money_detail(agreement_value=price.total, token_amount=token),
                    },
                )
            ]
        )
        await self._audit(
            ctx,
            client,
            "Booking created",
            f"{number('BK', booking.booking_number)} for unit {unit.number}",
            booking.id,
            "booking",
        )
        if lead.owner_id is not None:  # the person who owns the lead hears about its booking
            await notify(
                self.session,
                organization_id=org,
                user_id=lead.owner_id,
                kind="booking_created",
                title="Booking created",
                body=f"Unit {unit.number} for {booking.buyer_name}",
                link="/sales/bookings",
                project_id=project_id,
                dedupe_key=f"booking:{booking.id}",
                actor_id=ctx.user.id,
            )
        from app.modules.partners.service import accrue_partner_commission

        await accrue_partner_commission(self.session, org, project_id, booking.id)
        await self.repo.finish_key(key, 201, {"id": str(booking.id)})
        await self.session.commit()
        return 201, await self.detail(ctx, project_id, booking.id)

    @staticmethod
    def _check_sections(ctx: AuthContext, data: BookingCreate) -> None:
        """The form's sections write to other modules, so each needs that module's permission. A
        request that asks for one the caller lacks is refused as a whole; nothing is skipped."""
        cost = data.cost
        deposits = cost is not None and (
            cost.corpus_fund is not None or cost.caution_deposit is not None
        )
        if (data.applicants or deposits) and "owners:edit" not in ctx.permissions:
            raise ForbiddenError(
                "Saving the applicants and deposits needs permission to edit owners."
            )
        if data.payment is not None and "finance:payments" not in ctx.permissions:
            raise ForbiddenError(
                "Recording the booking amount needs permission to record payments."
            )

    async def _form_sections(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        booking_id: uuid.UUID,
        data: BookingCreate,
        idempotency_key: str,
    ) -> str | None:
        """Save the applicants, the deposits and the payment through the other modules' public
        interfaces (none of them commits). Returns the receipt number when a payment was made."""
        if self.settings is None:  # pragma: no cover - the router always passes the settings
            raise RuntimeError("BookingService needs the settings to save the booking form.")
        if data.applicants:
            await save_applicants(
                self.session,
                self.settings,
                ctx,
                client,
                project_id=project_id,
                booking_id=booking_id,
                lead_id=data.lead_id,
                applicants=[ApplicantData(**a.model_dump()) for a in data.applicants],
            )
        cost = data.cost
        if cost is not None:
            await save_deposits(
                self.session,
                ctx,
                client,
                project_id=project_id,
                booking_id=booking_id,
                corpus_fund=cost.corpus_fund,
                caution_deposit=cost.caution_deposit,
            )
        if data.payment is None:
            return None
        pay = data.payment
        receipt = await record_booking_receipt(
            self.session,
            self.settings,
            ctx,
            client,
            project_id=project_id,
            booking_id=booking_id,
            amount=pay.amount,
            mode=pay.mode,
            reference=pay.reference,
            instrument_date=pay.instrument_date,
            received_on=pay.received_on,
            drawee_bank=pay.drawee_bank,
            key=_receipt_key(idempotency_key),
        )
        return receipt.receipt_number

    async def _write_lines(
        self, org: uuid.UUID, booking_id: uuid.UUID, lines: list[ChargeLineIn]
    ) -> None:
        await self.repo.add_charge_lines(
            [
                {
                    "id": uuid.uuid4(),
                    "organization_id": org,
                    "booking_id": booking_id,
                    "name": ln.name,
                    "amount": ln.amount,
                    "sort_order": i,
                }
                for i, ln in enumerate(lines)
            ]
        )

    async def _win(
        self, ctx: AuthContext, org: uuid.UUID, project_id: uuid.UUID, opportunity: Any
    ) -> uuid.UUID:
        """Move the opportunity to the project's won stage. Returns the stage it came from."""
        stages = await self.repo.ensure_stages(org, project_id)
        won = next(s for s in stages if s.kind == "won")
        came_from = opportunity.stage_id
        await self.repo.add_stage_history(
            [
                {
                    "id": uuid.uuid4(),
                    "organization_id": org,
                    "opportunity_id": opportunity.id,
                    "from_stage_id": came_from,
                    "to_stage_id": won.id,
                    "changed_by": ctx.user.id,
                    "changed_by_label": ctx.user.name,
                    "reason": "Booked",
                }
            ]
        )
        opportunity.stage_id, opportunity.outcome = won.id, "won"
        opportunity.closed_at, opportunity.version = datetime.now(UTC), opportunity.version + 1
        await self.session.flush()
        return came_from  # type: ignore[no-any-return]

    # --- actions (register, cancel, reassign, reprice) ----------------------------------------

    async def act(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        body: BookingActionRequest,
    ) -> BookingDetail:
        org = await self._project(ctx, project_id)
        booking = await self.repo.lock_booking(org, project_id, body.booking_id, self.viewer(ctx))
        if booking is None:
            raise NotFoundError("Booking not found.")
        if booking.version != body.version:
            raise ConflictError("Someone else changed this booking. Reload it and try again.")
        label = number("BK", booking.booking_number)

        if body.action == "register":
            await self._register(ctx, org, project_id, booking, body.registered_on)
            audit = "Booking registered"
        elif body.action == "cancel":
            await self._cancel(
                ctx, org, project_id, booking, body.reason or "", body.cancellation_charge
            )
            audit = "Booking cancelled"
        elif body.action == "sign":
            assert body.role is not None  # noqa: S101 - validated by the schema
            assert body.signed is not None  # noqa: S101 - validated by the schema
            self._sign(ctx, booking, body.role, signed=body.signed)
            audit = "Booking form signed" if body.signed else "Booking form signature cleared"
        elif body.action == "reassign":
            await self._reassign(ctx, org, booking, body.sales_executive_id)
            audit = "Booking reassigned"
        else:
            await self._reprice(ctx, org, booking, body)
            audit = "Booking repriced"
        booking.version += 1
        try:
            async with self.session.begin_nested():
                await self.session.flush()
        except IntegrityError as exc:
            raise _conflict(exc) from exc
        await self._audit(ctx, client, audit, label, booking.id, "booking")
        await self.session.commit()
        return await self.detail(ctx, project_id, booking.id)

    async def _register(
        self,
        ctx: AuthContext,
        org: uuid.UUID,
        project_id: uuid.UUID,
        booking: Booking,
        registered_on: date | None,
    ) -> None:
        if booking.status != "booked":
            raise ConflictError(
                f"Only a booked booking can be registered; this one is {booking.status}."
            )
        assert registered_on is not None  # noqa: S101 - validated by the schema
        await register_unit(
            self.session,
            org=org,
            project=project_id,
            unit_id=booking.unit_id,
            actor_id=ctx.user.id,
            actor_label=ctx.user.name,
        )
        booking.status, booking.registered_on = "registered", registered_on
        await self.repo.add_event(
            [
                _event(
                    org, booking.id, "registered", ctx, {"registered_on": registered_on.isoformat()}
                )
            ]
        )

    @staticmethod
    def _sign(ctx: AuthContext, booking: Booking, role: str, *, signed: bool) -> None:
        """Tick or clear one signature box of the booking form. A cancelled booking is closed."""
        if booking.status == "cancelled":
            raise ConflictError("A cancelled booking cannot be signed.")
        boxes = dict(booking.signatures or {})
        if signed:
            boxes[role] = _signature(ctx, datetime.now(UTC))
        else:
            boxes.pop(role, None)
        booking.signatures = boxes  # a new dict, so the JSON column is saved
        if role == "applicant_1":
            booking.form_signed = signed

    async def _changed(self, booking: Booking, org: uuid.UUID, project_id: uuid.UUID) -> None:
        """Report the change in the booking's own transaction, so a sales plan can replace its
        assumption and a cash flow forecast can be worked out again."""
        await emit_domain_event(
            self.session,
            organization_id=org,
            project_id=project_id,
            event_type="booking.changed",
            entity_type="booking",
            entity_id=booking.id,
            payload={"version": booking.version or 1, "status": booking.status},
        )

    async def _cancel(
        self,
        ctx: AuthContext,
        org: uuid.UUID,
        project_id: uuid.UUID,
        booking: Booking,
        reason: str,
        charge: Decimal | None = None,
    ) -> None:
        """The one function that undoes a booking, in the caller's transaction: the booking becomes
        cancelled, the unit goes back to open (with its history row), parking is freed, the
        opportunity returns to its last open stage and the lead's rating returns to what it was.
        Records attached to a booking later (buyers, commission, invoices, payments) each define
        what happens to them here, and a booking with money received cannot be cancelled until
        that is dealt with."""
        if booking.status != "booked":
            raise ConflictError(
                "A registered booking cannot be cancelled here."
                if booking.status == "registered"
                else "The booking is already cancelled."
            )
        created = await self.repo.created_event(org, booking.id)
        kept = created.detail if created else {}
        booking.status = "cancelled"
        booking.cancelled_at, booking.cancelled_by = datetime.now(UTC), ctx.user.id
        booking.cancel_reason = reason
        booking.cancellation_charge = charge
        await self.session.flush()
        await self._changed(booking, org, project_id)
        await release_unit(
            self.session,
            org=org,
            project=project_id,
            unit_id=booking.unit_id,
            actor_id=ctx.user.id,
            actor_label=ctx.user.name,
            reason=f"Booking {number('BK', booking.booking_number)} cancelled",
        )
        if booking.opportunity_id is not None:
            await self._reopen_opportunity(
                ctx, org, project_id, booking, kept.get("previous_stage_id")
            )
        await set_rating(
            self.session,
            org=org,
            lead_id=booking.lead_id,
            rating=kept.get("previous_rating"),
            actor_id=ctx.user.id,
            actor_label=ctx.user.name,
            note=f"Rating restored: booking {number('BK', booking.booking_number)} cancelled",
        )
        detail: dict[str, Any] = {"reason": reason}
        if charge is not None:
            detail.update(_money_detail(cancellation_charge=charge))
        await self.repo.add_event([_event(org, booking.id, "cancelled", ctx, detail)])

    async def _reopen_opportunity(
        self,
        ctx: AuthContext,
        org: uuid.UUID,
        project_id: uuid.UUID,
        booking: Booking,
        previous_stage: str | None,
    ) -> None:
        found = await self.repo.lock_opportunities(
            org, project_id, [booking.opportunity_id] if booking.opportunity_id else [],
            self.viewer_all(ctx),
        )  # fmt: skip
        if not found or found[0].outcome != "won":
            return
        opportunity = found[0]
        stages = await self.repo.ensure_stages(org, project_id)
        open_ids = {s.id for s in stages if s.kind == "open"}
        back_to = (
            uuid.UUID(previous_stage)
            if previous_stage and uuid.UUID(previous_stage) in open_ids
            else next(s.id for s in stages if s.kind == "open")
        )
        await self.repo.add_stage_history(
            [
                {
                    "id": uuid.uuid4(),
                    "organization_id": org,
                    "opportunity_id": opportunity.id,
                    "from_stage_id": opportunity.stage_id,
                    "to_stage_id": back_to,
                    "changed_by": ctx.user.id,
                    "changed_by_label": ctx.user.name,
                    "reason": "Booking cancelled",
                }
            ]
        )
        opportunity.stage_id, opportunity.outcome = back_to, "open"
        opportunity.closed_at, opportunity.version = None, opportunity.version + 1

    async def _reassign(
        self, ctx: AuthContext, org: uuid.UUID, booking: Booking, executive: uuid.UUID | None
    ) -> None:
        if booking.status == "cancelled":
            raise ConflictError("A cancelled booking cannot be changed.")
        if executive is None or executive not in await self.repo.active_user_ids(org, [executive]):
            raise UnprocessableError("The sales executive is not an active user.")
        old, booking.sales_executive_id = booking.sales_executive_id, executive
        await self.repo.add_event(
            [
                _event(
                    org,
                    booking.id,
                    "reassigned",
                    ctx,
                    {"from": str(old) if old else None, "to": str(executive)},
                )
            ]
        )

    async def _reprice(
        self, ctx: AuthContext, org: uuid.UUID, booking: Booking, body: BookingActionRequest
    ) -> None:
        """Re-pricing a booking that is still ``booked`` (never registered) is a manager action,
        and the old and new values go to the event log."""
        if booking.status != "booked":
            raise ConflictError("Only a booking that is still booked can be repriced.")
        old = Price(
            booking.base_price,
            booking.floor_rise_amount,
            booking.view_charge_amount,
            booking.parking_amount,
            booking.other_charges_amount,
            booking.discount_amount,
        )
        if body.charge_lines is not None:
            lines = list(body.charge_lines)
        else:
            lines = [
                ChargeLineIn(name=ln.name, amount=ln.amount)
                for ln in await self.repo.charge_lines(org, booking_id=booking.id)
            ]
        price = build_price(
            base_price=old.base_price,
            floor_rise_amount=old.floor_rise_amount,
            view_charge_amount=old.view_charge_amount,
            parking_amount=old.parking_amount,
            charge_amounts=[ln.amount for ln in lines],
            discount_amount=body.discount_amount
            if body.discount_amount is not None
            else old.discount_amount,
        )
        if booking.token_amount > price.total:
            raise UnprocessableError("The token amount would be more than the new agreement value.")
        if body.charge_lines is not None:
            await self.repo.delete_charge_lines(org, booking.id)
            await self._write_lines(org, booking.id, lines)
        booking.other_charges_amount = price.other_charges_amount
        booking.discount_amount = price.discount_amount
        await self.repo.add_event(
            [
                _event(
                    org,
                    booking.id,
                    "repriced",
                    ctx,
                    {
                        "old": _money_detail(
                            discount_amount=old.discount_amount,
                            other_charges_amount=old.other_charges_amount,
                            agreement_value=old.total,
                        ),
                        "new": _money_detail(
                            discount_amount=price.discount_amount,
                            other_charges_amount=price.other_charges_amount,
                            agreement_value=price.total,
                        ),
                    },
                )
            ]
        )
