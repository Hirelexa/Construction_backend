"""Data access only: no business rules, no commits.

Every method takes the organization and filters on it; row level security is a second wall behind
this one. Read paths select columns and aggregate in the same query, so a list of 100 owners or
bookings is a fixed number of queries, never one per row (docs/OWNERS_REQUIREMENTS.md section 9).

Bookings, units and towers belong to other modules (Sales, Inventory). Owners only reads them, here
and nowhere else, so the dependency is in one file.
"""

import base64
import binascii
import json
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Select,
    String,
    and_,
    case,
    cast,
    delete,
    distinct,
    func,
    literal,
    literal_column,
    or_,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import UnprocessableError
from app.modules.inventory.models import ParkingArea, ParkingSlot, Tower, Unit, UnitType
from app.modules.leads.models import Lead, LeadSource, LeadSubSource
from app.modules.owners.models import (
    BookingDetails,
    BookingParty,
    Contract,
    ContractTemplate,
    Customer,
    Document,
)
from app.modules.projects.models import Project
from app.modules.sales.models import Booking, ChargeLine, Opportunity, OpportunityStage

EMPTY_ARRAY: Any = literal_column("ARRAY[]::varchar[]")

# Least complete first: a booking is only as verified as its weakest buyer.
KYC_ORDER = ("pending", "rejected", "submitted", "verified")
_KYC_RANK = case(*[(Customer.kyc_status == s, i) for i, s in enumerate(KYC_ORDER)], else_=0)


# --- cursors --------------------------------------------------------------------------------


def encode_cursor(*parts: str) -> str:
    return base64.urlsafe_b64encode("|".join(parts).encode()).decode().rstrip("=")


def decode_cursor(cursor: str, expected: int) -> list[str]:
    try:
        if len(cursor) > 200:
            raise ValueError
        padded = cursor + "=" * (-len(cursor) % 4)
        parts = base64.urlsafe_b64decode(padded.encode()).decode().split("|")
        if len(parts) != expected:
            raise ValueError
    except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise UnprocessableError("The page cursor is not valid.") from exc
    return parts


