"""Data access only: no business rules, no commits.

Every method takes the organization (and the project where it applies) and filters on it. Row level
security is a second wall behind this one, not a substitute for it. The read paths select columns
(projections), not entities. ``apply_lead_filters`` is the one filter, including who may see which
lead, and the list, the stats, the export and the bulk actions all go through it, so "assign
everything I can see on this filter" selects exactly what the list showed.
"""

import base64
import binascii
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import (
    Select,
    String,
    Uuid,
    and_,
    column,
    delete,
    exists,
    func,
    literal,
    or_,
    select,
    table,
    text,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import UnprocessableError
from app.modules.leads.models import (
    IntakeKey,
    Lead,
    LeadActivity,
    LeadAssignmentMember,
    LeadAssignmentRule,
    LeadCounter,
    LeadDuplicate,
    LeadFavourite,
    LeadImport,
    LeadImportError,
    LeadIntakeEvent,
    LeadList,
    LeadListMember,
    LeadSegment,
    LeadSource,
    LeadSubSource,
)

# Tables owned by other modules are touched through a thin construct, never their models.
USERS = table(
    "users",
    column("id", Uuid),
    column("name", String),
    column("status", String),
    column("organization_id", Uuid),
)
PROJECTS = table(
    "projects", column("id", Uuid), column("name", String), column("organization_id", Uuid)
)

PHONE_ONLY = text("phone_e164 IS NOT NULL AND merged_into_id IS NULL AND anonymized_at IS NULL")


@dataclass(frozen=True)
class Viewer:
    """Who is looking. Without ``see_all`` a person sees the leads they own or created."""

    user_id: uuid.UUID
    see_all: bool


@dataclass(frozen=True)
class LeadFilters:
    ids: Sequence[uuid.UUID] = field(default_factory=tuple)
    source_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    sub_source_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    campaign: str | None = None
    status: Sequence[str] = field(default_factory=tuple)
    qualification: Sequence[str] = field(default_factory=tuple)
    rating: Sequence[str] = field(default_factory=tuple)
    owner_id: Sequence[uuid.UUID] = field(default_factory=tuple)
    unassigned: bool = False
    created_from: datetime | None = None
    created_to: datetime | None = None
    follow_up_due: bool = False
    archived: bool | None = False  # None: archived or not
    include_merged: bool = False
    q: str | None = None
    labels: Sequence[str] = field(default_factory=tuple)  # has any of them
    inactive_since: datetime | None = None  # no activity after this moment
    site_visit: bool | None = None  # True: at least one completed visit, False: none
    list_id: uuid.UUID | None = None  # members of this list
    budget_min: Decimal | None = None  # leads without a budget never match a budget filter
    budget_max: Decimal | None = None
    segment_id: uuid.UUID | None = None  # resolved by the service into ``segment``
    # A segment's rules, applied on top of (AND) everything above.
    segment: "LeadFilters | None" = None


def _like(value: str) -> str:
    return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def apply_lead_filters(statement: Select[Any], f: LeadFilters, viewer: Viewer) -> Select[Any]:
    """The one filter. Merged leads are always hidden; archived ones only when asked for."""
    if not f.include_merged:
        statement = statement.where(Lead.merged_into_id.is_(None))
    if f.archived is not None:
        statement = statement.where(
            Lead.archived_at.is_not(None) if f.archived else Lead.archived_at.is_(None)
        )
    if not viewer.see_all:
        statement = statement.where(
            or_(Lead.owner_id == viewer.user_id, Lead.created_by == viewer.user_id)
        )
    if f.ids:
        statement = statement.where(Lead.id.in_(f.ids))
    if f.source_id:
        statement = statement.where(Lead.source_id.in_(f.source_id))
    if f.sub_source_id:
        statement = statement.where(Lead.sub_source_id.in_(f.sub_source_id))
    if f.campaign:
        statement = statement.where(Lead.campaign.ilike(_like(f.campaign), escape="\\"))
    if f.status:
        statement = statement.where(Lead.status.in_(f.status))
    if f.qualification:
        statement = statement.where(Lead.qualification_status.in_(f.qualification))
    if f.rating:
        statement = statement.where(Lead.rating.in_(f.rating))
    if f.unassigned:
        statement = statement.where(Lead.owner_id.is_(None))
    elif f.owner_id:
        statement = statement.where(Lead.owner_id.in_(f.owner_id))
    if f.created_from:
        statement = statement.where(Lead.created_at >= f.created_from)
    if f.created_to:
        statement = statement.where(Lead.created_at <= f.created_to)
    if f.follow_up_due:
        statement = statement.where(
            Lead.next_follow_up_at.is_not(None), Lead.next_follow_up_at <= func.now()
        )
    if f.q:
        term = f.q.strip()
        digits = "".join(ch for ch in term if ch.isdigit())
        clauses = [
            (Lead.first_name + " " + Lead.last_name).ilike(_like(term), escape="\\"),
            Lead.email.ilike(_like(term), escape="\\"),
        ]
        if len(digits) >= 3:
            clauses.append(Lead.phone_e164.like(f"%{digits}%"))
        statement = statement.where(or_(*clauses))
    if f.labels:
        statement = statement.where(Lead.labels.overlap(list(f.labels)))
    if f.inactive_since:
        statement = statement.where(Lead.activity_at <= f.inactive_since)
    if f.site_visit is not None:
        statement = statement.where(
            Lead.site_visit_count > 0 if f.site_visit else Lead.site_visit_count == 0
        )
    if f.list_id:
        statement = statement.where(
            exists().where(LeadListMember.list_id == f.list_id, LeadListMember.lead_id == Lead.id)
        )
    if f.budget_min is not None:
        statement = statement.where(Lead.budget >= f.budget_min)
    if f.budget_max is not None:
        statement = statement.where(Lead.budget <= f.budget_max)
    if f.segment is not None:
        statement = apply_lead_filters(statement, f.segment, viewer)
    return statement


def encode_cursor(created_at: datetime, lead_id: uuid.UUID) -> str:
    raw = f"{created_at.isoformat()}|{lead_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        stamp, ident = base64.urlsafe_b64decode(padded.encode()).decode().split("|")
        parsed = datetime.fromisoformat(stamp)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed, uuid.UUID(ident)
    except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise UnprocessableError("The cursor is not valid.") from exc


def format_number(number: int) -> str:
    return f"LD-{number:06d}"


def _row_columns(viewer: Viewer) -> tuple[Any, ...]:
    is_favourite = exists().where(
        LeadFavourite.lead_id == Lead.id, LeadFavourite.user_id == viewer.user_id
    )
    dup_count = (
        select(func.count())
        .where(LeadDuplicate.lead_id == Lead.id, LeadDuplicate.possible.is_(False))
        .correlate(Lead)
        .scalar_subquery()
    )
    return (
        Lead.id,
        Lead.lead_number,
        Lead.first_name,
        Lead.last_name,
        Lead.email,
        Lead.phone_e164.label("phone"),
        Lead.status,
        Lead.qualification_status,
        Lead.rating,
        Lead.source_id,
        LeadSource.name.label("source_name"),
        Lead.sub_source_id,
        LeadSubSource.name.label("sub_source_name"),
        Lead.campaign,
        Lead.owner_id,
        USERS.c.name.label("owner_name"),
        Lead.next_follow_up_at,
        Lead.site_visit_count,
        Lead.labels,
        Lead.budget,
        dup_count.label("duplicate_count"),
        is_favourite.label("is_favourite"),
        (Lead.archived_at.is_not(None)).label("archived"),
        Lead.created_at,
        Lead.activity_at,
    )


def _with_joins(statement: Select[Any]) -> Select[Any]:
    """Names are joined in the same query, so a list is one query, not one per row."""
    return (
        statement.select_from(Lead)
        .outerjoin(
            LeadSource,
            and_(
                LeadSource.id == Lead.source_id, LeadSource.organization_id == Lead.organization_id
            ),
        )
        .outerjoin(
            LeadSubSource,
            and_(
                LeadSubSource.id == Lead.sub_source_id,
                LeadSubSource.organization_id == Lead.organization_id,
            ),
        )
        .outerjoin(
            USERS,
            and_(USERS.c.id == Lead.owner_id, USERS.c.organization_id == Lead.organization_id),
        )
    )


STAT_GROUPS = ("source", "sub_source", "campaign", "status", "owner", "day", "project")


class LeadRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- small lookups (other modules' tables, by raw SQL on purpose) -------------------------

    async def project_exists(self, org: uuid.UUID, project: uuid.UUID) -> bool:
        found = await self.session.scalar(
            select(literal(1)).where(PROJECTS.c.id == project, PROJECTS.c.organization_id == org)
        )
        return found is not None

    async def user_names(self, org: uuid.UUID, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        rows = await self.session.execute(
            select(USERS.c.id, USERS.c.name).where(
                USERS.c.organization_id == org, USERS.c.id.in_(ids)
            )
        )
        return {r[0]: r[1] for r in rows}

    async def active_user_ids(self, org: uuid.UUID, ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        if not ids:
            return set()
        rows = await self.session.scalars(
            select(USERS.c.id).where(
                USERS.c.organization_id == org, USERS.c.id.in_(ids), USERS.c.status == "active"
            )
        )
        return set(rows)

    # --- sources -------------------------------------------------------------------------------

    async def sources(self, org: uuid.UUID) -> tuple[list[LeadSource], list[LeadSubSource]]:
        sources = list(
            await self.session.scalars(
                select(LeadSource)
                .where(LeadSource.organization_id == org)
                .order_by(LeadSource.sort_order, LeadSource.name)
            )
        )
        subs = list(
            await self.session.scalars(
                select(LeadSubSource)
                .where(LeadSubSource.organization_id == org)
                .order_by(LeadSubSource.name)
            )
        )
        return sources, subs

    async def source(self, org: uuid.UUID, source_id: uuid.UUID) -> LeadSource | None:
        return await self.session.scalar(
            select(LeadSource).where(LeadSource.id == source_id, LeadSource.organization_id == org)
        )

    async def source_by_name(self, org: uuid.UUID, name: str) -> LeadSource | None:
        return await self.session.scalar(
            select(LeadSource).where(LeadSource.organization_id == org, LeadSource.name == name)
        )

    async def sub_source(self, org: uuid.UUID, sub_id: uuid.UUID) -> LeadSubSource | None:
        return await self.session.scalar(
            select(LeadSubSource).where(
                LeadSubSource.id == sub_id, LeadSubSource.organization_id == org
            )
        )

    async def sub_source_by_name(
        self, org: uuid.UUID, source_id: uuid.UUID, name: str
    ) -> LeadSubSource | None:
        return await self.session.scalar(
            select(LeadSubSource).where(
                LeadSubSource.organization_id == org,
                LeadSubSource.source_id == source_id,
                LeadSubSource.name == name,
            )
        )

    # --- lead numbers and creation ------------------------------------------------------------

    async def next_lead_number(self, org: uuid.UUID) -> int:
        """One atomic upsert: two simultaneous leads never get the same number."""
        upsert = (
            pg_insert(LeadCounter)
            .values(organization_id=org, last_number=1)
            .on_conflict_do_update(
                index_elements=[LeadCounter.organization_id],
                set_={"last_number": LeadCounter.last_number + 1},
            )
            .returning(LeadCounter.last_number)
        )
        return int(await self.session.scalar(upsert) or 0)

    async def insert_lead(self, values: dict[str, Any]) -> uuid.UUID | None:
        """``INSERT ... ON CONFLICT DO NOTHING RETURNING``: None means the phone is taken."""
        statement = (
            pg_insert(Lead)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[Lead.project_id, Lead.phone_e164], index_where=PHONE_ONLY
            )
            .returning(Lead.id)
        )
        return await self.session.scalar(statement)

    async def lead_by_phone(self, project: uuid.UUID, phone: str) -> Lead | None:
        return await self.session.scalar(
            select(Lead)
            .where(
                Lead.project_id == project,
                Lead.phone_e164 == phone,
                Lead.merged_into_id.is_(None),
                Lead.anonymized_at.is_(None),
            )
            .with_for_update()
        )

    async def lead_by_email(
        self, project: uuid.UUID, email: str, exclude: uuid.UUID | None = None
    ) -> uuid.UUID | None:
        statement = select(Lead.id).where(
            Lead.project_id == project,
            Lead.email == email,
            Lead.merged_into_id.is_(None),
            Lead.anonymized_at.is_(None),
        )
        if exclude:
            statement = statement.where(Lead.id != exclude)
        return await self.session.scalar(statement.limit(1))

    async def add_duplicate(self, **values: Any) -> None:
        self.session.add(LeadDuplicate(**values))
        await self.session.flush()

    async def add_activities(self, rows: list[dict[str, Any]]) -> None:
        if rows:
            await self.session.execute(LeadActivity.__table__.insert(), rows)  # type: ignore[attr-defined]

    async def touch(self, lead_id: uuid.UUID, **values: Any) -> None:
        await self.session.execute(
            update(Lead).where(Lead.id == lead_id).values(activity_at=func.now(), **values)
        )

    # --- reads ---------------------------------------------------------------------------------

    def _scoped(self, org: uuid.UUID, project: uuid.UUID | None, columns: Sequence[Any]) -> Any:
        statement = select(*columns).where(Lead.organization_id == org)
        if project is not None:
            statement = statement.where(Lead.project_id == project)
        return statement

    async def list_rows(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        f: LeadFilters,
        viewer: Viewer,
        *,
        limit: int,
        cursor: str | None,
    ) -> tuple[list[Row[Any]], str | None]:
        statement = _with_joins(self._scoped(org, project, _row_columns(viewer)))
        statement = apply_lead_filters(statement, f, viewer)
        if cursor:
            stamp, ident = decode_cursor(cursor)
            statement = statement.where(tuple_(Lead.created_at, Lead.id) < tuple_(stamp, ident))
        statement = statement.order_by(Lead.created_at.desc(), Lead.id.desc()).limit(limit + 1)
        rows = list((await self.session.execute(statement)).all())
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            next_cursor = encode_cursor(rows[-1].created_at, rows[-1].id)
        return rows, next_cursor

    async def row(
        self, org: uuid.UUID, project: uuid.UUID, lead_id: uuid.UUID, viewer: Viewer
    ) -> Row[Any] | None:
        statement = _with_joins(self._scoped(org, project, _row_columns(viewer)))
        # A merged lead still resolves (anything that points at it keeps working).
        statement = apply_lead_filters(statement, LeadFilters(ids=(lead_id,)), viewer)
        return cast("Row[Any] | None", (await self.session.execute(statement)).first())

    async def any_state_row(
        self, org: uuid.UUID, project: uuid.UUID, lead_id: uuid.UUID, viewer: Viewer
    ) -> Row[Any] | None:
        """Like ``row`` but also finds archived leads (the detail page opens them)."""
        statement = _with_joins(self._scoped(org, project, _row_columns(viewer))).where(
            Lead.id == lead_id
        )
        if not viewer.see_all:
            statement = statement.where(
                or_(Lead.owner_id == viewer.user_id, Lead.created_by == viewer.user_id)
            )
        return cast("Row[Any] | None", (await self.session.execute(statement)).first())

    async def lead_full(
        self, org: uuid.UUID, project: uuid.UUID, lead_id: uuid.UUID, viewer: Viewer
    ) -> Lead | None:
        statement = select(Lead).where(
            Lead.id == lead_id, Lead.organization_id == org, Lead.project_id == project
        )
        if not viewer.see_all:
            statement = statement.where(
                or_(Lead.owner_id == viewer.user_id, Lead.created_by == viewer.user_id)
            )
        return await self.session.scalar(statement)

    async def lock_for_update(
        self, org: uuid.UUID, project: uuid.UUID, lead_id: uuid.UUID, viewer: Viewer
    ) -> Lead | None:
        statement = select(Lead).where(
            Lead.id == lead_id, Lead.organization_id == org, Lead.project_id == project
        )
        if not viewer.see_all:
            statement = statement.where(
                or_(Lead.owner_id == viewer.user_id, Lead.created_by == viewer.user_id)
            )
        return await self.session.scalar(statement.with_for_update())

    async def select_ids(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        f: LeadFilters,
        viewer: Viewer,
        limit: int,
    ) -> list[uuid.UUID]:
        statement = apply_lead_filters(self._scoped(org, project, (Lead.id,)), f, viewer)
        return list(await self.session.scalars(statement.order_by(Lead.id).limit(limit)))

    async def lock_many(self, org: uuid.UUID, ids: Sequence[uuid.UUID]) -> list[Lead]:
        """Row locks in id order, so two bulk actions cannot deadlock."""
        return list(
            await self.session.scalars(
                select(Lead)
                .where(Lead.organization_id == org, Lead.id.in_(ids))
                .order_by(Lead.id)
                .with_for_update()
            )
        )

    async def stats(
        self,
        org: uuid.UUID,
        project: uuid.UUID | None,
        f: LeadFilters,
        viewer: Viewer,
        group_by: str,
    ) -> list[tuple[str | None, str | None, int]]:
        """One grouped query: (key, label, count)."""
        key: Any
        label: Any
        joins: list[Any] = []
        if group_by == "source":
            key, label = Lead.source_id, LeadSource.name
            joins = [
                (
                    LeadSource,
                    and_(LeadSource.id == Lead.source_id, LeadSource.organization_id == org),
                )
            ]
        elif group_by == "sub_source":
            key, label = Lead.sub_source_id, LeadSubSource.name
            joins = [
                (
                    LeadSubSource,
                    and_(
                        LeadSubSource.id == Lead.sub_source_id,
                        LeadSubSource.organization_id == org,
                    ),
                )
            ]
        elif group_by == "campaign":
            key, label = Lead.campaign, Lead.campaign
        elif group_by == "status":
            key, label = Lead.status, Lead.status
        elif group_by == "owner":
            key, label = Lead.owner_id, USERS.c.name
            joins = [(USERS, and_(USERS.c.id == Lead.owner_id, USERS.c.organization_id == org))]
        elif group_by == "project":
            key, label = Lead.project_id, PROJECTS.c.name
            joins = [
                (
                    PROJECTS,
                    and_(PROJECTS.c.id == Lead.project_id, PROJECTS.c.organization_id == org),
                )
            ]
        else:  # day
            key = func.to_char(func.date_trunc("day", Lead.created_at), "YYYY-MM-DD")
            label = key
        statement = self._scoped(
            org, project, (key.label("key"), label.label("label"), func.count())
        )
        for target, on in joins:
            statement = statement.outerjoin(target, on)
        statement = apply_lead_filters(statement, f, viewer)
        statement = statement.group_by(key, label).order_by(
            func.count().desc(), label.asc().nulls_last()
        )
        rows = (await self.session.execute(statement.limit(500))).all()
        return [(None if r[0] is None else str(r[0]), r[1], int(r[2])) for r in rows]

    async def export_batch(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        f: LeadFilters,
        viewer: Viewer,
        *,
        after: tuple[datetime, uuid.UUID] | None,
        limit: int,
    ) -> list[Row[Any]]:
        statement = _with_joins(self._scoped(org, project, _row_columns(viewer)))
        statement = apply_lead_filters(statement, f, viewer)
        if after:
            statement = statement.where(tuple_(Lead.created_at, Lead.id) < tuple_(*after))
        statement = statement.order_by(Lead.created_at.desc(), Lead.id.desc()).limit(limit)
        return list((await self.session.execute(statement)).all())

    # --- detail extras -------------------------------------------------------------------------

    async def activities(
        self, org: uuid.UUID, lead_id: uuid.UUID, limit: int
    ) -> list[LeadActivity]:
        """The lead's own log plus the logs of leads merged into it (the rows are append-only, so
        they cannot be moved; they are read through the merge link instead)."""
        merged = select(Lead.id).where(Lead.merged_into_id == lead_id, Lead.organization_id == org)
        return list(
            await self.session.scalars(
                select(LeadActivity)
                .where(
                    LeadActivity.organization_id == org,
                    or_(LeadActivity.lead_id == lead_id, LeadActivity.lead_id.in_(merged)),
                )
                .order_by(LeadActivity.created_at.desc(), LeadActivity.id.desc())
                .limit(limit)
            )
        )

    async def get_activity(
        self, org: uuid.UUID, lead_id: uuid.UUID, activity_id: uuid.UUID
    ) -> LeadActivity | None:
        """One entry of the lead's own log or of a lead merged into it."""
        merged = select(Lead.id).where(Lead.merged_into_id == lead_id, Lead.organization_id == org)
        return await self.session.scalar(
            select(LeadActivity).where(
                LeadActivity.id == activity_id,
                LeadActivity.organization_id == org,
                or_(LeadActivity.lead_id == lead_id, LeadActivity.lead_id.in_(merged)),
            )
        )

    async def completion_of(self, org: uuid.UUID, follow_up_id: uuid.UUID) -> LeadActivity | None:
        return await self.session.scalar(
            select(LeadActivity).where(
                LeadActivity.organization_id == org,
                LeadActivity.type == "follow_up_done",
                LeadActivity.ref_id == follow_up_id,
            )
        )

    async def earliest_open_follow_up(self, org: uuid.UUID, lead_id: uuid.UUID) -> datetime | None:
        """When the next follow-up that is not completed yet is due (None when there is none)."""
        merged = select(Lead.id).where(Lead.merged_into_id == lead_id, Lead.organization_id == org)
        done = select(LeadActivity.ref_id).where(
            LeadActivity.organization_id == org,
            LeadActivity.type == "follow_up_done",
            LeadActivity.ref_id.is_not(None),
        )
        return await self.session.scalar(
            select(func.min(LeadActivity.follow_up_at)).where(
                LeadActivity.organization_id == org,
                LeadActivity.type == "follow_up",
                LeadActivity.follow_up_at.is_not(None),
                or_(LeadActivity.lead_id == lead_id, LeadActivity.lead_id.in_(merged)),
                LeadActivity.id.not_in(done),
            )
        )

    async def duplicates(
        self, org: uuid.UUID, lead_id: uuid.UUID, limit: int
    ) -> list[tuple[LeadDuplicate, str | None]]:
        rows = await self.session.execute(
            select(LeadDuplicate, LeadSource.name)
            .outerjoin(
                LeadSource,
                and_(
                    LeadSource.id == LeadDuplicate.source_id,
                    LeadSource.organization_id == LeadDuplicate.organization_id,
                ),
            )
            .where(LeadDuplicate.organization_id == org, LeadDuplicate.lead_id == lead_id)
            .order_by(LeadDuplicate.arrived_at.desc(), LeadDuplicate.id.desc())
            .limit(limit)
        )
        return [(row[0], row[1]) for row in rows]

    async def also_enquired(
        self, org: uuid.UUID, project: uuid.UUID, phone: str
    ) -> list[tuple[uuid.UUID, str, uuid.UUID]]:
        """The same number in another project of this organization (uses ix_leads_phone_org)."""
        rows = await self.session.execute(
            select(Lead.project_id, PROJECTS.c.name, Lead.id)
            .join(PROJECTS, PROJECTS.c.id == Lead.project_id)
            .where(
                Lead.organization_id == org,
                Lead.phone_e164 == phone,
                Lead.project_id != project,
                Lead.merged_into_id.is_(None),
                Lead.anonymized_at.is_(None),
            )
            .limit(10)
        )
        return [(r[0], r[1], r[2]) for r in rows]

    async def move_duplicates(
        self, org: uuid.UUID, from_lead: uuid.UUID, to_lead: uuid.UUID
    ) -> None:
        await self.session.execute(
            update(LeadDuplicate)
            .where(LeadDuplicate.organization_id == org, LeadDuplicate.lead_id == from_lead)
            .values(lead_id=to_lead)
        )

    # --- favourites ----------------------------------------------------------------------------

    async def add_favourites(
        self, org: uuid.UUID, user: uuid.UUID, ids: Sequence[uuid.UUID]
    ) -> None:
        if ids:
            statement = pg_insert(LeadFavourite).values(
                [{"organization_id": org, "user_id": user, "lead_id": i} for i in ids]
            )
            await self.session.execute(statement.on_conflict_do_nothing())

    async def remove_favourites(self, user: uuid.UUID, ids: Sequence[uuid.UUID]) -> None:
        if ids:
            await self.session.execute(
                delete(LeadFavourite).where(
                    LeadFavourite.user_id == user, LeadFavourite.lead_id.in_(ids)
                )
            )

    async def favourite_ids(self, user: uuid.UUID, ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        if not ids:
            return set()
        return set(
            await self.session.scalars(
                select(LeadFavourite.lead_id).where(
                    LeadFavourite.user_id == user, LeadFavourite.lead_id.in_(ids)
                )
            )
        )

    async def erase_intake_payloads(self, org: uuid.UUID, ids: Sequence[uuid.UUID]) -> None:
        await self.session.execute(
            update(LeadIntakeEvent)
            .where(LeadIntakeEvent.organization_id == org, LeadIntakeEvent.lead_id.in_(ids))
            .values(payload=None)
        )

    # --- assignment ----------------------------------------------------------------------------

    async def rules(
        self, org: uuid.UUID, project: uuid.UUID
    ) -> list[tuple[LeadAssignmentRule, list[uuid.UUID]]]:
        rules = list(
            await self.session.scalars(
                select(LeadAssignmentRule).where(
                    LeadAssignmentRule.organization_id == org,
                    LeadAssignmentRule.project_id == project,
                )
            )
        )
        members: dict[uuid.UUID, list[uuid.UUID]] = {r.id: [] for r in rules}
        if rules:
            rows = await self.session.execute(
                select(LeadAssignmentMember.rule_id, LeadAssignmentMember.user_id)
                .where(
                    LeadAssignmentMember.organization_id == org,
                    LeadAssignmentMember.rule_id.in_(members),
                )
                .order_by(LeadAssignmentMember.position, LeadAssignmentMember.user_id)
            )
            for rule_id, user_id in rows:
                members[rule_id].append(user_id)
        return [(r, members[r.id]) for r in rules]

    async def rule_for(
        self, org: uuid.UUID, project: uuid.UUID, source_id: uuid.UUID
    ) -> LeadAssignmentRule | None:
        return await self.session.scalar(
            select(LeadAssignmentRule).where(
                LeadAssignmentRule.organization_id == org,
                LeadAssignmentRule.project_id == project,
                LeadAssignmentRule.source_id == source_id,
            )
        )

    async def upsert_rule(
        self, org: uuid.UUID, project: uuid.UUID, source_id: uuid.UUID, auto_assign: bool
    ) -> uuid.UUID:
        statement = (
            pg_insert(LeadAssignmentRule)
            .values(
                id=uuid.uuid4(),
                organization_id=org,
                project_id=project,
                source_id=source_id,
                auto_assign=auto_assign,
            )
            .on_conflict_do_update(
                index_elements=[LeadAssignmentRule.project_id, LeadAssignmentRule.source_id],
                set_={"auto_assign": auto_assign},
            )
            .returning(LeadAssignmentRule.id)
        )
        return uuid.UUID(str(await self.session.scalar(statement)))

    async def set_members(
        self, org: uuid.UUID, rule_id: uuid.UUID, user_ids: list[uuid.UUID]
    ) -> None:
        await self.session.execute(
            delete(LeadAssignmentMember).where(
                LeadAssignmentMember.organization_id == org, LeadAssignmentMember.rule_id == rule_id
            )
        )
        if user_ids:
            await self.session.execute(
                LeadAssignmentMember.__table__.insert(),  # type: ignore[attr-defined]
                [
                    {"organization_id": org, "rule_id": rule_id, "user_id": u, "position": i}
                    for i, u in enumerate(user_ids)
                ],
            )

    async def next_assignee(self, org: uuid.UUID, rule: LeadAssignmentRule) -> uuid.UUID | None:
        """Round robin. The cursor is advanced by one atomic UPDATE, so two simultaneous leads
        never take the same turn; suspended users are skipped."""
        turn = await self.session.scalar(
            update(LeadAssignmentRule)
            .where(LeadAssignmentRule.id == rule.id)
            .values(round_robin_cursor=LeadAssignmentRule.round_robin_cursor + 1)
            .returning(LeadAssignmentRule.round_robin_cursor - 1)
        )
        eligible = list(
            await self.session.scalars(
                select(LeadAssignmentMember.user_id)
                .join(
                    USERS,
                    and_(
                        USERS.c.id == LeadAssignmentMember.user_id,
                        USERS.c.organization_id == org,
                        USERS.c.status == "active",
                    ),
                )
                .where(
                    LeadAssignmentMember.organization_id == org,
                    LeadAssignmentMember.rule_id == rule.id,
                )
                .order_by(LeadAssignmentMember.position, LeadAssignmentMember.user_id)
            )
        )
        if not eligible:
            return None
        return eligible[int(turn or 0) % len(eligible)]

    # --- intake keys and events ----------------------------------------------------------------

    async def key_by_hash(self, key_hash: str) -> IntakeKey | None:
        return await self.session.scalar(select(IntakeKey).where(IntakeKey.key_hash == key_hash))

    async def keys(self, org: uuid.UUID, project: uuid.UUID) -> list[IntakeKey]:
        return list(
            await self.session.scalars(
                select(IntakeKey)
                .where(IntakeKey.organization_id == org, IntakeKey.project_id == project)
                .order_by(IntakeKey.created_at)
            )
        )

    async def rejected_counts(self, org: uuid.UUID, project: uuid.UUID) -> dict[uuid.UUID, int]:
        rows = await self.session.execute(
            select(LeadIntakeEvent.intake_key_id, func.count())
            .where(
                LeadIntakeEvent.organization_id == org,
                LeadIntakeEvent.project_id == project,
                LeadIntakeEvent.outcome == "rejected",
                LeadIntakeEvent.intake_key_id.is_not(None),
                LeadIntakeEvent.received_at >= func.now() - text("interval '7 days'"),
            )
            .group_by(LeadIntakeEvent.intake_key_id)
        )
        return {r[0]: int(r[1]) for r in rows if r[0] is not None}

    async def event_by_external(
        self, project: uuid.UUID, source_id: uuid.UUID, external_id: str
    ) -> LeadIntakeEvent | None:
        return await self.session.scalar(
            select(LeadIntakeEvent).where(
                LeadIntakeEvent.project_id == project,
                LeadIntakeEvent.source_id == source_id,
                LeadIntakeEvent.external_id == external_id,
                LeadIntakeEvent.outcome != "rejected",
            )
        )

    async def purge_intake_payloads(self, *, days: int, batch: int) -> int:
        """Set old payloads to NULL (the row stays), a bounded batch at a time."""
        old = (
            select(LeadIntakeEvent.id)
            .where(
                LeadIntakeEvent.payload.is_not(None),
                LeadIntakeEvent.received_at < func.now() - func.make_interval(0, 0, 0, days),
            )
            .limit(batch)
            .scalar_subquery()
        )
        result = await self.session.execute(
            update(LeadIntakeEvent).where(LeadIntakeEvent.id.in_(old)).values(payload=None)
        )
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    # --- imports -------------------------------------------------------------------------------

    async def add_import(self, **values: Any) -> LeadImport:
        record = LeadImport(**values)
        self.session.add(record)
        await self.session.flush()
        return record

    async def add_import_errors(self, import_id: uuid.UUID, issues: list[dict[str, Any]]) -> None:
        if issues:
            await self.session.execute(
                LeadImportError.__table__.insert(),  # type: ignore[attr-defined]
                [{"import_id": import_id, **i} for i in issues],
            )

    async def get_import(
        self, org: uuid.UUID, project: uuid.UUID, import_id: uuid.UUID
    ) -> LeadImport | None:
        return await self.session.scalar(
            select(LeadImport).where(
                LeadImport.id == import_id,
                LeadImport.organization_id == org,
                LeadImport.project_id == project,
            )
        )

    async def import_errors(self, import_id: uuid.UUID, limit: int) -> list[LeadImportError]:
        return list(
            await self.session.scalars(
                select(LeadImportError)
                .where(LeadImportError.import_id == import_id)
                .order_by(LeadImportError.row_number, LeadImportError.id)
                .limit(limit)
            )
        )

    async def existing_phones(self, project: uuid.UUID, phones: Sequence[str]) -> set[str]:
        if not phones:
            return set()
        return set(
            await self.session.scalars(
                select(Lead.phone_e164).where(
                    Lead.project_id == project,
                    Lead.phone_e164.in_(phones),
                    Lead.merged_into_id.is_(None),
                    Lead.anonymized_at.is_(None),
                )
            )
        )


# --- lists and segments ------------------------------------------------------------------------

MEMBER_CHUNK = 1000  # rows per INSERT, well under the driver's parameter limit


class AudienceRepository:
    """Queries for lists and segments. Member counts use the same filter as the leads list, so a
    count never includes a lead the caller could not open, nor an archived or merged one."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def count_leads(
        self, org: uuid.UUID, project: uuid.UUID, f: LeadFilters, viewer: Viewer
    ) -> int:
        statement = select(func.count(Lead.id)).where(
            Lead.organization_id == org, Lead.project_id == project
        )
        statement = apply_lead_filters(statement, f, viewer)
        return int(await self.session.scalar(statement) or 0)

    async def user_name(self, user_id: uuid.UUID | None) -> str | None:
        if user_id is None:
            return None
        name = await self.session.scalar(select(USERS.c.name).where(USERS.c.id == user_id))
        return cast("str | None", name)

    # --- lists ---------------------------------------------------------------------------------

    async def lists(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        viewer: Viewer,
        *,
        q: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[Row[Any]], int]:
        where = [LeadList.organization_id == org, LeadList.project_id == project]
        if q:
            where.append(LeadList.name.ilike(_like(q), escape="\\"))
        members: Select[Any] = cast(
            "Select[Any]",
            select(LeadListMember.list_id.label("list_id"), func.count(Lead.id).label("n"))
            .join(Lead, Lead.id == LeadListMember.lead_id)
            .where(LeadListMember.organization_id == org, LeadListMember.project_id == project),
        )
        counts = apply_lead_filters(members, LeadFilters(), viewer)
        counts_sq = counts.group_by(LeadListMember.list_id).subquery()
        statement = (
            select(
                LeadList,
                func.coalesce(counts_sq.c.n, 0).label("member_count"),
                USERS.c.name.label("created_by_name"),
            )
            .outerjoin(counts_sq, counts_sq.c.list_id == LeadList.id)
            .outerjoin(USERS, USERS.c.id == LeadList.created_by)
            .where(*where)
            .order_by(func.lower(LeadList.name), LeadList.id)
            .limit(limit)
            .offset(offset)
        )
        rows = list((await self.session.execute(statement)).all())
        total = await self.session.scalar(select(func.count(LeadList.id)).where(*where))
        return rows, int(total or 0)

    async def list_one(
        self, org: uuid.UUID, project: uuid.UUID, list_id: uuid.UUID, *, lock: bool = False
    ) -> LeadList | None:
        statement = select(LeadList).where(
            LeadList.id == list_id, LeadList.organization_id == org, LeadList.project_id == project
        )
        if lock:
            statement = statement.with_for_update()
        return cast("LeadList | None", await self.session.scalar(statement))

    async def add_members(
        self,
        org: uuid.UUID,
        project: uuid.UUID,
        list_id: uuid.UUID,
        lead_ids: Sequence[uuid.UUID],
        added_by: uuid.UUID | None,
    ) -> int:
        """Adds the leads that are not in the list yet and returns how many that was. A lead that
        is already there is left alone: the primary key decides, so two people adding the same
        lead at the same moment still give one membership."""
        added = 0
        for start in range(0, len(lead_ids), MEMBER_CHUNK):
            chunk = lead_ids[start : start + MEMBER_CHUNK]
            statement = (
                pg_insert(LeadListMember)
                .values(
                    [
                        {
                            "organization_id": org,
                            "project_id": project,
                            "list_id": list_id,
                            "lead_id": lead_id,
                            "added_by": added_by,
                        }
                        for lead_id in chunk
                    ]
                )
                .on_conflict_do_nothing(index_elements=["list_id", "lead_id"])
                .returning(LeadListMember.lead_id)
            )
            added += len(list(await self.session.scalars(statement)))
        return added

    async def remove_members(self, list_id: uuid.UUID, lead_ids: Sequence[uuid.UUID]) -> int:
        result = await self.session.execute(
            delete(LeadListMember)
            .where(LeadListMember.list_id == list_id, LeadListMember.lead_id.in_(lead_ids))
            .returning(LeadListMember.lead_id)
        )
        return len(result.all())

    async def touch_list(self, list_id: uuid.UUID) -> None:
        await self.session.execute(
            update(LeadList).where(LeadList.id == list_id).values(updated_at=func.now())
        )

    async def move_memberships(self, org: uuid.UUID, source: uuid.UUID, target: uuid.UUID) -> None:
        """A merged lead's lists pass to the lead it was merged into. Where both were in the same
        list, the survivor stays in it once."""
        moved = select(
            LeadListMember.organization_id,
            LeadListMember.project_id,
            LeadListMember.list_id,
            literal(target, Uuid).label("lead_id"),
            LeadListMember.added_by,
            LeadListMember.added_at,
        ).where(LeadListMember.organization_id == org, LeadListMember.lead_id == source)
        await self.session.execute(
            pg_insert(LeadListMember)
            .from_select(
                ["organization_id", "project_id", "list_id", "lead_id", "added_by", "added_at"],
                moved,
            )
            .on_conflict_do_nothing(index_elements=["list_id", "lead_id"])
        )
        await self.session.execute(
            delete(LeadListMember).where(
                LeadListMember.organization_id == org, LeadListMember.lead_id == source
            )
        )

    async def segments_using_list(
        self, org: uuid.UUID, project: uuid.UUID, list_id: uuid.UUID
    ) -> list[str]:
        statement = (
            select(LeadSegment.name)
            .where(
                LeadSegment.organization_id == org,
                LeadSegment.project_id == project,
                LeadSegment.rules["list_id"].astext == str(list_id),
            )
            .order_by(LeadSegment.name)
            .limit(5)
        )
        return list(await self.session.scalars(statement))

    # --- segments ------------------------------------------------------------------------------

    async def segments(
        self, org: uuid.UUID, project: uuid.UUID, *, q: str | None, limit: int, offset: int
    ) -> tuple[list[Row[Any]], int]:
        where = [LeadSegment.organization_id == org, LeadSegment.project_id == project]
        if q:
            where.append(LeadSegment.name.ilike(_like(q), escape="\\"))
        statement = (
            select(LeadSegment, USERS.c.name.label("created_by_name"))
            .outerjoin(USERS, USERS.c.id == LeadSegment.created_by)
            .where(*where)
            .order_by(func.lower(LeadSegment.name), LeadSegment.id)
            .limit(limit)
            .offset(offset)
        )
        rows = list((await self.session.execute(statement)).all())
        total = await self.session.scalar(select(func.count(LeadSegment.id)).where(*where))
        return rows, int(total or 0)

    async def segment(
        self, org: uuid.UUID, project: uuid.UUID, segment_id: uuid.UUID, *, lock: bool = False
    ) -> LeadSegment | None:
        statement = select(LeadSegment).where(
            LeadSegment.id == segment_id,
            LeadSegment.organization_id == org,
            LeadSegment.project_id == project,
        )
        if lock:
            statement = statement.with_for_update()
        return cast("LeadSegment | None", await self.session.scalar(statement))
