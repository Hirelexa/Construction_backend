"""Owner bookings: the list, buyers and the permission controlled extended details.

The server decides what a caller sees (docs/OWNERS_REQUIREMENTS.md section 5): without
``owners:view_extended`` the extended fields are absent from every response, and filtering or
sorting by one is a 403, because the order or the count would otherwise reveal the hidden values.
"""

import uuid
from collections.abc import AsyncIterator, Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.modules.auth.dependencies import AuthContext, ClientInfo
from app.modules.owners.common import audit
from app.modules.owners.errors import StaleVersionError
from app.modules.owners.export import MAX_EXPORT_ROWS, ExportFormat, export_stream
from app.modules.owners.models import BookingDetails
from app.modules.owners.projection import (
    EXTENDED_PERMISSION,
    document_out,
    project_booking,
    project_details,
)
from app.modules.owners.repository import KYC_ORDER, SORTS, BookingFilters, OwnersRepository
from app.modules.owners.schemas import (
    ContractOut,
    DetailsOut,
    DetailsUpdate,
    DuesPage,
    DuesRow,
    OwnerBookingStats,
    PartiesReplace,
    PartyOut,
)
from app.modules.sales.models import Booking

MANAGER = "owners:manage_templates"  # the "manager" action of the requirements
_DETAIL_FIELDS = (
    "agreement_no",
    "agreement_date",
    "registration_no",
    "stamp_duty",
    "loan_status",
    "loan_bank",
    "loan_sanctioned_amount",
    "corpus_fund",
    "maintenance_deposit",
    "caution_deposit",
    "relationship_manager_id",
    "possession_date",
)
_DETAIL_CONSTRAINTS = {
    "uq_booking_details_agreement_no": "This agreement number is already used in the project.",
    "uq_booking_details_registration_no": "This registration number is already used.",
}


def can_view_extended(ctx: AuthContext) -> bool:
    return EXTENDED_PERMISSION in ctx.permissions