def _like(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


# --- filters --------------------------------------------------------------------------------


@dataclass(frozen=True)
class CustomerFilters:
    """The one filter object for the directory, its stats and its export."""

    project_id: uuid.UUID | None = None
    tower_id: uuid.UUID | None = None
    kyc_status: Sequence[str] = field(default_factory=tuple)
    is_nri: bool | None = None
    min_units: int | None = None
    q: str | None = None
    include_archived: bool = False


@dataclass(frozen=True)
class BookingFilters:
    """The one filter object for the owner bookings list, its stats and its export.

    ``loan_status`` and the extended sorts read extended data, so the service refuses them (403)
    without ``owners:view_extended`` (see ``uses_extended``).
    """

    status: Sequence[str] = field(default_factory=tuple)
    tower_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    floor: Sequence[int] = field(default_factory=tuple)
    unit_type_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    kyc_status: Sequence[str] = field(default_factory=tuple)
    loan_status: Sequence[str] = field(default_factory=tuple)
    # The relationship manager of the booking (the CRM executive): extended data.
    crm_executive_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    # Only bookings that have this document on file: "agreement_signed" or "sale_deed".
    document: Sequence[str] = field(default_factory=tuple)
    customer_id: uuid.UUID | None = None
    q: str | None = None
    sort: str = "-booked_on"

    @property
    def uses_extended(self) -> bool:
        return (
            bool(self.loan_status)
            or bool(self.crm_executive_id)
            or self.sort.lstrip("-") in EXTENDED_SORTS
        )


def _has_document(doc_types: Sequence[str]) -> Any:
    """The booking has a live (not removed, not replaced) document of one of these types."""
    return (
        select(literal(1))
        .where(
            Document.booking_id == Booking.id,
            Document.doc_type.in_(doc_types),
            Document.deleted_at.is_(None),
            Document.replaced_by.is_(None),
        )
        .exists()
    )


def _live_units() -> Any:
    """Per customer: how many bookings that are not cancelled, and their unit numbers."""
    return (
        select(
            BookingParty.customer_id.label("customer_id"),
            func.count(distinct(BookingParty.booking_id)).label("units"),
            func.array_agg(distinct(Unit.number)).label("numbers"),
        )
        .join(
            Booking,
            and_(
                Booking.id == BookingParty.booking_id,
                Booking.organization_id == BookingParty.organization_id,
            ),
        )
        .join(
            Unit, and_(Unit.id == Booking.unit_id, Unit.organization_id == Booking.organization_id)
        )
        .where(Booking.status != "cancelled")
        .group_by(BookingParty.customer_id)
        .subquery("live")
    )


def _doc_counts() -> Any:
    return (
        select(Document.customer_id.label("customer_id"), func.count().label("docs"))
        .where(
            Document.customer_id.is_not(None),
            Document.deleted_at.is_(None),
            Document.replaced_by.is_(None),
        )
        .group_by(Document.customer_id)
        .subquery("docs")
    )


def apply_customer_filters(stmt: Any, org: uuid.UUID, f: CustomerFilters, live: Any) -> Any:
    stmt = stmt.where(Customer.organization_id == org)
    if not f.include_archived:
        stmt = stmt.where(Customer.archived_at.is_(None))
    if f.kyc_status:
        stmt = stmt.where(Customer.kyc_status.in_(f.kyc_status))
    if f.is_nri is not None:
        stmt = stmt.where(Customer.is_nri.is_(f.is_nri))
    if f.min_units is not None and f.min_units > 0:
        stmt = stmt.where(func.coalesce(live.c.units, 0) >= f.min_units)
    if f.project_id is not None or f.tower_id is not None:
        owned = (
            select(literal(1))
            .select_from(BookingParty)
            .join(Booking, Booking.id == BookingParty.booking_id)
            .join(Unit, Unit.id == Booking.unit_id)
            .where(BookingParty.customer_id == Customer.id, Booking.status != "cancelled")
            .correlate(Customer)
        )
        if f.project_id is not None:
            owned = owned.where(Booking.project_id == f.project_id)
        if f.tower_id is not None:
            owned = owned.where(Unit.tower_id == f.tower_id)
        stmt = stmt.where(owned.exists())
    if f.q:
        like = _like(f.q)
        digits = "".join(ch for ch in f.q if ch.isdigit())
        clauses = [
            Customer.full_name.ilike(like, escape="\\"),
            cast(Customer.email, String).ilike(like, escape="\\"),
        ]
        if len(digits) >= 3:
            clauses.append(Customer.phone_e164.ilike(_like(digits), escape="\\"))
        stmt = stmt.where(or_(*clauses))
    return stmt


# --- owner bookings ---------------------------------------------------------------------------

EXTENDED_SORTS = frozenset({"agreement_date", "loan_status", "possession_date", "registration_no"})


def _parties_agg() -> Any:
    primary = BookingParty.role == "primary"
    return (
        select(
            BookingParty.booking_id.label("booking_id"),
            func.max(Customer.full_name).filter(primary).label("primary_name"),
            func.max(Customer.phone_e164).filter(primary).label("primary_phone"),
            func.max(cast(Customer.id, String)).filter(primary).label("primary_id"),
            func.array_agg(Customer.full_name)
            .filter(BookingParty.role == "co_owner")
            .label("co_owners"),
            func.min(_KYC_RANK).label("kyc_rank"),
        )
        .join(
            Customer,
            and_(
                Customer.id == BookingParty.customer_id,
                Customer.organization_id == BookingParty.organization_id,
            ),
        )
        .group_by(BookingParty.booking_id)
        .subquery("parties")
    )


# sort key -> (row attribute holding the value, how a cursor value is read back)
_SORT_VALUES: dict[str, tuple[str, Any]] = {
    "booked_on": ("booked_on", date.fromisoformat),
    "agreement_value": ("agreement_value", Decimal),
    "unit": ("unit_number", str),
    "buyer": ("buyer_name", str),
    "agreement_date": ("agreement_date", date.fromisoformat),
    "loan_status": ("loan_status", str),
    "possession_date": ("possession_date", date.fromisoformat),
    "registration_no": ("registration_no", str),
}
SORTS = frozenset(_SORT_VALUES)


def _sort_column(key: str, parties: Any) -> Any:
    columns: dict[str, Any] = {
        "booked_on": Booking.booked_on,
        "agreement_value": Booking.agreement_value,
        "unit": Unit.number,
        "buyer": func.coalesce(parties.c.primary_name, Booking.buyer_name),
        "agreement_date": BookingDetails.agreement_date,
        "loan_status": func.coalesce(BookingDetails.loan_status, "not_applied"),
        "possession_date": BookingDetails.possession_date,
        "registration_no": BookingDetails.registration_no,
    }
    return columns[key]


def _sort_columns(sort: str, parties: Any) -> list[Any]:
    column = _sort_column(sort.lstrip("-"), parties)
    ordered = column.desc().nulls_last() if sort.startswith("-") else column.asc().nulls_last()
    return [ordered, Booking.id.desc()]


def _after(sort: str, parties: Any, value: Any, last_id: uuid.UUID) -> Any:
    """Rows after (value, id) in the order of ``_sort_columns`` (nulls last, then id descending).

    This is keyset paging for every sort, so a page never shifts when rows are added.
    """
    column = _sort_column(sort.lstrip("-"), parties)
    if value is None:
        return and_(column.is_(None), Booking.id < last_id)
    beyond = column < value if sort.startswith("-") else column > value
    return or_(beyond, and_(column == value, Booking.id < last_id), column.is_(None))


def encode_sort_cursor(sort: str, row: Any) -> str:
    attribute, _ = _SORT_VALUES[sort.lstrip("-")]
    value = getattr(row, attribute)
    text_value = (
        None if value is None else (value.isoformat() if isinstance(value, date) else str(value))
    )
    raw = json.dumps([sort, text_value, str(row.id)], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_sort_cursor(sort: str, cursor: str) -> tuple[Any, uuid.UUID]:
    try:
        if len(cursor) > 400:
            raise ValueError
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        cursor_sort, text_value, ident = json.loads(raw)
        if cursor_sort != sort:
            raise ValueError  # a cursor from another sort order
        _, parse = _SORT_VALUES[sort.lstrip("-")]
        value = None if text_value is None else parse(text_value)
        return value, uuid.UUID(ident)
    except (ValueError, TypeError, KeyError, ArithmeticError, binascii.Error) as exc:
        raise UnprocessableError("The page cursor is not valid.") from exc


@dataclass(frozen=True)
class BookingRows:
    rows: list[Any]
    next_cursor: str | None


class OwnersRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- projects, users, leads (existence checks) ------------------------------------------

    async def project_name(self, org: uuid.UUID, project_id: uuid.UUID) -> str | None:
        return await self.session.scalar(
            select(Project.name).where(Project.id == project_id, Project.organization_id == org)
        )

    async def user_in_org(self, org: uuid.UUID, user_id: uuid.UUID) -> bool:
        found = await self.session.scalar(
            text("SELECT 1 FROM users WHERE id = :id AND organization_id = :org"),
            {"id": user_id, "org": org},
        )
        return found is not None

    async def lead_exists(self, org: uuid.UUID, lead_id: uuid.UUID) -> bool:
        found = await self.session.scalar(
            text("SELECT 1 FROM leads WHERE id = :id AND organization_id = :org"),
            {"id": lead_id, "org": org},
        )
        return found is not None

    async def user_names(self, org: uuid.UUID, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        rows = await self.session.execute(
            text("SELECT id, name FROM users WHERE organization_id = :org AND id = ANY(:ids)"),
            {"org": org, "ids": list(ids)},
        )
        return {row.id: row.name for row in rows}

    # --- idempotency (customer create) ------------------------------------------------------

    async def get_idempotent(self, key: str) -> Any:
        result = await self.session.execute(
            text(
                "SELECT request_hash, response_code, response_body"
                " FROM idempotency_keys WHERE key = :k"
            ),
            {"k": key},
        )
        return result.first()

    async def put_idempotent(
        self, key: str, request_hash: str, code: int, body: dict[str, Any]
    ) -> None:
        import json

        await self.session.execute(
            text(
                "INSERT INTO idempotency_keys"
                " (key, request_hash, response_code, response_body, created_at) "
                "VALUES (:k, :h, :c, CAST(:b AS jsonb), now()) ON CONFLICT (key) DO NOTHING"
            ),
            {"k": key, "h": request_hash, "c": code, "b": json.dumps(body)},
        )

    # --- customers --------------------------------------------------------------------------

    async def get_customer(
        self, org: uuid.UUID, customer_id: uuid.UUID, *, lock: bool = False
    ) -> Customer | None:
        stmt = select(Customer).where(Customer.id == customer_id, Customer.organization_id == org)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def customers_by_ids(self, org: uuid.UUID, ids: Sequence[uuid.UUID]) -> list[Customer]:
        if not ids:
            return []
        result = await self.session.execute(
            select(Customer).where(Customer.organization_id == org, Customer.id.in_(ids))
        )
        return list(result.scalars())

    async def customer_by_pan(self, org: uuid.UUID, digest: str) -> Customer | None:
        result = await self.session.execute(
            select(Customer).where(
                Customer.organization_id == org,
                Customer.pan_hash == digest,
                Customer.archived_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def soft_matches(
        self,
        org: uuid.UUID,
        *,
        phone: str | None,
        email: str | None,
        exclude: uuid.UUID | None = None,
    ) -> list[Customer]:
        clauses = []
        if phone:
            clauses.append(Customer.phone_e164 == phone)
        if email:
            clauses.append(Customer.email == email)
        if not clauses:
            return []
        stmt = (
            select(Customer)
            .where(Customer.organization_id == org, Customer.archived_at.is_(None), or_(*clauses))
            .order_by(Customer.created_at)
            .limit(5)
        )
        if exclude is not None:
            stmt = stmt.where(Customer.id != exclude)
        return list((await self.session.execute(stmt)).scalars())

    async def add_customer(self, customer: Customer) -> Customer:
        self.session.add(customer)
        await self.session.flush()
        return customer

    def _customer_select(self, org: uuid.UUID, f: CustomerFilters) -> tuple[Select[Any], Any, Any]:
        live, docs = _live_units(), _doc_counts()
        stmt = (
            select(
                Customer,
                func.coalesce(live.c.units, 0).label("units"),
                func.coalesce(live.c.numbers, EMPTY_ARRAY).label("numbers"),
                func.coalesce(docs.c.docs, 0).label("docs"),
            )
            .outerjoin(live, live.c.customer_id == Customer.id)
            .outerjoin(docs, docs.c.customer_id == Customer.id)
        )
        return apply_customer_filters(stmt, org, f, live), live, docs

    async def list_customers(
        self, org: uuid.UUID, f: CustomerFilters, *, cursor: str | None, limit: int
    ) -> tuple[list[Row[Any]], str | None]:
        stmt, _, _ = self._customer_select(org, f)
        if cursor:
            created, ident = decode_cursor(cursor, 2)
            try:
                key = (datetime.fromisoformat(created), uuid.UUID(ident))
            except ValueError as exc:
                raise UnprocessableError("The page cursor is not valid.") from exc
            stmt = stmt.where(tuple_(Customer.created_at, Customer.id) < key)
        stmt = stmt.order_by(Customer.created_at.desc(), Customer.id.desc()).limit(limit + 1)
        rows = list((await self.session.execute(stmt)).all())
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1][0]
            next_cursor = encode_cursor(last.created_at.isoformat(), str(last.id))
        return rows, next_cursor

    async def stream_customers(self, org: uuid.UUID, f: CustomerFilters) -> AsyncIterator[Any]:
        stmt, _, _ = self._customer_select(org, f)
        stmt = stmt.order_by(Customer.created_at.desc(), Customer.id.desc())
        result = await self.session.stream(stmt.execution_options(yield_per=500))
        async for row in result:
            yield row

    async def customer_stats(self, org: uuid.UUID, f: CustomerFilters) -> Any:
        live = _live_units()
        stmt = (
            select(
                func.count().label("total"),
                func.count().filter(Customer.kyc_status == "pending").label("pending"),
                func.count().filter(Customer.kyc_status == "submitted").label("submitted"),
                func.count().filter(Customer.kyc_status == "verified").label("verified"),
                func.count().filter(Customer.kyc_status == "rejected").label("rejected"),
                func.count().filter(Customer.is_nri.is_(True)).label("nri"),
                func.count().filter(func.coalesce(live.c.units, 0) >= 2).label("multi"),
            )
            .select_from(Customer)
            .outerjoin(live, live.c.customer_id == Customer.id)
        )
        stmt = apply_customer_filters(stmt, org, f, live)
        return (await self.session.execute(stmt)).one()

    async def owned_units(self, org: uuid.UUID, customer_id: uuid.UUID) -> list[Any]:
        stmt = (
            select(
                Booking.id.label("booking_id"),
                Booking.project_id,
                Booking.booking_number,
                Booking.status.label("booking_status"),
                BookingParty.role,
                BookingParty.share_percent,
                Unit.number.label("unit_number"),
                Tower.name.label("tower"),
                Unit.floor,
                UnitType.name.label("unit_type"),
                Booking.agreement_value,
                Booking.booked_on,
            )
            .select_from(BookingParty)
            .join(Booking, Booking.id == BookingParty.booking_id)
            .join(Unit, Unit.id == Booking.unit_id)
            .join(Tower, Tower.id == Unit.tower_id)
            .join(UnitType, UnitType.id == Unit.unit_type_id)
            .where(BookingParty.customer_id == customer_id, BookingParty.organization_id == org)
            .order_by(Booking.booked_on.desc(), Booking.id.desc())
            .limit(100)
        )
        return list((await self.session.execute(stmt)).all())

    async def units_owned(self, org: uuid.UUID, customer_id: uuid.UUID) -> int:
        """Bookings that are not cancelled, the same rule as the directory's unit count."""
        count = await self.session.scalar(
            select(func.count(distinct(BookingParty.booking_id)))
            .join(Booking, Booking.id == BookingParty.booking_id)
            .where(
                BookingParty.customer_id == customer_id,
                BookingParty.organization_id == org,
                Booking.status != "cancelled",
            )
        )
        return int(count or 0)

    async def customer_has_live_booking(self, org: uuid.UUID, customer_id: uuid.UUID) -> bool:
        stmt = select(
            select(literal(1))
            .select_from(BookingParty)
            .join(Booking, Booking.id == BookingParty.booking_id)
            .where(
                BookingParty.customer_id == customer_id,
                BookingParty.organization_id == org,
                Booking.status != "cancelled",
            )
            .exists()
        )
        return bool(await self.session.scalar(stmt))

    # --- bookings ---------------------------------------------------------------------------

    async def get_booking(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID | None,
        booking_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> Booking | None:
        stmt = select(Booking).where(Booking.id == booking_id, Booking.organization_id == org)
        if project_id is not None:
            stmt = stmt.where(Booking.project_id == project_id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.session.execute(stmt)).scalar_one_or_none()

    def _booking_select(
        self, org: uuid.UUID, project_id: uuid.UUID, f: BookingFilters, *, extended: bool
    ) -> tuple[Select[Any], Any]:
        parties = _parties_agg()
        columns: list[Any] = [
            Booking.id,
            Booking.project_id,
            Booking.booking_number,
            Booking.status,
            Booking.booked_on,
            Booking.registered_on,
            Booking.agreement_value,
            Booking.aos_due_on,
            # Overdue: still booked, past the AOS date, and no Agreement of Sale dated yet.
            and_(
                Booking.status == "booked",
                Booking.aos_due_on < func.current_date(),
                BookingDetails.agreement_date.is_(None),
            ).label("aos_overdue"),
            Unit.id.label("unit_id"),
            Unit.number.label("unit_number"),
            Unit.floor.label("floor"),
            Unit.saleable_area.label("saleable_area"),
            Unit.tower_id.label("tower_id"),
            Tower.name.label("tower"),
            UnitType.name.label("unit_type"),
            func.coalesce(parties.c.primary_name, Booking.buyer_name).label("buyer_name"),
            func.coalesce(parties.c.primary_phone, Booking.buyer_phone_e164).label("buyer_phone"),
            parties.c.primary_id,
            func.coalesce(parties.c.co_owners, EMPTY_ARRAY).label("co_owners"),
            func.coalesce(parties.c.kyc_rank, 0).label("kyc_rank"),
            # The salesperson who made the booking, and the money received on it so far.
            literal_column(
                "(SELECT u.name FROM users u WHERE u.id = bookings.sales_executive_id)"
            ).label("sales_person"),
            literal_column(
                "(SELECT coalesce(sum(p.amount), 0::numeric(14,2)) FROM payments p"
                " WHERE p.booking_id = bookings.id AND p.organization_id = bookings.organization_id"
                " AND p.status = 'recorded')"
            ).label("amount_paid"),
        ]
        stmt = (
            select(*columns)
            .select_from(Booking)
            .join(
                Unit,
                and_(Unit.id == Booking.unit_id, Unit.organization_id == Booking.organization_id),
            )
            .join(Tower, Tower.id == Unit.tower_id)
            .join(UnitType, UnitType.id == Unit.unit_type_id)
            .outerjoin(parties, parties.c.booking_id == Booking.id)
            .outerjoin(BookingDetails, BookingDetails.booking_id == Booking.id)
            .where(Booking.organization_id == org, Booking.project_id == project_id)
        )
        if extended:
            parking = (
                select(
                    ParkingSlot.unit_id.label("unit_id"),
                    func.array_agg(
                        func.concat(ParkingArea.name, " #", cast(ParkingSlot.bay_number, String))
                    ).label("slots"),
                )
                .join(ParkingArea, ParkingArea.id == ParkingSlot.area_id)
                .where(ParkingSlot.unit_id.is_not(None))
                .group_by(ParkingSlot.unit_id)
                .subquery("parking")
            )
            stmt = stmt.add_columns(
                BookingDetails.agreement_no,
                BookingDetails.agreement_date,
                BookingDetails.registration_no,
                BookingDetails.stamp_duty,
                func.coalesce(BookingDetails.loan_status, "not_applied").label("loan_status"),
                BookingDetails.loan_bank,
                BookingDetails.loan_sanctioned_amount,
                BookingDetails.corpus_fund,
                BookingDetails.maintenance_deposit,
                BookingDetails.caution_deposit,
                BookingDetails.relationship_manager_id,
                literal_column(
                    "(SELECT u.name FROM users u"
                    " WHERE u.id = booking_details.relationship_manager_id)"
                ).label("relationship_manager"),
                BookingDetails.possession_date,
                func.coalesce(parking.c.slots, EMPTY_ARRAY).label("parking_slots"),
                Booking.parking_type.label("parking_type"),
                Booking.parking_level.label("parking_level"),
                Booking.parking_size.label("parking_size"),
                Booking.parking_slots.label("parking_bays"),
                Booking.parking_amount.label("parking_amount"),
                cast(LeadSource.name, String).label("lead_source"),
                cast(LeadSubSource.name, String).label("lead_sub_source"),
                cast(OpportunityStage.name, String).label("stage"),
            )
            stmt = (
                stmt.outerjoin(parking, parking.c.unit_id == Booking.unit_id)
                .outerjoin(Lead, Lead.id == Booking.lead_id)
                .outerjoin(LeadSource, LeadSource.id == Lead.source_id)
                .outerjoin(LeadSubSource, LeadSubSource.id == Lead.sub_source_id)
                .outerjoin(Opportunity, Opportunity.lead_id == Lead.id)
                .outerjoin(OpportunityStage, OpportunityStage.id == Opportunity.stage_id)
            )
        if f.status:
            stmt = stmt.where(Booking.status.in_(f.status))
        if f.tower_id:
            stmt = stmt.where(Unit.tower_id.in_(f.tower_id))
        if f.document:
            stmt = stmt.where(_has_document(f.document))
        if f.floor:
            stmt = stmt.where(Unit.floor.in_(f.floor))
        if f.crm_executive_id:
            stmt = stmt.where(BookingDetails.relationship_manager_id.in_(f.crm_executive_id))
        if f.unit_type_id:
            stmt = stmt.where(Unit.unit_type_id.in_(f.unit_type_id))
        if f.kyc_status:
            ranks = [KYC_ORDER.index(s) for s in f.kyc_status]
            stmt = stmt.where(func.coalesce(parties.c.kyc_rank, 0).in_(ranks))
        if f.loan_status:
            stmt = stmt.where(
                func.coalesce(BookingDetails.loan_status, "not_applied").in_(f.loan_status)
            )
        if f.customer_id is not None:
            stmt = stmt.where(
                select(literal(1))
                .where(
                    BookingParty.booking_id == Booking.id,
                    BookingParty.customer_id == f.customer_id,
                )
                .exists()
            )
        if f.q:
            like = _like(f.q)
            stmt = stmt.where(
                or_(
                    Unit.number.ilike(like, escape="\\"),
                    Booking.buyer_name.ilike(like, escape="\\"),
                    parties.c.primary_name.ilike(like, escape="\\"),
                    cast(Booking.booking_number, String) == f.q,
                )
            )
        return stmt, parties

    async def list_booking_rows(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        f: BookingFilters,
        *,
        extended: bool,
        cursor: str | None,
        limit: int,
    ) -> BookingRows:
        stmt, parties = self._booking_select(org, project_id, f, extended=extended)
        if cursor:
            value, last_id = decode_sort_cursor(f.sort, cursor)
            stmt = stmt.where(_after(f.sort, parties, value, last_id))
        stmt = stmt.order_by(*_sort_columns(f.sort, parties)).limit(limit + 1)
        rows = list((await self.session.execute(stmt)).all())
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            next_cursor = encode_sort_cursor(f.sort, rows[-1])
        return BookingRows(rows, next_cursor)

    async def stream_booking_rows(
        self, org: uuid.UUID, project_id: uuid.UUID, f: BookingFilters, *, extended: bool
    ) -> AsyncIterator[Any]:
        stmt, parties = self._booking_select(org, project_id, f, extended=extended)
        stmt = stmt.order_by(*_sort_columns(f.sort, parties))
        result = await self.session.stream(stmt.execution_options(yield_per=500))
        async for row in result:
            yield row

    async def get_booking_row(
        self, org: uuid.UUID, project_id: uuid.UUID, booking_id: uuid.UUID, *, extended: bool
    ) -> Any:
        stmt, _ = self._booking_select(org, project_id, BookingFilters(), extended=extended)
        return (await self.session.execute(stmt.where(Booking.id == booking_id))).first()

    async def booking_stats(
        self, org: uuid.UUID, project_id: uuid.UUID, f: BookingFilters, *, extended: bool
    ) -> dict[str, dict[str, int]]:
        """Counts by status, by tower and (extended) by loan status, in one grouped query."""
        base, _ = self._booking_select(org, project_id, f, extended=False)
        groups: list[Any] = [Booking.status, Tower.name]
        if extended:
            # a literal, not a bound value: GROUP BY must see the very same expression
            groups.append(
                func.coalesce(BookingDetails.loan_status, literal_column("'not_applied'"))
            )
        stmt = base.with_only_columns(
            *groups,
            *[func.grouping(g) for g in groups],
            func.count(),
        ).group_by(func.grouping_sets(*groups))
        out: dict[str, dict[str, int]] = {"status": {}, "tower": {}}
        if extended:
            out["loan"] = {}
        names = ["status", "tower", "loan"][: len(groups)]
        for row in (await self.session.execute(stmt)).all():
            values, flags, count = row[: len(groups)], row[len(groups) : -1], row[-1]
            for name, value, flag in zip(names, values, flags, strict=True):
                if flag == 0:  # this row is the grouping by that column
                    out[name][str(value)] = int(count)
        return out

    async def document_counts(
        self, org: uuid.UUID, project_id: uuid.UUID, f: BookingFilters
    ) -> dict[str, int]:
        """How many of the filtered bookings have a signed agreement, and a sale deed, on file."""
        base, _ = self._booking_select(
            org, project_id, replace(f, document=()), extended=f.uses_extended
        )
        ids = base.with_only_columns(Booking.id).subquery()
        out: dict[str, int] = {}
        for doc_type in ("agreement_signed", "sale_deed"):
            count = await self.session.scalar(
                select(func.count())
                .select_from(Booking)
                .where(Booking.id.in_(select(ids.c.id)), _has_document([doc_type]))
            )
            out[doc_type] = int(count or 0)
        return out

    # --- dues: what each unit owes ------------------------------------------------------------

    async def dues(
        self,
        org: uuid.UUID,
        project_id: uuid.UUID,
        *,
        overdue: bool,
        q: str | None,
        tower_ids: Sequence[uuid.UUID],
        limit: int,
        offset: int,
    ) -> tuple[Sequence[Row[Any]], int]:
        """Per unit with a live booking: the unpaid demand invoices that are past their due date
        (``overdue``) or still coming up, what is outstanding on them and the oldest due date. The
        project's own calendar decides what "today" is."""
        today = (
            "(now() AT TIME ZONE (SELECT p.timezone FROM projects p WHERE p.id = :project))::date"
        )
        where = (
            "i.organization_id = :org AND i.project_id = :project AND i.voided_at IS NULL "
            "AND i.received_amount < i.total_amount AND b.status <> 'cancelled' "
            f"AND i.due_date {'<' if overdue else '>='} {today} "
            "AND (CAST(:q AS text) IS NULL OR u.number ILIKE CAST(:q AS text) ESCAPE '\\') "
            "AND (cardinality(CAST(:towers AS uuid[])) = 0 "
            "OR u.tower_id = ANY(CAST(:towers AS uuid[])))"
        )
        pattern = None
        if q and q.strip():
            escaped = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped}%"
        params = {
            "org": org,
            "project": project_id,
            "q": pattern,
            "towers": list(tower_ids),
            "limit": limit,
            "offset": offset,
        }
        joins = (
            "FROM invoices i "
            "JOIN bookings b ON b.id = i.booking_id AND b.organization_id = i.organization_id "
            "JOIN units u ON u.id = b.unit_id AND u.organization_id = b.organization_id "
            "JOIN towers t ON t.id = u.tower_id"
        )
        total = await self.session.scalar(
            text(
                f"SELECT count(*) FROM (SELECT 1 {joins} WHERE {where} GROUP BY b.id) x"  # noqa: S608
            ),
            params,
        )
        rows = await self.session.execute(
            text(f"""
                SELECT b.id AS booking_id, b.booking_number, u.number AS unit_number,
                  t.name AS tower, u.floor,
                  coalesce(
                    (SELECT c.full_name FROM booking_parties bp
                       JOIN customers c ON c.id = bp.customer_id
                      WHERE bp.booking_id = b.id AND bp.role = 'primary' LIMIT 1),
                    b.buyer_name) AS owner_name,
                  count(i.id) AS invoices,
                  sum(i.total_amount - i.received_amount) AS outstanding,
                  min(i.due_date) AS oldest_due,
                  {today} AS today
                {joins}
                WHERE {where}
                GROUP BY b.id, b.booking_number, u.number, t.name, u.floor, u.id
                ORDER BY min(i.due_date), u.number
                LIMIT :limit OFFSET :offset
            """),  # noqa: S608  (fixed fragments; every value is a bound parameter)
            params,
        )
        return rows.all(), int(total or 0)

    # --- buyers -----------------------------------------------------------------------------

    async def parties(self, org: uuid.UUID, booking_id: uuid.UUID) -> list[Any]:
        stmt = (
            select(
                Customer.id.label("customer_id"),
                Customer.full_name,
                Customer.phone_e164.label("phone"),
                Customer.email,
                Customer.kyc_status,
                Customer.pan_last4,
                BookingParty.role,
                BookingParty.share_percent,
            )
            .join(Customer, Customer.id == BookingParty.customer_id)
            .where(BookingParty.booking_id == booking_id, BookingParty.organization_id == org)
            .order_by(case((BookingParty.role == "primary", 0), else_=1), Customer.full_name)
        )
        return list((await self.session.execute(stmt)).all())

    async def primary_customer_id(self, org: uuid.UUID, booking_id: uuid.UUID) -> uuid.UUID | None:
        return await self.session.scalar(
            select(BookingParty.customer_id).where(
                BookingParty.booking_id == booking_id,
                BookingParty.organization_id == org,
                BookingParty.role == "primary",
            )
        )

    async def replace_parties(
        self,
        org: uuid.UUID,
        booking_id: uuid.UUID,
        parties: Sequence[tuple[uuid.UUID, str, Decimal | None]],
    ) -> None:
        await self.session.execute(
            delete(BookingParty).where(
                BookingParty.booking_id == booking_id, BookingParty.organization_id == org
            )
        )
        self.session.add_all(
            BookingParty(
                organization_id=org,
                booking_id=booking_id,
                customer_id=customer_id,
                role=role,
                share_percent=share,
            )
            for customer_id, role, share in parties
        )
        await self.session.flush()

    # --- extended details -------------------------------------------------------------------

    async def get_details(
        self, org: uuid.UUID, booking_id: uuid.UUID, *, lock: bool = False
    ) -> BookingDetails | None:
        stmt = select(BookingDetails).where(
            BookingDetails.booking_id == booking_id, BookingDetails.organization_id == org
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def add_details(self, details: BookingDetails) -> BookingDetails:
        self.session.add(details)
        await self.session.flush()
        return details

    async def details_view(
        self, org: uuid.UUID, project_id: uuid.UUID, booking_id: uuid.UUID
    ) -> Any:
        row = await self.get_booking_row(org, project_id, booking_id, extended=True)
        return row

    async def details_version(self, org: uuid.UUID, booking_id: uuid.UUID) -> int:
        version = await self.session.scalar(
            select(BookingDetails.version).where(
                BookingDetails.booking_id == booking_id, BookingDetails.organization_id == org
            )
        )
        return int(version or 0)

    # --- documents --------------------------------------------------------------------------

    async def add_document(self, document: Document) -> Document:
        self.session.add(document)
        await self.session.flush()
        return document

    async def get_document(
        self, org: uuid.UUID, document_id: uuid.UUID, *, lock: bool = False
    ) -> Document | None:
        stmt = select(Document).where(Document.id == document_id, Document.organization_id == org)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def list_documents(
        self,
        org: uuid.UUID,
        *,
        customer_id: uuid.UUID | None,
        booking_id: uuid.UUID | None,
        history: bool,
        limit: int = 100,
    ) -> list[Document]:
        stmt = select(Document).where(
            Document.organization_id == org, Document.deleted_at.is_(None)
        )
        if customer_id is not None:
            stmt = stmt.where(Document.customer_id == customer_id)
        if booking_id is not None:
            stmt = stmt.where(Document.booking_id == booking_id)
        if not history:
            stmt = stmt.where(Document.replaced_by.is_(None))
        stmt = stmt.order_by(Document.created_at.desc(), Document.id.desc()).limit(limit)
        return list((await self.session.execute(stmt)).scalars())

    async def page_documents(
        self,
        org: uuid.UUID,
        *,
        customer_id: uuid.UUID | None,
        booking_id: uuid.UUID | None,
        history: bool,
        cursor: str | None,
        limit: int,
        project_id: uuid.UUID | None = None,
        types: Sequence[str] | None = None,
        not_types: Sequence[str] | None = None,
        unit_id: uuid.UUID | None = None,
    ) -> tuple[list[Document], str | None]:
        stmt = select(Document).where(
            Document.organization_id == org, Document.deleted_at.is_(None)
        )
        if customer_id is not None:
            stmt = stmt.where(Document.customer_id == customer_id)
        if booking_id is not None:
            stmt = stmt.where(Document.booking_id == booking_id)
        if project_id is not None:
            stmt = stmt.where(Document.project_id == project_id)
        if unit_id is not None:
            stmt = stmt.where(Document.unit_id == unit_id)
        if types:
            stmt = stmt.where(Document.doc_type.in_(types))
        if not_types:
            stmt = stmt.where(Document.doc_type.not_in(not_types))
        if not history:
            stmt = stmt.where(Document.replaced_by.is_(None))
        if cursor:
            created, ident = decode_cursor(cursor, 2)
            try:
                key = (datetime.fromisoformat(created), uuid.UUID(ident))
            except ValueError as exc:
                raise UnprocessableError("The page cursor is not valid.") from exc
            stmt = stmt.where(tuple_(Document.created_at, Document.id) < key)
        stmt = stmt.order_by(Document.created_at.desc(), Document.id.desc()).limit(limit + 1)
        docs = list((await self.session.execute(stmt)).scalars())
        next_cursor = None
        if len(docs) > limit:
            docs = docs[:limit]
            next_cursor = encode_cursor(docs[-1].created_at.isoformat(), str(docs[-1].id))
        return docs, next_cursor

    async def delete_customer_documents(
        self, org: uuid.UUID, customer_id: uuid.UUID, when: datetime
    ) -> None:
        await self.session.execute(
            update(Document)
            .where(
                Document.organization_id == org,
                Document.customer_id == customer_id,
                Document.deleted_at.is_(None),
            )
            .values(deleted_at=when)
        )

    async def is_signed_copy(self, org: uuid.UUID, document_id: uuid.UUID) -> bool:
        found = await self.session.scalar(
            select(Contract.id)
            .where(Contract.organization_id == org, Contract.signed_document_id == document_id)
            .limit(1)
        )
        return found is not None

    async def kyc_uploaders(self, org: uuid.UUID, customer_id: uuid.UUID) -> set[uuid.UUID]:
        rows = await self.session.execute(
            select(Document.uploaded_by)
            .distinct()
            .where(
                Document.organization_id == org,
                Document.customer_id == customer_id,
                Document.doc_type.like("kyc\\_%", escape="\\"),
                Document.deleted_at.is_(None),
                Document.replaced_by.is_(None),
                Document.uploaded_by.is_not(None),
            )
        )
        return {r[0] for r in rows if r[0] is not None}

    async def documents_to_purge(self, limit: int) -> list[Any]:
        """Soft-deleted documents whose file is still to be removed (a bounded batch)."""
        stmt = (
            select(Document.id, Document.storage_key)
            .where(Document.deleted_at.is_not(None))
            .order_by(Document.deleted_at)
            .limit(limit)
        )
        return list((await self.session.execute(stmt)).all())

    async def documents_to_scan(self, limit: int) -> list[Any]:
        stmt = (
            select(Document.id, Document.storage_key)
            .where(Document.scan_status == "pending", Document.deleted_at.is_(None))
            .order_by(Document.created_at)
            .limit(limit)
        )
        return list((await self.session.execute(stmt)).all())

    async def set_scan_status(self, document_id: uuid.UUID, status: str) -> None:
        await self.session.execute(
            update(Document).where(Document.id == document_id).values(scan_status=status)
        )

    # --- contract templates and contracts ---------------------------------------------------

    async def list_templates(
        self, org: uuid.UUID, project_id: uuid.UUID, *, all_versions: bool
    ) -> list[ContractTemplate]:
        stmt = select(ContractTemplate).where(
            ContractTemplate.organization_id == org, ContractTemplate.project_id == project_id
        )
        if not all_versions:
            stmt = stmt.where(ContractTemplate.is_active)
        stmt = stmt.order_by(ContractTemplate.name, ContractTemplate.version.desc()).limit(200)
        return list((await self.session.execute(stmt)).scalars())

    async def get_template(
        self, org: uuid.UUID, template_id: uuid.UUID, *, lock: bool = False
    ) -> ContractTemplate | None:
        stmt = select(ContractTemplate).where(
            ContractTemplate.id == template_id, ContractTemplate.organization_id == org
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def active_template(
        self, org: uuid.UUID, project_id: uuid.UUID
    ) -> ContractTemplate | None:
        stmt = (
            select(ContractTemplate)
            .where(
                ContractTemplate.organization_id == org,
                ContractTemplate.project_id == project_id,
                ContractTemplate.is_active,
            )
            .order_by(ContractTemplate.created_at.desc())
            .limit(1)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def next_template_version(self, org: uuid.UUID, project_id: uuid.UUID, name: str) -> int:
        current = await self.session.scalar(
            select(func.max(ContractTemplate.version)).where(
                ContractTemplate.organization_id == org,
                ContractTemplate.project_id == project_id,
                ContractTemplate.name == name,
            )
        )
        return int(current or 0) + 1

    async def deactivate_templates(self, org: uuid.UUID, project_id: uuid.UUID, name: str) -> None:
        await self.session.execute(
            update(ContractTemplate)
            .where(
                ContractTemplate.organization_id == org,
                ContractTemplate.project_id == project_id,
                ContractTemplate.name == name,
                ContractTemplate.is_active,
            )
            .values(is_active=False)
        )

    async def add_template(self, template: ContractTemplate) -> ContractTemplate:
        self.session.add(template)
        await self.session.flush()
        return template

    async def contracts_for_booking(self, org: uuid.UUID, booking_id: uuid.UUID) -> list[Any]:
        stmt = (
            select(
                Contract.id,
                Contract.booking_id,
                Contract.template_id,
                ContractTemplate.name.label("template_name"),
                ContractTemplate.version.label("template_version"),
                Contract.generation,
                Contract.signed_document_id,
                Contract.generated_by,
                Contract.generated_at,
            )
            .join(ContractTemplate, ContractTemplate.id == Contract.template_id)
            .where(Contract.booking_id == booking_id, Contract.organization_id == org)
            .order_by(Contract.generation.desc())
            .limit(50)
        )
        return list((await self.session.execute(stmt)).all())

    async def get_contract(
        self, org: uuid.UUID, contract_id: uuid.UUID, *, lock: bool = False
    ) -> Contract | None:
        stmt = select(Contract).where(Contract.id == contract_id, Contract.organization_id == org)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def latest_contract(self, org: uuid.UUID, booking_id: uuid.UUID) -> Contract | None:
        stmt = (
            select(Contract)
            .where(Contract.booking_id == booking_id, Contract.organization_id == org)
            .order_by(Contract.generation.desc())
            .limit(1)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def add_contract(self, contract: Contract) -> Contract:
        self.session.add(contract)
        await self.session.flush()
        return contract

    async def template_label(self, org: uuid.UUID, template_id: uuid.UUID) -> Any:
        result = await self.session.execute(
            select(ContractTemplate.name, ContractTemplate.version).where(
                ContractTemplate.id == template_id, ContractTemplate.organization_id == org
            )
        )
        return result.first()

    async def render_context(self, org: uuid.UUID, booking_id: uuid.UUID) -> Any:
        stmt = (
            select(
                Booking.booking_number,
                Booking.booked_on,
                Booking.agreement_value,
                Booking.gst_rate,
                Booking.parking_type,
                Booking.parking_level,
                Booking.parking_size,
                Booking.parking_slots,
                Unit.number.label("unit_number"),
                Unit.floor,
                Unit.saleable_area,
                Unit.carpet_area,
                Unit.balcony_area,
                Unit.walls_area,
                Unit.common_area,
                Unit.land_share,
                Tower.name.label("tower"),
                UnitType.name.label("unit_type"),
                Project.name.label("project_name"),
                BookingDetails.agreement_date,
                BookingDetails.agreement_no,
                BookingDetails.corpus_fund,
                BookingDetails.maintenance_deposit,
            )
            .select_from(Booking)
            .join(Unit, Unit.id == Booking.unit_id)
            .join(Tower, Tower.id == Unit.tower_id)
            .join(UnitType, UnitType.id == Unit.unit_type_id)
            .join(Project, Project.id == Booking.project_id)
            .outerjoin(BookingDetails, BookingDetails.booking_id == Booking.id)
            .where(Booking.id == booking_id, Booking.organization_id == org)
        )
        return (await self.session.execute(stmt)).first()

    async def contract_people(self, org: uuid.UUID, booking_id: uuid.UUID) -> list[Customer]:
        """The booking's buyers as customers, the primary first, for the Agreement of Sale."""
        stmt = (
            select(Customer)
            .join(BookingParty, BookingParty.customer_id == Customer.id)
            .where(BookingParty.booking_id == booking_id, BookingParty.organization_id == org)
            .order_by(case((BookingParty.role == "primary", 0), else_=1), Customer.full_name)
        )
        return list((await self.session.scalars(stmt)).all())

    async def gst_amount(self, org: uuid.UUID, booking_id: uuid.UUID) -> Decimal:
        """The GST in the booking's agreement value: its charge line named "GST (...)"."""
        found = await self.session.scalar(
            select(func.coalesce(func.sum(ChargeLine.amount), 0)).where(
                ChargeLine.booking_id == booking_id,
                ChargeLine.organization_id == org,
                ChargeLine.name.like("GST (%"),
            )
        )
        return Decimal(found or 0)

    async def booking_receipts(self, org: uuid.UUID, booking_id: uuid.UUID) -> list[Any]:
        """The money recorded against the booking, oldest first (the AOS lists it)."""
        rows = await self.session.execute(
            text(
                "SELECT amount, mode, reference, drawee_bank, instrument_date, received_on "
                "FROM payments WHERE booking_id = :b AND organization_id = :o "
                "AND status = 'recorded' ORDER BY received_on, created_at"
            ),
            {"b": booking_id, "o": org},
        )
        return list(rows.all())

    async def booking_schedule(self, org: uuid.UUID, booking_id: uuid.UUID) -> list[Any]:
        """The booking's payment schedule (its milestones), in order."""
        rows = await self.session.execute(
            text(
                "SELECT seq, name, percent, amount FROM booking_milestones "
                "WHERE booking_id = :b AND organization_id = :o ORDER BY seq"
            ),
            {"b": booking_id, "o": org},
        )
        return list(rows.all())


def now() -> datetime:
    return datetime.now(UTC)
