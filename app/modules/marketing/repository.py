"""Data access only: no business rules, no commits.

Every method takes the organization and filters on it. Row level security is a second wall behind
this one. The summary reads two grouped aggregates (leads, spend) and joins them *after* grouping,
so 3 spend entries and 10 leads are never multiplied into 30 rows. Lead sources, leads, intake keys
and projects belong to other modules, so they are read here by table and column name, never by
importing those modules' models.
"""

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import (
    Select,
    String,
    Uuid,
    column,
    delete,
    func,
    select,
    table,
    text,
    tuple_,
    update,
)
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.marketing.models import MarketingAsset, SpendAttachment, SpendEntry

LEAD_SOURCES = table(
    "lead_sources",
    column("id", Uuid),
    column("organization_id", Uuid),
    column("name", String),
)

# A key per group, the same expression for leads and for spend. Never user input: a fixed set.
_LEAD_KEY = {
    "source": "coalesce(source_id::text, '')",
    "campaign": "coalesce(campaign_key, '')",
    "month": "to_char(date_trunc('month', created_at AT TIME ZONE :tz), 'YYYY-MM')",
    "week": "to_char(date_trunc('week', created_at AT TIME ZONE :tz), 'YYYY-MM-DD')",
}
_SPEND_KEY = {
    "source": "source_id::text",
    "campaign": "coalesce(campaign_key, '')",
    "month": "to_char(date_trunc('month', spend_date), 'YYYY-MM')",
    "week": "to_char(date_trunc('week', spend_date), 'YYYY-MM-DD')",
}
_NORMALISED_CAMPAIGN = "lower(regexp_replace(btrim(:campaign), '\\s+', ' ', 'g'))"


@dataclass(frozen=True)
class SpendFilters:
    """One filter object for the log, its total and the export, so the export is exactly what the
    screen showed."""

    source_id: uuid.UUID | None = None
    date_from: date | None = None
    date_to: date | None = None  # exclusive
    campaign: str | None = None
    origin: str | None = None
    voided: bool | None = None  # None: both, True: only voided, False: only active


def apply_spend_filters(statement: Select[Any], filters: SpendFilters) -> Select[Any]:
    if filters.source_id is not None:
        statement = statement.where(SpendEntry.source_id == filters.source_id)
    if filters.date_from is not None:
        statement = statement.where(SpendEntry.spend_date >= filters.date_from)
    if filters.date_to is not None:
        statement = statement.where(SpendEntry.spend_date < filters.date_to)
    if filters.campaign is not None:
        statement = statement.where(
            SpendEntry.campaign_key
            == func.lower(func.regexp_replace(func.btrim(filters.campaign), r"\s+", " ", "g"))
        )
    if filters.origin is not None:
        statement = statement.where(SpendEntry.origin == filters.origin)
    if filters.voided is True:
        statement = statement.where(SpendEntry.voided_at.is_not(None))
    elif filters.voided is False:
        statement = statement.where(SpendEntry.voided_at.is_(None))
    return statement


_ATTACHMENT_COUNT = (
    select(func.count())
    .where(SpendAttachment.spend_entry_id == SpendEntry.id, SpendAttachment.deleted_at.is_(None))
    .correlate(SpendEntry)
    .scalar_subquery()
)
_LIST_COLUMNS = (
    SpendEntry.id,
    SpendEntry.source_id,
    LEAD_SOURCES.c.name.label("source_name"),
    SpendEntry.spend_date,
    SpendEntry.campaign,
    SpendEntry.amount,
    SpendEntry.origin,
    SpendEntry.note,
    SpendEntry.created_by_label,
    SpendEntry.created_at,
    SpendEntry.voided_at,
    SpendEntry.void_reason,
    SpendEntry.version,
    _ATTACHMENT_COUNT.label("attachment_count"),
)


class MarketingRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --- other modules' data, read by name -----------------------------------------------------

    async def project(self, organization_id: uuid.UUID, project_id: uuid.UUID) -> Row[Any] | None:
        """The project's timezone and today's date there, worked out by Postgres (which has the
        timezone database), so a spend date is checked against the project's own calendar."""
        return (
            await self.session.execute(
                text(
                    "SELECT id, timezone, (now() AT TIME ZONE timezone)::date AS today "
                    "FROM projects WHERE id = :project AND organization_id = :org"
                ),
                {"project": project_id, "org": organization_id},
            )
        ).first()

    async def source(self, organization_id: uuid.UUID, source_id: uuid.UUID) -> Row[Any] | None:
        return (
            await self.session.execute(
                text(
                    "SELECT id, name::text AS name, is_active FROM lead_sources "
                    "WHERE id = :id AND organization_id = :org"
                ),
                {"id": source_id, "org": organization_id},
            )
        ).first()

    async def sources(self, organization_id: uuid.UUID) -> list[Row[Any]]:
        result = await self.session.execute(
            text(
                "SELECT id, name::text AS name, kind, is_active FROM lead_sources "
                "WHERE organization_id = :org ORDER BY sort_order, name"
            ),
            {"org": organization_id},
        )
        return list(result.all())

    async def connected_sources(
        self, organization_id: uuid.UUID, project_id: uuid.UUID
    ) -> set[str]:
        """Sources that have an active intake key or capture form in this project."""
        result = await self.session.execute(
            text(
                "SELECT DISTINCT source_id::text FROM intake_keys "
                "WHERE organization_id = :org AND project_id = :project AND revoked_at IS NULL "
                "UNION "
                "SELECT DISTINCT source_id::text FROM lead_capture_forms "
                "WHERE organization_id = :org AND project_id = :project AND is_active IS TRUE"
            ),
            {"org": organization_id, "project": project_id},
        )
        return {row[0] for row in result.all()}

    # --- the summary: one query shape for every grouping ---------------------------------------

    async def summary_rows(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        *,
        group_by: str,
        date_from: date,
        date_to: date,
        timezone: str,
        campaign: str | None,
        source_id: uuid.UUID | None = None,
    ) -> list[Row[Any]]:
        """Per group: the lead counts and the spend. Leads are counted by their created time in
        the project's timezone and spend by its calendar date, so both use the same days. Bookings
        are the leads' live bookings (two for a lead that bought two flats), never the ``Booked``
        rating, which can be edited after the booking. The two aggregates are joined only after
        they are grouped. An empty key means "none"."""
        lead_campaign = f"AND campaign_key = {_NORMALISED_CAMPAIGN}" if campaign else ""
        spend_campaign = lead_campaign
        if source_id:
            lead_campaign += " AND source_id = :source"
            spend_campaign += " AND source_id = :source"
        label = "max(campaign)" if group_by == "campaign" else "NULL::text"
        sql = f"""
            WITH lead_agg AS (
              SELECT {_LEAD_KEY[group_by]} AS k, {label} AS label, count(*) AS leads,
                count(*) FILTER (WHERE status = 'Junk/Invalid') AS junk_leads,
                count(*) FILTER (WHERE qualification_status = 'Qualified') AS qualified_leads,
                count(*) FILTER (WHERE site_visit_count > 0) AS site_visit_leads,
                count(*) FILTER (WHERE status = 'Converted to Opportunity') AS converted_leads,
                coalesce(sum((
                  SELECT count(*) FROM bookings b
                  WHERE b.lead_id = leads.id AND b.organization_id = :org
                    AND b.status <> 'cancelled'
                )), 0)::bigint AS booked_leads,
                coalesce(sum((
                  SELECT sum(b.agreement_value) FROM bookings b
                  WHERE b.lead_id = leads.id AND b.organization_id = :org
                    AND b.status <> 'cancelled'
                )), 0) AS booking_value
              FROM leads
              WHERE organization_id = :org AND project_id = :project AND merged_into_id IS NULL
                AND created_at >= (CAST(:d_from AS date)::timestamp AT TIME ZONE :tz)
                AND created_at <  (CAST(:d_to AS date)::timestamp AT TIME ZONE :tz)
                {lead_campaign}
              GROUP BY 1
            ), spend_agg AS (
              SELECT {_SPEND_KEY[group_by]} AS k, {label} AS label, sum(amount) AS spend
              FROM spend_entries
              WHERE organization_id = :org AND project_id = :project AND voided_at IS NULL
                AND spend_date >= :d_from AND spend_date < :d_to
                {spend_campaign}
              GROUP BY 1
            )
            SELECT coalesce(l.k, p.k) AS k, coalesce(l.label, p.label) AS label,
              coalesce(l.leads, 0) AS leads, coalesce(l.junk_leads, 0) AS junk_leads,
              coalesce(l.qualified_leads, 0) AS qualified_leads,
              coalesce(l.site_visit_leads, 0) AS site_visit_leads,
              coalesce(l.converted_leads, 0) AS converted_leads,
              coalesce(l.booked_leads, 0) AS booked_leads,
              coalesce(l.booking_value, 0) AS booking_value,
              coalesce(p.spend, 0) AS spend
            FROM lead_agg l FULL OUTER JOIN spend_agg p ON l.k = p.k
            ORDER BY 1
        """  # noqa: S608  (fragments are from fixed dictionaries; every value is a bound parameter)
        params: dict[str, Any] = {
            "org": organization_id,
            "project": project_id,
            "d_from": date_from,
            "d_to": date_to,
            "tz": timezone,
        }
        if campaign:
            params["campaign"] = campaign
        if source_id:
            params["source"] = source_id
        return list((await self.session.execute(text(sql), params)).all())

    # --- spend entries ---------------------------------------------------------------------------

    async def add_entry(self, entry: SpendEntry) -> SpendEntry:
        self.session.add(entry)
        await self.session.flush()
        return entry

    async def entry_by_key(
        self, organization_id: uuid.UUID, idempotency_key: str
    ) -> SpendEntry | None:
        return (
            await self.session.scalars(
                select(SpendEntry).where(
                    SpendEntry.organization_id == organization_id,
                    SpendEntry.idempotency_key == idempotency_key,
                )
            )
        ).first()

    async def entry_by_external_ref(
        self, project_id: uuid.UUID, source_id: uuid.UUID, external_ref: str
    ) -> SpendEntry | None:
        return (
            await self.session.scalars(
                select(SpendEntry).where(
                    SpendEntry.project_id == project_id,
                    SpendEntry.source_id == source_id,
                    SpendEntry.external_ref == external_ref,
                )
            )
        ).first()

    async def entry(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, entry_id: uuid.UUID
    ) -> SpendEntry | None:
        return (
            await self.session.scalars(
                select(SpendEntry).where(
                    SpendEntry.id == entry_id,
                    SpendEntry.organization_id == organization_id,
                    SpendEntry.project_id == project_id,
                )
            )
        ).first()

    def _list(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, filters: SpendFilters
    ) -> Select[Any]:
        statement = (
            select(*_LIST_COLUMNS)
            .join(
                LEAD_SOURCES,
                (LEAD_SOURCES.c.id == SpendEntry.source_id)
                & (LEAD_SOURCES.c.organization_id == SpendEntry.organization_id),
            )
            .where(
                SpendEntry.organization_id == organization_id,
                SpendEntry.project_id == project_id,
            )
        )
        return apply_spend_filters(statement, filters)

    async def list_entries(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        filters: SpendFilters,
        *,
        after: tuple[date, uuid.UUID] | None,
        limit: int,
    ) -> list[Row[Any]]:
        """Newest first. Keyset pagination: ``after`` is the last (date, id) the client saw."""
        statement = self._list(organization_id, project_id, filters)
        if after is not None:
            statement = statement.where(
                tuple_(SpendEntry.spend_date, SpendEntry.id) < tuple_(after[0], after[1])
            )
        statement = statement.order_by(SpendEntry.spend_date.desc(), SpendEntry.id.desc())
        return list((await self.session.execute(statement.limit(limit))).all())

    async def entry_row(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, entry_id: uuid.UUID
    ) -> Row[Any] | None:
        statement = self._list(organization_id, project_id, SpendFilters()).where(
            SpendEntry.id == entry_id
        )
        row: Row[Any] | None = (await self.session.execute(statement)).first()
        return row

    async def totals(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, filters: SpendFilters
    ) -> tuple[Decimal, int]:
        """The total and count of the filtered entries that are not voided."""
        base = cast(
            Select[Any],
            select(func.coalesce(func.sum(SpendEntry.amount), 0), func.count()),
        ).where(
            SpendEntry.organization_id == organization_id,
            SpendEntry.project_id == project_id,
            SpendEntry.voided_at.is_(None),
        )
        statement = apply_spend_filters(base, filters)
        total, count = (await self.session.execute(statement)).one()
        return Decimal(total), int(count)

    async def edit_entry(
        self, entry_id: uuid.UUID, version: int, values: dict[str, Any]
    ) -> SpendEntry | None:
        """Change the note or the campaign if nobody else did meanwhile (the version matches)."""
        return (
            await self.session.scalars(
                update(SpendEntry)
                .where(
                    SpendEntry.id == entry_id,
                    SpendEntry.version == version,
                    SpendEntry.voided_at.is_(None),
                )
                .values(**values, version=SpendEntry.version + 1)
                .returning(SpendEntry)
                .execution_options(populate_existing=True)
            )
        ).first()

    async def void_entry(
        self, entry_id: uuid.UUID, *, by: uuid.UUID, reason: str, at: datetime
    ) -> SpendEntry | None:
        """A conditional update: voiding twice is one winner and one 409, never two voids."""
        return (
            await self.session.scalars(
                update(SpendEntry)
                .where(SpendEntry.id == entry_id, SpendEntry.voided_at.is_(None))
                .values(voided_at=at, voided_by=by, void_reason=reason)
                .returning(SpendEntry)
                .execution_options(populate_existing=True)
            )
        ).first()

    async def mark_invoice(self, entry_id: uuid.UUID) -> None:
        await self.session.execute(
            update(SpendEntry)
            .where(SpendEntry.id == entry_id, SpendEntry.origin == "manual")
            .values(origin="invoice")
        )

    # --- marketing assets ----------------------------------------------------------------------

    async def assets(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        *,
        offset: int,
        limit: int,
        source_id: uuid.UUID | None = None,
    ) -> tuple[list[MarketingAsset], int]:
        conditions = [
            MarketingAsset.organization_id == organization_id,
            MarketingAsset.project_id == project_id,
            MarketingAsset.deleted_at.is_(None),
        ]
        if source_id is not None:
            conditions.append(MarketingAsset.source_id == source_id)
        total = await self.session.scalar(
            select(func.count()).select_from(MarketingAsset).where(*conditions)
        )
        items = list(
            await self.session.scalars(
                select(MarketingAsset)
                .where(*conditions)
                .order_by(MarketingAsset.created_at.desc(), MarketingAsset.id.desc())
                .offset(offset)
                .limit(limit)
            )
        )
        return items, int(total or 0)

    async def add_asset(self, asset: MarketingAsset) -> MarketingAsset:
        self.session.add(asset)
        await self.session.flush()
        return asset

    async def asset(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, asset_id: uuid.UUID
    ) -> MarketingAsset | None:
        return (
            await self.session.scalars(
                select(MarketingAsset).where(
                    MarketingAsset.id == asset_id,
                    MarketingAsset.organization_id == organization_id,
                    MarketingAsset.project_id == project_id,
                    MarketingAsset.deleted_at.is_(None),
                )
            )
        ).first()

    async def mark_asset_deleted(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, asset_id: uuid.UUID, at: datetime
    ) -> MarketingAsset | None:
        return (
            await self.session.scalars(
                update(MarketingAsset)
                .where(
                    MarketingAsset.id == asset_id,
                    MarketingAsset.organization_id == organization_id,
                    MarketingAsset.project_id == project_id,
                    MarketingAsset.deleted_at.is_(None),
                )
                .values(deleted_at=at)
                .returning(MarketingAsset)
                .execution_options(populate_existing=True)
            )
        ).first()

    async def purgeable_assets(self, *, older_than: datetime, limit: int) -> list[MarketingAsset]:
        return list(
            await self.session.scalars(
                select(MarketingAsset)
                .where(
                    MarketingAsset.deleted_at.is_not(None),
                    MarketingAsset.deleted_at < older_than,
                )
                .order_by(MarketingAsset.deleted_at)
                .limit(limit)
            )
        )

    async def forget_assets(self, ids: list[uuid.UUID]) -> None:
        await self.session.execute(delete(MarketingAsset).where(MarketingAsset.id.in_(ids)))

    # --- attachments ----------------------------------------------------------------------------

    async def attachments(self, entry_id: uuid.UUID) -> list[SpendAttachment]:
        return list(
            await self.session.scalars(
                select(SpendAttachment)
                .where(
                    SpendAttachment.spend_entry_id == entry_id,
                    SpendAttachment.deleted_at.is_(None),
                )
                .order_by(SpendAttachment.created_at, SpendAttachment.id)
            )
        )

    async def add_attachment(self, attachment: SpendAttachment) -> SpendAttachment:
        self.session.add(attachment)
        await self.session.flush()
        return attachment

    async def attachment(
        self, organization_id: uuid.UUID, entry_id: uuid.UUID, attachment_id: uuid.UUID
    ) -> SpendAttachment | None:
        return (
            await self.session.scalars(
                select(SpendAttachment).where(
                    SpendAttachment.id == attachment_id,
                    SpendAttachment.spend_entry_id == entry_id,
                    SpendAttachment.organization_id == organization_id,
                    SpendAttachment.deleted_at.is_(None),
                )
            )
        ).first()

    async def mark_attachment_deleted(self, attachment_id: uuid.UUID, at: datetime) -> bool:
        result = await self.session.scalars(
            update(SpendAttachment)
            .where(SpendAttachment.id == attachment_id, SpendAttachment.deleted_at.is_(None))
            .values(deleted_at=at)
            .returning(SpendAttachment.id)
        )
        return result.first() is not None

    async def purgeable(self, *, older_than: datetime, limit: int) -> list[SpendAttachment]:
        """Removed attachments whose files are due to be deleted. Not scoped to an organization:
        only the purge command calls it, with a role that sees every one."""
        return list(
            await self.session.scalars(
                select(SpendAttachment)
                .where(
                    SpendAttachment.deleted_at.is_not(None), SpendAttachment.deleted_at < older_than
                )
                .order_by(SpendAttachment.deleted_at)
                .limit(limit)
            )
        )

    async def forget_attachments(self, ids: list[uuid.UUID]) -> None:
        await self.session.execute(delete(SpendAttachment).where(SpendAttachment.id.in_(ids)))