class BookingOwnersService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = OwnersRepository(session)

    # --- guards -----------------------------------------------------------------------------

    async def _project(self, ctx: AuthContext, project_id: uuid.UUID) -> None:
        if await self.repo.project_name(ctx.organization.id, project_id) is None:
            raise NotFoundError("Project not found.")

    async def _booking(
        self, ctx: AuthContext, project_id: uuid.UUID, booking_id: uuid.UUID, *, lock: bool = False
    ) -> Booking:
        booking = await self.repo.get_booking(
            ctx.organization.id, project_id, booking_id, lock=lock
        )
        if booking is None:
            raise NotFoundError("Booking not found.")
        return booking

    def _check_filters(self, ctx: AuthContext, f: BookingFilters) -> None:
        if f.sort.lstrip("-") not in SORTS:
            raise UnprocessableError("Sort is not one of the allowed fields.")
        if f.uses_extended and not can_view_extended(ctx):
            raise ForbiddenError("This filter or sort needs permission to see extended fields.")

    # --- reads ------------------------------------------------------------------------------

    async def list_bookings(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        f: BookingFilters,
        *,
        cursor: str | None,
        limit: int,
    ) -> dict[str, Any]:
        self._check_filters(ctx, f)
        await self._project(ctx, project_id)
        extended = can_view_extended(ctx)
        page = await self.repo.list_booking_rows(
            ctx.organization.id, project_id, f, extended=extended, cursor=cursor, limit=limit
        )
        return {
            "items": [project_booking(row, extended=extended) for row in page.rows],
            "next_cursor": page.next_cursor,
        }

    async def stats(
        self, ctx: AuthContext, project_id: uuid.UUID, f: BookingFilters
    ) -> OwnerBookingStats:
        self._check_filters(ctx, f)
        await self._project(ctx, project_id)
        extended = can_view_extended(ctx)
        counts = await self.repo.booking_stats(
            ctx.organization.id, project_id, f, extended=extended
        )
        return OwnerBookingStats(
            total=sum(counts["status"].values()),
            by_status=counts["status"],
            by_tower=counts["tower"],
            by_loan_status=counts.get("loan") if extended else None,
            by_document=await self.repo.document_counts(ctx.organization.id, project_id, f),
        )

    async def dues(
        self,
        ctx: AuthContext,
        project_id: uuid.UUID,
        *,
        overdue: bool,
        q: str | None,
        tower_ids: Sequence[uuid.UUID],
        page: int,
        rows: int,
    ) -> DuesPage:
        await self._project(ctx, project_id)
        found, total = await self.repo.dues(
            ctx.organization.id,
            project_id,
            overdue=overdue,
            q=q,
            tower_ids=tower_ids,
            limit=rows,
            offset=(page - 1) * rows,
        )
        return DuesPage(
            items=[
                DuesRow(
                    booking_id=r.booking_id,
                    booking_number=r.booking_number,
                    unit_number=r.unit_number,
                    tower=r.tower,
                    floor=r.floor,
                    owner_name=r.owner_name,
                    invoices=r.invoices,
                    outstanding=r.outstanding,
                    oldest_due=r.oldest_due,
                    days_overdue=max(0, (r.today - r.oldest_due).days) if overdue else 0,
                )
                for r in found
            ],
            total=total,
            page=page,
            rows=rows,
        )

    async def detail(
        self, ctx: AuthContext, project_id: uuid.UUID, booking_id: uuid.UUID
    ) -> dict[str, Any]:
        org = ctx.organization.id
        extended = can_view_extended(ctx)
        row = await self.repo.get_booking_row(org, project_id, booking_id, extended=extended)
        if row is None:
            raise NotFoundError("Booking not found.")
        parties = await self.repo.parties(org, booking_id)
        contracts = await self.repo.contracts_for_booking(org, booking_id)
        documents = await self.repo.list_documents(
            org, customer_id=None, booking_id=booking_id, history=False
        )
        body: dict[str, Any] = {
            "booking": project_booking(row, extended=False),
            "parties": [
                PartyOut.model_validate(p, from_attributes=True).model_dump(mode="json")
                for p in parties
            ],
            "contracts": [
                ContractOut(
                    id=c.id,
                    booking_id=c.booking_id,
                    template_id=c.template_id,
                    template_name=c.template_name,
                    template_version=c.template_version,
                    generation=c.generation,
                    signed=c.signed_document_id is not None,
                    signed_document_id=c.signed_document_id,
                    generated_by=c.generated_by,
                    generated_at=c.generated_at,
                ).model_dump(mode="json")
                for c in contracts
            ],
            "documents": [document_out(d).model_dump(mode="json") for d in documents],
        }
        if extended:
            version = await self.repo.details_version(org, booking_id)
            body["details"] = project_details(row, version).model_dump(mode="json")
        return body

    # --- export -----------------------------------------------------------------------------

    async def export(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        f: BookingFilters,
        fmt: ExportFormat,
    ) -> AsyncIterator[bytes]:
        """The same projection as the list, so an export can never hold more than the screen."""
        self._check_filters(ctx, f)
        await self._project(ctx, project_id)
        extended = can_view_extended(ctx)
        total = await self._count(ctx, project_id, f)
        await audit(
            self.session,
            ctx,
            client,
            "Owner bookings exported",
            target_type="project",
            target_id=project_id,
            detail=f"{min(total, MAX_EXPORT_ROWS)} rows, {fmt}",
        )
        await self.session.commit()
        header = [
            "Booking",
            "Status",
            "Booked on",
            "Unit",
            "Tower",
            "Floor",
            "Type",
            "Buyer",
            "Phone",
            "Co-owners",
            "Agreement value",
            "Amount paid",
            "Sales person",
            "KYC",
        ]
        if extended:
            header += [
                "Agreement no",
                "Agreement date",
                "Registration no",
                "Registered on",
                "Stamp duty",
                "Loan status",
                "Loan bank",
                "Loan sanctioned",
                "Corpus fund",
                "Maintenance deposit",
                "Caution deposit",
                "Relationship manager",
                "Possession (est.)",
                "Parking",
                "Lead source",
            ]
        return export_stream(fmt, header, self._export_rows(ctx, project_id, f, extended))

    async def _count(self, ctx: AuthContext, project_id: uuid.UUID, f: BookingFilters) -> int:
        counts = await self.repo.booking_stats(ctx.organization.id, project_id, f, extended=False)
        return sum(counts["status"].values())

    async def _export_rows(
        self, ctx: AuthContext, project_id: uuid.UUID, f: BookingFilters, extended: bool
    ) -> AsyncIterator[list[Any]]:
        async for r in self.repo.stream_booking_rows(
            ctx.organization.id, project_id, f, extended=extended
        ):
            row: list[Any] = [
                r.booking_number,
                r.status,
                r.booked_on,
                r.unit_number,
                r.tower,
                r.floor,
                r.unit_type,
                r.buyer_name,
                r.buyer_phone,
                ", ".join(r.co_owners or []),
                r.agreement_value,
                r.amount_paid,
                r.sales_person,
                KYC_ORDER[int(r.kyc_rank)],
            ]
            if extended:
                row += [
                    r.agreement_no,
                    r.agreement_date,
                    r.registration_no,
                    r.registered_on,
                    r.stamp_duty,
                    r.loan_status,
                    r.loan_bank,
                    r.loan_sanctioned_amount,
                    r.corpus_fund,
                    r.maintenance_deposit,
                    r.caution_deposit,
                    r.relationship_manager,
                    r.possession_date,
                    ", ".join(r.parking_slots or []),
                    r.lead_source,
                ]
            yield row

    # --- buyers -----------------------------------------------------------------------------

    async def replace_parties(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        booking_id: uuid.UUID,
        body: PartiesReplace,
        *,
        commit: bool = True,
    ) -> list[PartyOut]:
        """Replace the booking's buyers. ``commit=False`` leaves the transaction open for the caller
        (the booking form saves the booking, its buyers and its payment together)."""
        org = ctx.organization.id
        booking = await self._booking(ctx, project_id, booking_id, lock=True)
        if booking.status == "cancelled":
            raise ConflictError("A cancelled booking keeps its buyers as history.")

        parties = body.parties
        primaries = [p for p in parties if p.role == "primary"]
        if len(primaries) != 1:
            raise UnprocessableError("A booking has exactly one primary buyer.")
        ids = [p.customer_id for p in parties]
        if len(set(ids)) != len(ids):
            raise UnprocessableError("A customer can be on a booking only once.")
        shares = sum((p.share_percent or Decimal(0)) for p in parties)
        if shares > 100:
            raise UnprocessableError("Shares add up to more than 100 percent.")
        customers = {c.id: c for c in await self.repo.customers_by_ids(org, ids)}
        missing = [str(i) for i in ids if i not in customers]
        if missing:
            raise UnprocessableError(
                "Some customers were not found.", details=[{"customer_ids": missing}]
            )
        archived = [c.full_name for c in customers.values() if c.archived_at is not None]
        if archived:
            raise UnprocessableError("Archived customers cannot be added to a booking.")

        current_primary = await self.repo.primary_customer_id(org, booking_id)
        new_primary = primaries[0].customer_id
        primary_changed = current_primary is not None and current_primary != new_primary
        if primary_changed:
            details = await self.repo.get_details(org, booking_id)
            agreed = details is not None and details.agreement_date is not None
            if agreed and MANAGER not in ctx.permissions:
                raise ForbiddenError(
                    "The agreement date is recorded; only a manager can change the primary buyer."
                )

        await self.repo.replace_parties(
            org, booking_id, [(p.customer_id, p.role, p.share_percent) for p in parties]
        )
        try:
            # The share total is a deferred database check; run it now, not at the very end.
            await self.session.execute(
                text("SET CONSTRAINTS booking_parties_share_total IMMEDIATE")
            )
        except DBAPIError as exc:  # RAISE EXCEPTION in the trigger, not a constraint violation
            raise UnprocessableError("Shares add up to more than 100 percent.") from exc
        await audit(
            self.session,
            ctx,
            client,
            "Primary buyer changed" if primary_changed else "Buyers changed",
            target_type="booking",
            target_id=booking_id,
            detail=f"{len(parties)} buyer(s) on booking {booking.booking_number}",
        )
        if commit:
            await self.session.commit()
        return [
            PartyOut.model_validate(p, from_attributes=True)
            for p in await self.repo.parties(org, booking_id)
        ]

    # --- extended details -------------------------------------------------------------------

    async def update_details(
        self,
        ctx: AuthContext,
        client: ClientInfo,
        project_id: uuid.UUID,
        booking_id: uuid.UUID,
        body: DetailsUpdate,
        *,
        commit: bool = True,
    ) -> DetailsOut:
        org = ctx.organization.id
        booking = await self._booking(ctx, project_id, booking_id, lock=True)
        details = await self.repo.get_details(org, booking_id, lock=True)
        current_version = details.version if details is not None else 0
        if body.version != current_version:
            raise StaleVersionError
        created = details is None
        if details is None:
            details = BookingDetails(
                booking_id=booking_id, organization_id=org, project_id=project_id
            )

        changed: list[str] = []
        for name in body.model_fields_set & set(_DETAIL_FIELDS):
            value = getattr(body, name)
            if name == "loan_status" and value is None:
                continue
            if getattr(details, name) != value:
                setattr(details, name, value)
                changed.append(name)
        if created:
            details.loan_status = details.loan_status or "not_applied"

        await self._validate_details(ctx, booking, details)
        if not changed and not created:
            version = details.version
        else:
            details.updated_by = ctx.user.id
            try:
                async with self.session.begin_nested():
                    if created:
                        await self.repo.add_details(details)
                    else:
                        details.version += 1
                        await self.session.flush()
            except IntegrityError as exc:
                for constraint, message in _DETAIL_CONSTRAINTS.items():
                    if constraint in str(exc.orig):
                        raise ConflictError(message) from exc
                raise
            version = details.version
            await audit(
                self.session,
                ctx,
                client,
                "Booking details changed",
                target_type="booking",
                target_id=booking_id,
                detail="Changed: " + (", ".join(changed) or "created"),
            )
            if commit:
                await self.session.commit()
        row = await self.repo.get_booking_row(org, project_id, booking_id, extended=True)
        if row is None:  # pragma: no cover - the booking was just locked
            raise NotFoundError("Booking not found.")
        return project_details(row, version)

    async def _validate_details(
        self, ctx: AuthContext, booking: Booking, d: BookingDetails
    ) -> None:
        if d.agreement_no and d.agreement_date is None:
            raise UnprocessableError("An agreement number needs an agreement date.")
        if d.registration_no and booking.status != "registered":
            raise UnprocessableError("A registration number needs a registered booking.")
        status = d.loan_status or "not_applied"
        if status != "not_applied" and not d.loan_bank:
            raise UnprocessableError("A loan needs a bank.")
        has_amount = d.loan_sanctioned_amount is not None
        if (status in ("sanctioned", "disbursed")) != has_amount:
            raise UnprocessableError(
                "Only a sanctioned or disbursed loan has a sanctioned amount, and it needs one."
            )
        if d.relationship_manager_id and not await self.repo.user_in_org(
            ctx.organization.id, d.relationship_manager_id
        ):
            raise UnprocessableError("The relationship manager was not found.")
