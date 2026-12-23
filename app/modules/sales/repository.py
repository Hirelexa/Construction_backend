"""Data access only: no business rules, no commits.

Every method takes the organization (and the project) and filters on it. Row level security is a
second wall behind this one. The read paths select columns (projections) and join names in the same
query, so a list of 100 bookings is one query and the board is one query using a window function,
not one per stage. ``apply_opportunity_filters`` and ``apply_booking_filters`` are the one filter
for their lists, stats and bulk actions.
"""

import base64
import binascii
import hashlib
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import (
    Date as SADate,
)
from sqlalchemy import (
    Numeric,
    Select,
    String,
    Uuid,
    and_,
    column,
    delete,
    func,
    or_,
    select,
    table,
    text,
    tuple_,
    update,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.errors import UnprocessableError
from app.modules.sales.models import (
    Booking,
    BookingDraft,
    BookingEvent,
    ChargeLine,
    CostSheet,
    Opportunity,
    OpportunityStage,
    OpportunityStageHistory,
    SalesCounter,
    SiteVisit,
)

# Tables owned by other modules are read through thin constructs, never their models.
USERS = table(
    "users",
    column("id", Uuid),
    column("name", String),
    column("status", String),
    column("organization_id", Uuid),
)
PROJECTS = table("projects", column("id", Uuid), column("organization_id", Uuid))
LEADS = table(
    "leads",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("lead_number", String),
    column("first_name", String),
    column("last_name", String),
    column("owner_id", Uuid),
    column("created_by", Uuid),
    column("status", String),
    column("rating", String),
)
UNITS = table(
    "units",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("project_id", Uuid),
    column("tower_id", Uuid),
    column("unit_type_id", Uuid),
    column("number", String),
)
TOWERS = table(
    "towers", column("id", Uuid), column("organization_id", Uuid), column("name", String)
)
PAYMENTS = table(
    "payments",
    column("organization_id", Uuid),
    column("booking_id", Uuid),
    column("amount", Numeric),
    column("status", String),
)
IDEMPOTENCY = table(
    "idempotency_keys",
    column("key", String),
    column("request_hash", String),
    column("response_code", String),
    column("response_body", String),
    column("created_at", SADate),
)
# idempotency_keys.key is String(100) (app.modules.auth.models.IdempotencyKey).
IDEMPOTENCY_KEY_LENGTH = 100

DEFAULT_STAGES: tuple[tuple[str, str, int], ...] = (
    ("Opportunity Created", "open", 10),
    ("Site Visit Scheduled", "open", 20),
    ("Site Visit Completed", "open", 30),
    ("Revisit Scheduled", "open", 40),
    ("Unit Shortlisted", "open", 50),
    ("Cost Sheet Shared", "open", 60),
    ("Negotiation", "open", 70),
    ("Discount Approval Pending", "open", 80),
    ("Financial Qualification", "open", 90),
    ("Final Unit Confirmed", "open", 100),
    ("Booking Request Submitted", "open", 110),
    ("Booked", "won", 120),
    ("Lost", "lost", 130),
)


@dataclass(frozen=True)
class Viewer:
    """Who is looking. Without ``see_all`` a person sees what they own or created."""

    user_id: uuid.UUID
    see_all: bool


def _owned(viewer: Viewer, *columns: Any) -> Any:
    return or_(*[c == viewer.user_id for c in columns])


def encode_cursor(stamp: Any, row_id: uuid.UUID) -> str:
    raw = f"{stamp.isoformat()}|{row_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[Any, uuid.UUID]:
    """(date or datetime, id). The stamp keeps the type it was written with."""
    try:
        raw = base64.urlsafe_b64decode((cursor + "=" * (-len(cursor) % 4)).encode()).decode()
        stamp, ident = raw.split("|")
        parsed: Any
        if "T" in stamp:
            parsed = datetime.fromisoformat(stamp)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
        else:
            parsed = date.fromisoformat(stamp)
        return parsed, uuid.UUID(ident)
    except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise UnprocessableError("The cursor is not valid.") from exc


def number(prefix: str, value: int | str) -> str:
    return f"{prefix}-{int(value):06d}"


def cast_text(column_: Any) -> Any:
    """A number column as text, for a search by the digits of its readable number."""
    return sql_cast(column_, String)


def _like(value: str) -> str:
    return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


# --- filters ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class OpportunityFilters:
    ids: Sequence[uuid.UUID] = field(default_factory=tuple)
    stage_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    outcome: Sequence[str] = field(default_factory=tuple)
    owner_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    unit_type_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    created_from: datetime | None = None
    created_to: datetime | None = None
    q: str | None = None


def apply_opportunity_filters(
    statement: Select[Any], f: OpportunityFilters, viewer: Viewer
) -> Select[Any]:
    """The one filter, with who may see which opportunity (own and created, unless view_all)."""
    if not viewer.see_all:
        statement = statement.where(_owned(viewer, Opportunity.owner_id, Opportunity.created_by))
    if f.ids:
        statement = statement.where(Opportunity.id.in_(f.ids))
    if f.stage_id:
        statement = statement.where(Opportunity.stage_id.in_(f.stage_id))
    if f.outcome:
        statement = statement.where(Opportunity.outcome.in_(f.outcome))
    if f.owner_id:
        statement = statement.where(Opportunity.owner_id.in_(f.owner_id))
    if f.unit_type_id:
        statement = statement.where(Opportunity.unit_type_id.in_(f.unit_type_id))
    if f.created_from:
        statement = statement.where(Opportunity.created_at >= f.created_from)
    if f.created_to:
        statement = statement.where(Opportunity.created_at <= f.created_to)
    if f.q:
        clauses = [(LEADS.c.first_name + " " + LEADS.c.last_name).ilike(_like(f.q), escape="\\")]
        digits = "".join(ch for ch in f.q if ch.isdigit())
        if digits:
            clauses.append(cast_text(LEADS.c.lead_number).like(f"%{digits.lstrip('0') or '0'}"))
        statement = statement.where(or_(*clauses))
    return statement


@dataclass(frozen=True)
class BookingFilters:
    ids: Sequence[uuid.UUID] = field(default_factory=tuple)
    status: Sequence[str] = field(default_factory=tuple)
    tower_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    unit_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    sales_executive_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    lead_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    booked_from: date | None = None
    booked_to: date | None = None
    q: str | None = None


def apply_booking_filters(statement: Select[Any], f: BookingFilters, viewer: Viewer) -> Select[Any]:
    """The one filter. A user with only ``sales:view`` sees only their own bookings."""
    if not viewer.see_all:
        statement = statement.where(_owned(viewer, Booking.sales_executive_id, Booking.created_by))
    if f.ids:
        statement = statement.where(Booking.id.in_(f.ids))
    if f.status:
        statement = statement.where(Booking.status.in_(f.status))
    if f.tower_id:
        statement = statement.where(UNITS.c.tower_id.in_(f.tower_id))
    if f.unit_id:
        statement = statement.where(Booking.unit_id.in_(f.unit_id))
    if f.sales_executive_id:
        statement = statement.where(Booking.sales_executive_id.in_(f.sales_executive_id))
    if f.lead_id:
        statement = statement.where(Booking.lead_id.in_(f.lead_id))
    if f.booked_from:
        statement = statement.where(Booking.booked_on >= f.booked_from)
    if f.booked_to:
        statement = statement.where(Booking.booked_on <= f.booked_to)
    if f.q:
        term = f.q.strip()
        digits = "".join(ch for ch in term if ch.isdigit())
        clauses = [Booking.buyer_name.ilike(_like(term), escape="\\")]
        if digits:
            clauses.append(Booking.buyer_phone_e164.like(f"%{digits}%"))
            clauses.append(cast_text(Booking.booking_number).like(f"%{digits.lstrip('0') or '0'}"))
        statement = statement.where(or_(*clauses))
    return statement


# --- projections ------------------------------------------------------------------------------

_OPPORTUNITY_COLUMNS = (
    Opportunity.id,
    Opportunity.opportunity_number,
    Opportunity.lead_id,
    LEADS.c.lead_number.label("lead_number"),
    (LEADS.c.first_name + " " + LEADS.c.last_name).label("lead_name"),
    Opportunity.stage_id,
    OpportunityStage.name.label("stage_name"),
    Opportunity.outcome,
    Opportunity.owner_id,
    USERS.c.name.label("owner_name"),
    Opportunity.unit_type_id,
    Opportunity.unit_id,
    UNITS.c.number.label("unit_number"),
    Opportunity.expected_value,
    Opportunity.expected_close_date,
    Opportunity.created_at,
)

# The money received on a booking: its recorded payments, as the owners' booking list counts it.
_AMOUNT_PAID = (
    select(func.coalesce(func.sum(PAYMENTS.c.amount), 0))
    .where(
        PAYMENTS.c.booking_id == Booking.id,
        PAYMENTS.c.organization_id == Booking.organization_id,
        PAYMENTS.c.status == "recorded",
    )
    .correlate(Booking)
    .scalar_subquery()
)

_BOOKING_COLUMNS = (
    Booking.id,
    Booking.booking_number,
    Booking.status,
    Booking.booked_on,
    Booking.unit_id,
    UNITS.c.number.label("unit_number"),
    TOWERS.c.name.label("tower_name"),
    Booking.lead_id,
    Booking.buyer_name,
    Booking.sales_executive_id,
    USERS.c.name.label("sales_executive_name"),
    Booking.agreement_value,
    Booking.token_amount,
    _AMOUNT_PAID.label("amount_paid"),
    Booking.registered_on,
    Booking.booking_approval_status,
)


def _opportunity_select(columns: Sequence[Any] = _OPPORTUNITY_COLUMNS) -> Select[Any]:
    return (
        select(*columns)
        .select_from(Opportunity)
        .join(
            LEADS,
            and_(
                LEADS.c.id == Opportunity.lead_id,
                LEADS.c.organization_id == Opportunity.organization_id,
            ),
        )
        .join(
            OpportunityStage,
            and_(
                OpportunityStage.id == Opportunity.stage_id,
                OpportunityStage.organization_id == Opportunity.organization_id,
            ),
        )
        .outerjoin(
            USERS,
            and_(
                USERS.c.id == Opportunity.owner_id,
                USERS.c.organization_id == Opportunity.organization_id,
            ),
        )
        .outerjoin(
            UNITS,
            and_(
                UNITS.c.id == Opportunity.unit_id,
                UNITS.c.organization_id == Opportunity.organization_id,
            ),
        )
    )


def _booking_select(columns: Sequence[Any] = _BOOKING_COLUMNS) -> Select[Any]:
    return (
        select(*columns)
        .select_from(Booking)
        .join(
            UNITS,
            and_(UNITS.c.id == Booking.unit_id, UNITS.c.organization_id == Booking.organization_id),
        )
        .join(
            TOWERS,
            and_(
                TOWERS.c.id == UNITS.c.tower_id, TOWERS.c.organization_id == UNITS.c.organization_id
            ),
        )
        .outerjoin(
            USERS,
            and_(
                USERS.c.id == Booking.sales_executive_id,
                USERS.c.organization_id == Booking.organization_id,
            ),
        )
    )


class SalesRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- small lookups -------------------------------------------------------------------------

    async def project_exists(self, org: uuid.UUID, project: uuid.UUID) -> bool:
        found = await self.session.scalar(
            select(PROJECTS.c.id).where(PROJECTS.c.id == project, PROJECTS.c.organization_id == org)
        )
        return found is not None

    async def active_user_ids(self, org: uuid.UUID, ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        if not ids:
            return set()
        return set(
            await self.session.scalars(
                select(USERS.c.id).where(
                    USERS.c.organization_id == org, USERS.c.id.in_(ids), USERS.c.status == "active"
                )
            )
        )

    async def user_name(self, org: uuid.UUID, user_id: uuid.UUID) -> str | None:
        return await self.session.scalar(
            select(USERS.c.name).where(USERS.c.id == user_id, USERS.c.organization_id == org)
        )

    async def lead_number(self, org: uuid.UUID, lead_id: uuid.UUID) -> str | None:
        value = await self.session.scalar(
            select(LEADS.c.lead_number).where(LEADS.c.id == lead_id, LEADS.c.organization_id == org)
        )
        return None if value is None else number("LD", value)

    async def unit_in_project(self, org: uuid.UUID, project: uuid.UUID, unit_id: uuid.UUID) -> bool:
        found = await self.session.scalar(
            select(UNITS.c.id).where(
                UNITS.c.id == unit_id, UNITS.c.organization_id == org, UNITS.c.project_id == project
            )
        )
        return found is not None

    async def unit_type_in_org(
        self, org: uuid.UUID, project: uuid.UUID, type_id: uuid.UUID
    ) -> bool:
        found = await self.session.scalar(
            text(
                "SELECT 1 FROM unit_types "
                "WHERE id = :t AND organization_id = :o AND project_id = :p"
            ),
            {"t": type_id, "o": org, "p": project},
        )
        return found is not None

    async def unit_labels(
        self, org: uuid.UUID, ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, tuple[str, str]]:
        """unit id -> (number, tower name)."""
        if not ids:
            return {}
        rows = await self.session.execute(
            select(UNITS.c.id, UNITS.c.number, TOWERS.c.name)
            .join(TOWERS, TOWERS.c.id == UNITS.c.tower_id)
            .where(UNITS.c.organization_id == org, UNITS.c.id.in_(ids))
        )
        return {r[0]: (r[1], r[2]) for r in rows}

    # --- numbering -----------------------------------------------------------------------------

    async def open_opportunity_for_lead(
        self, org: uuid.UUID, project: uuid.UUID, lead_id: uuid.UUID
    ) -> Opportunity | None:
        """The open opportunity a site visit already started for the lead, if any."""
        return await self.session.scalar(
            select(Opportunity).where(
                Opportunity.organization_id == org,
                Opportunity.project_id == project,
                Opportunity.lead_id == lead_id,
                Opportunity.outcome == "open",
            )
        )

    async def next_number(self, org: uuid.UUID, project: uuid.UUID, kind: str) -> int:
        """One atomic upsert per project and kind: two people never get the same number."""
        upsert = (
            pg_insert(SalesCounter)
            .values(project_id=project, organization_id=org, kind=kind, last_number=1)
            .on_conflict_do_update(
                index_elements=[SalesCounter.project_id, SalesCounter.kind],
                set_={"last_number": SalesCounter.last_number + 1},
            )
            .returning(SalesCounter.last_number)
        )
        return int(await self.session.scalar(upsert) or 0)

    # --- stages --------------------------------------------------------------------------------

    async def ensure_stages(self, org: uuid.UUID, project: uuid.UUID) -> list[OpportunityStage]:
        """Stages are data per project. A project that has none gets the defaults on first use."""
        stages = await self.stages(org, project)
        if stages:
            return stages
        await self.session.execute(
            pg_insert(OpportunityStage)
            .values(
                [
                    {
                        "id": uuid.uuid4(),
                        "organization_id": org,
                        "project_id": project,
                        "name": name,
                        "kind": kind,
                        "sort_order": order,
                    }
                    for name, kind, order in DEFAULT_STAGES
                ]
            )
            .on_conflict_do_nothing()
        )
        return await self.stages(org, project)

    async def stages(self, org: uuid.UUID, project: uuid.UUID) -> list[OpportunityStage]:
        return list(
            await self.session.scalars(
                select(OpportunityStage)
                .where(
                    OpportunityStage.organization_id == org,
                    OpportunityStage.project_id == project,
                    OpportunityStage.is_active.is_(True),
                )
                .order_by(OpportunityStage.sort_order, OpportunityStage.name)
            )
        )

    # --- opportunities -------------------------------------------------------------------------

    def _scoped(self, statement: Select[Any], org: uuid.UUID, project: uuid.UUID) -> Select[Any]:
        return statement.where(
            Opportunity.organization_id == org, Opportunity.project_id == project
        )

    async def list_opportunities(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        f: OpportunityFilters,
        viewer: Viewer,
        *,
        limit: int,
        cursor: str | None,
    ) -> tuple[list[Row[Any]], str | None]:
        statement = apply_opportunity_filters(
            self._scoped(_opportunity_select(), org, project), f, viewer
        )
        if cursor:
            stamp, ident = decode_cursor(cursor)
            statement = statement.where(
                tuple_(Opportunity.created_at, Opportunity.id) < tuple_(stamp, ident)
            )
        statement = statement.order_by(Opportunity.created_at.desc(), Opportunity.id.desc()).limit(
            limit + 1
        )
        rows = list((await self.session.execute(statement)).all())
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            next_cursor = encode_cursor(rows[-1].created_at, rows[-1].id)
        return rows, next_cursor

    async def board(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        f: OpportunityFilters,
        viewer: Viewer,
        per_stage: int,
    ) -> tuple[dict[uuid.UUID, int], list[Row[Any]]]:
        """Counts per stage and the first cards of each stage: two queries, whatever the stages."""
        counts_stmt = apply_opportunity_filters(
            self._scoped(
                _opportunity_select([Opportunity.stage_id, func.count().label("n")]), org, project
            ),
            f,
            viewer,
        ).group_by(Opportunity.stage_id)
        counts = {r[0]: int(r[1]) for r in (await self.session.execute(counts_stmt)).all()}
        ranked = apply_opportunity_filters(
            self._scoped(
                _opportunity_select(
                    [
                        *_OPPORTUNITY_COLUMNS,
                        func.row_number()
                        .over(
                            partition_by=Opportunity.stage_id,
                            order_by=(Opportunity.created_at.desc(), Opportunity.id.desc()),
                        )
                        .label("rank"),
                    ]
                ),
                org,
                project,
            ),
            f,
            viewer,
        ).subquery()
        cards = (
            await self.session.execute(
                select(ranked)
                .where(ranked.c.rank <= per_stage)
                .order_by(ranked.c.created_at.desc(), ranked.c.id.desc())
            )
        ).all()
        return counts, list(cards)

    async def opportunity_stats(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        f: OpportunityFilters,
        viewer: Viewer,
        group_by: str,
    ) -> list[tuple[str | None, str | None, int, Decimal]]:
        key: Any
        label: Any
        if group_by == "stage":
            key, label = Opportunity.stage_id, OpportunityStage.name
        else:
            key, label = Opportunity.owner_id, USERS.c.name
        statement = apply_opportunity_filters(
            self._scoped(
                _opportunity_select(
                    [
                        key.label("key"),
                        label.label("label"),
                        func.count(),
                        func.coalesce(func.sum(Opportunity.expected_value), 0),
                    ]
                ),
                org,
                project,
            ),
            f,
            viewer,
        )
        statement = statement.group_by(key, label).order_by(
            func.count().desc(), label.asc().nulls_last()
        )
        rows = (await self.session.execute(statement.limit(500))).all()
        return [(None if r[0] is None else str(r[0]), r[1], int(r[2]), Decimal(r[3])) for r in rows]

    async def opportunity_row(
        self, org: uuid.UUID, project: uuid.UUID, opportunity_id: uuid.UUID, viewer: Viewer
    ) -> Row[Any] | None:
        statement = apply_opportunity_filters(
            self._scoped(_opportunity_select(), org, project),
            OpportunityFilters(ids=(opportunity_id,)),
            viewer,
        )
        return cast("Row[Any] | None", (await self.session.execute(statement)).first())

    async def lock_opportunities(
        self, org: uuid.UUID, project: uuid.UUID, ids: Sequence[uuid.UUID], viewer: Viewer
    ) -> list[Opportunity]:
        """Row locks in id order, so two bulk actions cannot deadlock. Visibility applies."""
        statement = select(Opportunity).where(
            Opportunity.organization_id == org,
            Opportunity.project_id == project,
            Opportunity.id.in_(ids),
        )
        if not viewer.see_all:
            statement = statement.where(
                _owned(viewer, Opportunity.owner_id, Opportunity.created_by)
            )
        return list(
            await self.session.scalars(statement.order_by(Opportunity.id).with_for_update())
        )

    async def opportunity_of_lead(self, org: uuid.UUID, lead_id: uuid.UUID) -> Opportunity | None:
        return await self.session.scalar(
            select(Opportunity)
            .where(Opportunity.organization_id == org, Opportunity.lead_id == lead_id)
            .with_for_update()
        )

    async def add_stage_history(self, rows: list[dict[str, Any]]) -> None:
        if rows:
            await self.session.execute(OpportunityStageHistory.__table__.insert(), rows)  # type: ignore[attr-defined]

    async def stage_history(
        self, org: uuid.UUID, opportunity_id: uuid.UUID, limit: int
    ) -> list[Row[Any]]:
        from_stage = aliased(OpportunityStage, name="from_stage")
        to_stage = aliased(OpportunityStage, name="to_stage")
        rows = await self.session.execute(
            select(
                from_stage.name.label("from_stage"),
                to_stage.name.label("to_stage"),
                OpportunityStageHistory.changed_by_label,
                OpportunityStageHistory.reason,
                OpportunityStageHistory.created_at,
            )
            .select_from(OpportunityStageHistory)
            .join(to_stage, to_stage.id == OpportunityStageHistory.to_stage_id)
            .outerjoin(from_stage, from_stage.id == OpportunityStageHistory.from_stage_id)
            .where(
                OpportunityStageHistory.organization_id == org,
                OpportunityStageHistory.opportunity_id == opportunity_id,
            )
            .order_by(OpportunityStageHistory.created_at.desc(), OpportunityStageHistory.id.desc())
            .limit(limit)
        )
        return cast("list[Row[Any]]", list(rows.all()))

    # --- site visits ---------------------------------------------------------------------------

    def _visit_select(self, viewer: Viewer) -> Select[Any]:
        host = USERS.alias("host")
        statement = (
            select(
                SiteVisit.id,
                SiteVisit.lead_id,
                (LEADS.c.first_name + " " + LEADS.c.last_name).label("lead_name"),
                SiteVisit.unit_id,
                UNITS.c.number.label("unit_number"),
                SiteVisit.host_id,
                host.c.name.label("host_name"),
                SiteVisit.scheduled_at,
                SiteVisit.status,
                SiteVisit.completed_at,
                SiteVisit.outcome_note,
                SiteVisit.version,
            )
            .select_from(SiteVisit)
            .join(
                LEADS,
                and_(
                    LEADS.c.id == SiteVisit.lead_id,
                    LEADS.c.organization_id == SiteVisit.organization_id,
                ),
            )
            .outerjoin(
                UNITS,
                and_(
                    UNITS.c.id == SiteVisit.unit_id,
                    UNITS.c.organization_id == SiteVisit.organization_id,
                ),
            )
            .outerjoin(
                host,
                and_(
                    host.c.id == SiteVisit.host_id,
                    host.c.organization_id == SiteVisit.organization_id,
                ),
            )
        )
        if not viewer.see_all:
            statement = statement.where(
                or_(
                    LEADS.c.owner_id == viewer.user_id,
                    LEADS.c.created_by == viewer.user_id,
                    SiteVisit.host_id == viewer.user_id,
                )
            )
        return statement

    async def list_visits(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        viewer: Viewer,
        *,
        lead_id: uuid.UUID | None,
        host_id: uuid.UUID | None,
        status: Sequence[str],
        from_: datetime | None,
        to: datetime | None,
        limit: int,
        cursor: str | None,
    ) -> tuple[list[Row[Any]], str | None]:
        statement = self._visit_select(viewer).where(
            SiteVisit.organization_id == org, SiteVisit.project_id == project
        )
        if lead_id:
            statement = statement.where(SiteVisit.lead_id == lead_id)
        if host_id:
            statement = statement.where(SiteVisit.host_id == host_id)
        if status:
            statement = statement.where(SiteVisit.status.in_(status))
        if from_:
            statement = statement.where(SiteVisit.scheduled_at >= from_)
        if to:
            statement = statement.where(SiteVisit.scheduled_at <= to)
        if cursor:
            stamp, ident = decode_cursor(cursor)
            statement = statement.where(
                tuple_(SiteVisit.scheduled_at, SiteVisit.id) < tuple_(stamp, ident)
            )
        statement = statement.order_by(SiteVisit.scheduled_at.desc(), SiteVisit.id.desc()).limit(
            limit + 1
        )
        rows = list((await self.session.execute(statement)).all())
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            next_cursor = encode_cursor(rows[-1].scheduled_at, rows[-1].id)
        return rows, next_cursor

    async def visit_row(
        self, org: uuid.UUID, project: uuid.UUID, visit_id: uuid.UUID, viewer: Viewer
    ) -> Row[Any] | None:
        statement = self._visit_select(viewer).where(
            SiteVisit.id == visit_id,
            SiteVisit.organization_id == org,
            SiteVisit.project_id == project,
        )
        return cast("Row[Any] | None", (await self.session.execute(statement)).first())

    async def lock_visit(
        self, org: uuid.UUID, project: uuid.UUID, visit_id: uuid.UUID
    ) -> SiteVisit | None:
        return await self.session.scalar(
            select(SiteVisit)
            .where(
                SiteVisit.id == visit_id,
                SiteVisit.organization_id == org,
                SiteVisit.project_id == project,
            )
            .with_for_update()
        )

    # --- cost sheets ---------------------------------------------------------------------------

    def _sheet_select(self, viewer: Viewer) -> Select[Any]:
        statement = (
            select(
                CostSheet.id,
                CostSheet.sheet_number,
                CostSheet.lead_id,
                (LEADS.c.first_name + " " + LEADS.c.last_name).label("lead_name"),
                CostSheet.unit_id,
                UNITS.c.number.label("unit_number"),
                TOWERS.c.name.label("tower_name"),
                CostSheet.base_price,
                CostSheet.floor_rise_amount,
                CostSheet.view_charge_amount,
                CostSheet.parking_amount,
                CostSheet.other_charges_amount,
                CostSheet.discount_amount,
                CostSheet.total_amount,
                CostSheet.valid_until,
                CostSheet.created_at,
            )
            .select_from(CostSheet)
            .join(
                LEADS,
                and_(
                    LEADS.c.id == CostSheet.lead_id,
                    LEADS.c.organization_id == CostSheet.organization_id,
                ),
            )
            .join(
                UNITS,
                and_(
                    UNITS.c.id == CostSheet.unit_id,
                    UNITS.c.organization_id == CostSheet.organization_id,
                ),
            )
            .join(TOWERS, TOWERS.c.id == UNITS.c.tower_id)
        )
        if not viewer.see_all:
            statement = statement.where(
                or_(
                    LEADS.c.owner_id == viewer.user_id,
                    LEADS.c.created_by == viewer.user_id,
                    CostSheet.created_by == viewer.user_id,
                )
            )
        return statement

    async def list_sheets(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        viewer: Viewer,
        *,
        lead_id: uuid.UUID | None,
        unit_id: uuid.UUID | None,
        limit: int,
        cursor: str | None,
    ) -> tuple[list[Row[Any]], str | None]:
        statement = self._sheet_select(viewer).where(
            CostSheet.organization_id == org, CostSheet.project_id == project
        )
        if lead_id:
            statement = statement.where(CostSheet.lead_id == lead_id)
        if unit_id:
            statement = statement.where(CostSheet.unit_id == unit_id)
        if cursor:
            stamp, ident = decode_cursor(cursor)
            statement = statement.where(
                tuple_(CostSheet.created_at, CostSheet.id) < tuple_(stamp, ident)
            )
        statement = statement.order_by(CostSheet.created_at.desc(), CostSheet.id.desc()).limit(
            limit + 1
        )
        rows = list((await self.session.execute(statement)).all())
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            next_cursor = encode_cursor(rows[-1].created_at, rows[-1].id)
        return rows, next_cursor

    async def sheet_row(
        self, org: uuid.UUID, project: uuid.UUID, sheet_id: uuid.UUID, viewer: Viewer
    ) -> Row[Any] | None:
        statement = self._sheet_select(viewer).where(
            CostSheet.id == sheet_id,
            CostSheet.organization_id == org,
            CostSheet.project_id == project,
        )
        return cast("Row[Any] | None", (await self.session.execute(statement)).first())

    async def sheets_of_lead(
        self, org: uuid.UUID, project: uuid.UUID, lead_id: uuid.UUID
    ) -> list[Row[Any]]:
        statement = (
            select(
                CostSheet.id,
                CostSheet.sheet_number,
                CostSheet.lead_id,
                CostSheet.unit_id,
                UNITS.c.number.label("unit_number"),
                CostSheet.total_amount,
                CostSheet.valid_until,
                CostSheet.created_at,
            )
            .join(UNITS, UNITS.c.id == CostSheet.unit_id)
            .where(
                CostSheet.organization_id == org,
                CostSheet.project_id == project,
                CostSheet.lead_id == lead_id,
            )
            .order_by(CostSheet.created_at.desc(), CostSheet.id.desc())
            .limit(50)
        )
        return list((await self.session.execute(statement)).all())

    async def get_sheet(
        self, org: uuid.UUID, project: uuid.UUID, sheet_id: uuid.UUID
    ) -> CostSheet | None:
        return await self.session.scalar(
            select(CostSheet).where(
                CostSheet.id == sheet_id,
                CostSheet.organization_id == org,
                CostSheet.project_id == project,
            )
        )

    async def charge_lines(
        self,
        org: uuid.UUID,
        *,
        cost_sheet_id: uuid.UUID | None = None,
        booking_id: uuid.UUID | None = None,
    ) -> list[ChargeLine]:
        statement = select(ChargeLine).where(ChargeLine.organization_id == org)
        if cost_sheet_id is not None:
            statement = statement.where(ChargeLine.cost_sheet_id == cost_sheet_id)
        else:
            statement = statement.where(ChargeLine.booking_id == booking_id)
        return list(
            await self.session.scalars(statement.order_by(ChargeLine.sort_order, ChargeLine.id))
        )

    async def add_charge_lines(self, rows: list[dict[str, Any]]) -> None:
        if rows:
            await self.session.execute(ChargeLine.__table__.insert(), rows)  # type: ignore[attr-defined]

    async def delete_charge_lines(self, org: uuid.UUID, booking_id: uuid.UUID) -> None:
        await self.session.execute(
            delete(ChargeLine).where(
                ChargeLine.organization_id == org, ChargeLine.booking_id == booking_id
            )
        )

    # --- bookings ------------------------------------------------------------------------------

    async def list_bookings(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        f: BookingFilters,
        viewer: Viewer,
        *,
        limit: int,
        cursor: str | None,
    ) -> tuple[list[Row[Any]], str | None]:
        statement = apply_booking_filters(
            _booking_select().where(Booking.organization_id == org, Booking.project_id == project),
            f,
            viewer,
        )
        if cursor:
            stamp, ident = decode_cursor(cursor)
            statement = statement.where(
                tuple_(Booking.booked_on, Booking.id) < tuple_(stamp, ident)
            )
        statement = statement.order_by(Booking.booked_on.desc(), Booking.id.desc()).limit(limit + 1)
        rows = list((await self.session.execute(statement)).all())
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            next_cursor = encode_cursor(rows[-1].booked_on, rows[-1].id)
        return rows, next_cursor

    async def booking_stats(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        f: BookingFilters,
        viewer: Viewer,
        group_by: str,
    ) -> list[tuple[str | None, str | None, int, Decimal]]:
        key: Any
        label: Any
        if group_by == "status":
            key, label = Booking.status, Booking.status
        elif group_by == "tower":
            key, label = TOWERS.c.id, TOWERS.c.name
        else:
            key, label = Booking.sales_executive_id, USERS.c.name
        statement = apply_booking_filters(
            _booking_select(
                [
                    key.label("key"),
                    label.label("label"),
                    func.count(),
                    func.coalesce(func.sum(Booking.agreement_value), 0),
                ]
            ).where(Booking.organization_id == org, Booking.project_id == project),
            f,
            viewer,
        )
        statement = statement.group_by(key, label).order_by(
            func.count().desc(), label.asc().nulls_last()
        )
        rows = (await self.session.execute(statement.limit(500))).all()
        return [(None if r[0] is None else str(r[0]), r[1], int(r[2]), Decimal(r[3])) for r in rows]

    async def booking_ids(
        self, org: uuid.UUID, project: uuid.UUID, f: BookingFilters, viewer: Viewer
    ) -> list[uuid.UUID]:
        statement = apply_booking_filters(
            _booking_select([Booking.id]).where(
                Booking.organization_id == org, Booking.project_id == project
            ),
            f,
            viewer,
        )
        return list(await self.session.scalars(statement.limit(1000)))

    async def booking_row(
        self, org: uuid.UUID, project: uuid.UUID, booking_id: uuid.UUID, viewer: Viewer
    ) -> Row[Any] | None:
        statement = apply_booking_filters(
            _booking_select().where(Booking.organization_id == org, Booking.project_id == project),
            BookingFilters(ids=(booking_id,)),
            viewer,
        )
        return cast("Row[Any] | None", (await self.session.execute(statement)).first())

    async def booking_of_opportunity(
        self, org: uuid.UUID, opportunity_id: uuid.UUID
    ) -> Row[Any] | None:
        statement = (
            _booking_select()
            .where(Booking.organization_id == org, Booking.opportunity_id == opportunity_id)
            .order_by(Booking.created_at.desc())
            .limit(1)
        )
        return cast("Row[Any] | None", (await self.session.execute(statement)).first())

    async def booking_of_opportunity_live(self, org: uuid.UUID, opportunity_id: uuid.UUID) -> bool:
        found = await self.session.scalar(
            select(Booking.id).where(
                Booking.organization_id == org,
                Booking.opportunity_id == opportunity_id,
                Booking.status != "cancelled",
            )
        )
        return found is not None

    async def lock_booking(
        self, org: uuid.UUID, project: uuid.UUID, booking_id: uuid.UUID, viewer: Viewer
    ) -> Booking | None:
        statement = select(Booking).where(
            Booking.id == booking_id,
            Booking.organization_id == org,
            Booking.project_id == project,
        )
        if not viewer.see_all:
            statement = statement.where(
                _owned(viewer, Booking.sales_executive_id, Booking.created_by)
            )
        return await self.session.scalar(statement.with_for_update())

    async def add_event(self, rows: list[dict[str, Any]]) -> None:
        if rows:
            await self.session.execute(BookingEvent.__table__.insert(), rows)  # type: ignore[attr-defined]

    async def events(self, org: uuid.UUID, booking_id: uuid.UUID, limit: int) -> list[BookingEvent]:
        return list(
            await self.session.scalars(
                select(BookingEvent)
                .where(BookingEvent.organization_id == org, BookingEvent.booking_id == booking_id)
                .order_by(BookingEvent.created_at.desc(), BookingEvent.id.desc())
                .limit(limit)
            )
        )

    async def created_event(self, org: uuid.UUID, booking_id: uuid.UUID) -> BookingEvent | None:
        return await self.session.scalar(
            select(BookingEvent).where(
                BookingEvent.organization_id == org,
                BookingEvent.booking_id == booking_id,
                BookingEvent.event == "created",
            )
        )

    # --- booking drafts -------------------------------------------------------------------------

    async def get_draft(
        self, org: uuid.UUID, project: uuid.UUID, user_id: uuid.UUID
    ) -> BookingDraft | None:
        return await self.session.scalar(
            select(BookingDraft).where(
                BookingDraft.organization_id == org,
                BookingDraft.project_id == project,
                BookingDraft.user_id == user_id,
            )
        )

    async def add_draft(self, draft: BookingDraft) -> None:
        self.session.add(draft)
        await self.session.flush()

    async def delete_draft(self, org: uuid.UUID, project: uuid.UUID, user_id: uuid.UUID) -> None:
        await self.session.execute(
            delete(BookingDraft).where(
                BookingDraft.organization_id == org,
                BookingDraft.project_id == project,
                BookingDraft.user_id == user_id,
            )
        )

    # --- idempotency (the auth module's table, namespaced by organization) --------------------

    @staticmethod
    def scoped_key(scope: str, organization_id: uuid.UUID, client_key: str) -> str:
        """The stored key for a client's Idempotency-Key, within ``idempotency_keys.key`` (100).

        A client may send up to 80 characters, so the scope and organization can push the key past
        the column. Such a key is stored by its digest; shorter keys keep their readable form, so
        a retry made before this rule still finds its first request."""
        key = f"{scope}:{organization_id}:{client_key}"
        if len(key) <= IDEMPOTENCY_KEY_LENGTH:
            return key
        digest = hashlib.sha256(client_key.encode()).hexdigest()[:40]
        return f"{scope}:{organization_id}:sha256:{digest}"

    @staticmethod
    def request_hash(payload: Any) -> str:
        return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()

    async def claim_key(self, key: str, request_hash: str) -> tuple[bool, dict[str, Any] | None]:
        """Take the key, or report what the first call stored. A second request with the same key
        waits for the first to commit (the unique index), then sees its result."""
        claimed = await self.session.scalar(
            text(
                "INSERT INTO idempotency_keys "
                "(key, request_hash, response_code, response_body, created_at) "
                "VALUES (:k, :h, 0, '{}'::jsonb, now()) ON CONFLICT (key) DO NOTHING RETURNING key"
            ),
            {"k": key, "h": request_hash},
        )
        if claimed is not None:
            return True, None
        row = (
            await self.session.execute(
                text("SELECT request_hash, response_body FROM idempotency_keys WHERE key = :k"),
                {"k": key},
            )
        ).one()
        if row.request_hash != request_hash:
            return False, {"reused": True}
        return False, dict(row.response_body)

    async def finish_key(self, key: str, code: int, body: dict[str, Any]) -> None:
        await self.session.execute(
            text(
                "UPDATE idempotency_keys SET response_code = :c, response_body = CAST(:b AS jsonb) "
                "WHERE key = :k"
            ),
            {"c": code, "b": json.dumps(body), "k": key},
        )


__all__ = [
    "DEFAULT_STAGES",
    "BookingFilters",
    "OpportunityFilters",
    "SalesRepository",
    "Viewer",
    "decode_cursor",
    "encode_cursor",
    "number",
    "update",
]
