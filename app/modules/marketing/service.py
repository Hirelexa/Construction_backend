"""Business rules and transaction boundaries (commit happens here, once per use case).

The rules that matter most:
- Every number comes from leads and spend; nothing is stored as a total. A ratio with a zero
  denominator is ``None``, never 0 and never infinity, so "spend and no leads yet" stays visible.
- Spend is a record. Channel, date and amount never change; a wrong entry is voided with a reason
  and a new one is added. Voided entries stay, marked, and are in no total.
- ``record_spend`` is the one place that creates spend, for people now and for connectors later.
"""

import base64
import binascii
import csv
import hashlib
import io
import json
import re
import tempfile
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.file_links import FileLinkOut, issue_link
from app.modules.auth.dependencies import AuthContext, ClientInfo, record_audit
from app.modules.marketing.errors import (
    IdempotencyKeyReusedError,
    PayloadTooLargeError,
    UnsupportedMediaTypeError,
)
from app.modules.marketing.models import (
    CONTENT_TYPES,
    MAX_FILE_BYTES,
    MarketingAsset,
    SpendAttachment,
    SpendEntry,
)
from app.modules.marketing.repository import MarketingRepository, SpendFilters
from app.modules.marketing.schemas import (
    AttachmentOut,
    ChannelRow,
    Funnel,
    MarketingAssetOut,
    MarketingAssetPage,
    Metrics,
    SpendCreate,
    SpendDetail,
    SpendOut,
    SpendPage,
    SpendUpdate,
    SummaryOut,
)
from app.modules.marketing.storage import FileStorage, new_key

MAX_RANGE_DAYS = 366
MAX_ATTACHMENTS = 5
EXPORT_ROWS = 50_000
EXPORT_BATCH = 1000
DEFAULT_DAYS = 30
PURGE_AFTER = timedelta(days=1)
_CENT = Decimal("0.01")
_RATIO = Decimal("0.0001")
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_SAFE_KEY = re.compile(r"^[A-Za-z0-9_-]{8,100}$")


def sniff(head: bytes) -> str | None:
    """What a file really is, from its first bytes. Its name and declared type are not trusted."""
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    return None


def clean_file_name(raw: str) -> str:
    """For display only: no directories, no control characters, at most 255 characters."""
    name = re.split(r"[\\/]", raw)[-1]
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    return name[:255] or "file"


def _money(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _per(spend: Decimal, count: int) -> Decimal | None:
    return None if count == 0 else _money(spend / count)


def metrics(
    *,
    leads: int,
    junk: int,
    qualified: int,
    visits: int,
    converted: int,
    booked: int,
    spend: Decimal,
    booking_value: Decimal = Decimal(0),
) -> Metrics:
    """Rounding happens once, here, at the edge: amounts to 2 places and ratios to 4, half up."""
    return Metrics(
        leads=leads,
        junk_leads=junk,
        qualified_leads=qualified,
        site_visit_leads=visits,
        converted_leads=converted,
        booked_leads=booked,
        spend=_money(spend),
        cost_per_lead=_per(spend, leads),
        cost_per_qualified_lead=_per(spend, qualified),
        cost_per_site_visit=_per(spend, visits),
        cost_per_booking=_per(spend, booked),
        visit_rate=None
        if leads == 0
        else (Decimal(visits) / leads).quantize(_RATIO, ROUND_HALF_UP),
        booking_value=_money(booking_value),
        roi=None
        if spend == 0
        else ((booking_value - spend) / spend).quantize(_RATIO, ROUND_HALF_UP),
    )


def _from_row(row: Any) -> Metrics:
    return metrics(
        leads=row.leads,
        junk=row.junk_leads,
        qualified=row.qualified_leads,
        visits=row.site_visit_leads,
        converted=row.converted_leads,
        booked=row.booked_leads,
        spend=Decimal(row.spend),
        booking_value=Decimal(row.booking_value),
    )


def _sum(rows: Sequence[Any]) -> Metrics:
    return metrics(
        leads=sum(r.leads for r in rows),
        junk=sum(r.junk_leads for r in rows),
        qualified=sum(r.qualified_leads for r in rows),
        visits=sum(r.site_visit_leads for r in rows),
        converted=sum(r.converted_leads for r in rows),
        booked=sum(r.booked_leads for r in rows),
        spend=sum((Decimal(r.spend) for r in rows), Decimal(0)),
        booking_value=sum((Decimal(r.booking_value) for r in rows), Decimal(0)),
    )


def _cell(value: object) -> str:
    """A cell starting with = + - or @ would run as a formula in a spreadsheet: write it as text."""
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(_FORMULA_START) else text


def encode_cursor(entry_date: date, entry_id: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(f"{entry_date.isoformat()}|{entry_id}".encode()).decode()


def decode_cursor(cursor: str) -> tuple[date, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode()).decode()
        day, _, ident = raw.partition("|")
        return date.fromisoformat(day), uuid.UUID(ident)
    except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise UnprocessableError("The cursor is not valid.") from exc


@dataclass(frozen=True)
class SpendActor:
    """Who is recording spend: a person, or (later) a connector with no user."""

    organization_id: uuid.UUID
    user_id: uuid.UUID | None
    label: str


class MarketingService:
    def __init__(
        self,
        session: AsyncSession,
        storage: FileStorage,
        *,
        low_volume: int = 5,
        max_age_days: int = 730,
    ) -> None:
        self.session = session
        self.repo = MarketingRepository(session)
        self.storage = storage
        self.low_volume = low_volume
        self.max_age_days = max_age_days

    async def _project(self, auth: AuthContext, project_id: uuid.UUID) -> Any:
        project = await self.repo.project(auth.organization.id, project_id)
        if project is None:
            raise NotFoundError("Project not found.")
        return project

    # --- the summary ---------------------------------------------------------------------------

    async def summary(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        *,
        date_from: date | None,
        date_to: date | None,
        group_by: str,
        compare: bool,
        campaign: str | None,
        source_id: uuid.UUID | None = None,
    ) -> SummaryOut:
        org = auth.organization.id
        project = await self._project(auth, project_id)
        end = date_to or project.today + timedelta(days=1)
        start = date_from or end - timedelta(days=DEFAULT_DAYS)
        if not start < end:
            raise UnprocessableError("'from' must be before 'to'.")
        if (end - start).days > MAX_RANGE_DAYS:
            raise UnprocessableError(f"The range can be at most {MAX_RANGE_DAYS} days.")

        # A fixed number of queries whatever the number of channels or leads.
        rows = await self.repo.summary_rows(
            org,
            project_id,
            group_by=group_by,
            date_from=start,
            date_to=end,
            timezone=project.timezone,
            campaign=campaign,
            source_id=source_id,
        )
        by_key = {row.k: row for row in rows}
        out: list[ChannelRow] = []
        if group_by == "source":
            connected = await self.repo.connected_sources(org, project_id)
            for source in await self.repo.sources(org):
                row = by_key.get(str(source.id))
                if not source.is_active and row is None:
                    continue  # a turned-off channel with no history in the range is not shown
                out.append(
                    self._row(
                        row,
                        key=str(source.id),
                        label=source.name,
                        kind=source.kind,
                        state=self._state(source.kind, str(source.id) in connected),
                        is_active=source.is_active,
                    )
                )
            if "" in by_key:
                out.append(self._row(by_key[""], key=None, label="Unattributed"))
        else:
            for key in sorted(by_key, key=lambda k: (k == "", k)):
                row = by_key[key]
                label = row.label or (
                    "No campaign" if group_by == "campaign" and not key else key or "None"
                )
                out.append(self._row(row, key=key or None, label=label))

        total = _sum(rows)
        keyed = [r for r in out if r.key is not None]
        ranking = sorted(
            (r for r in keyed if r.spend > 0),
            key=lambda r: (r.cost_per_booking is None, r.cost_per_booking or Decimal(0), -r.spend),
        )
        best = next(
            (r for r in ranking if r.cost_per_booking is not None and not r.low_volume), None
        )
        reliable = [r for r in ranking if not r.low_volume]
        worst = max(
            reliable,
            key=lambda r: r.spend / max(Decimal(r.booked_leads), Decimal("0.5")),
            default=None,
        )

        result = SummaryOut(
            date_from=start,
            date_to=end,
            group_by=group_by,
            timezone=project.timezone,
            low_volume_threshold=self.low_volume,
            rows=out,
            total=total,
            funnel=Funnel(
                leads=total.leads,
                site_visits=total.site_visit_leads,
                bookings=total.booked_leads,
                spend=total.spend,
            ),
            ranking=[r.key for r in ranking if r.key is not None],
            best=best.key if best else None,
            worst=worst.key if worst else None,
        )
        if compare:
            length = end - start
            earlier = await self.repo.summary_rows(
                org,
                project_id,
                group_by="source",
                date_from=start - length,
                date_to=start,
                timezone=project.timezone,
                campaign=campaign,
                source_id=source_id,
            )
            result.previous_from, result.previous_to = start - length, start
            result.previous = _sum(earlier)
        return result

    def _row(
        self,
        row: Any,
        *,
        key: str | None,
        label: str,
        kind: str | None = None,
        state: str | None = None,
        is_active: bool | None = None,
    ) -> ChannelRow:
        if row is None:
            base = metrics(
                leads=0, junk=0, qualified=0, visits=0, converted=0, booked=0, spend=Decimal(0)
            )
        else:
            base = _from_row(row)
        return ChannelRow(
            **base.model_dump(),
            key=key,
            label=label,
            kind=kind,
            state=state,
            is_active=is_active,
            low_volume=base.leads < self.low_volume,
            no_leads_yet=base.spend > 0 and base.leads == 0,
        )

    @staticmethod
    def _state(kind: str, has_intake_key: bool) -> str:
        if kind == "built_in":
            return "Built in"
        if kind == "digital":
            return "Connected" if has_intake_key else "Not connected"
        return "Connected" if has_intake_key else "Manual"

    # --- reading spend -------------------------------------------------------------------------

    async def list_spend(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        filters: SpendFilters,
        *,
        cursor: str | None,
        limit: int,
    ) -> SpendPage:
        org = auth.organization.id
        await self._project(auth, project_id)
        after = decode_cursor(cursor) if cursor else None
        rows = await self.repo.list_entries(org, project_id, filters, after=after, limit=limit + 1)
        page = rows[:limit]
        total, count = await self.repo.totals(org, project_id, filters)
        return SpendPage(
            items=[SpendOut.model_validate(dict(r._mapping)) for r in page],
            next_cursor=(
                encode_cursor(page[-1].spend_date, page[-1].id) if len(rows) > limit else None
            ),
            total_amount=_money(total),
            entry_count=count,
        )

    async def spend_detail(
        self, auth: AuthContext, project_id: uuid.UUID, entry_id: uuid.UUID
    ) -> SpendDetail:
        await self._project(auth, project_id)
        return await self._detail(auth.organization.id, project_id, entry_id)

    async def _detail(
        self, org: uuid.UUID, project_id: uuid.UUID, entry_id: uuid.UUID
    ) -> SpendDetail:
        row = await self.repo.entry_row(org, project_id, entry_id)
        if row is None:
            raise NotFoundError("Spend entry not found.")
        attachments = await self.repo.attachments(entry_id)
        return SpendDetail(
            **SpendOut.model_validate(dict(row._mapping)).model_dump(),
            attachments=[
                AttachmentOut.model_validate(a, from_attributes=True) for a in attachments
            ],
        )

    # --- recording spend ------------------------------------------------------------------------

    async def record_spend(
        self,
        actor: SpendActor,
        project_id: uuid.UUID,
        *,
        source_id: uuid.UUID,
        spend_date: date,
        amount: Decimal,
        campaign: str | None = None,
        note: str | None = None,
        origin: str = "manual",
        external_ref: str | None = None,
        idempotency_key: str | None = None,
        request_hash: str | None = None,
    ) -> tuple[SpendEntry, bool]:
        """The one place spend is created: manual entries now, connectors later. It owns the
        validation and the idempotency. Returns the entry and whether it was newly created; a
        repeated Idempotency-Key or external reference returns the first entry and writes nothing.
        The caller audits and commits."""
        org = actor.organization_id
        project = await self.repo.project(org, project_id)
        if project is None:
            raise NotFoundError("Project not found.")
        if idempotency_key is not None:
            earlier = await self.repo.entry_by_key(org, idempotency_key)
            if earlier is not None:
                if earlier.request_hash != request_hash:
                    raise IdempotencyKeyReusedError
                return earlier, False
        if external_ref is not None:
            synced = await self.repo.entry_by_external_ref(project_id, source_id, external_ref)
            if synced is not None:
                return synced, False
        source = await self.repo.source(org, source_id)
        if source is None:
            raise NotFoundError("Channel not found.")
        if not source.is_active:
            raise UnprocessableError("This channel is turned off, so spend cannot be added to it.")
        if spend_date > project.today:
            raise UnprocessableError("The date cannot be in the future.")
        if spend_date < project.today - timedelta(days=self.max_age_days):
            raise UnprocessableError(
                f"The date cannot be more than {self.max_age_days} days in the past."
            )
        entry = SpendEntry(
            organization_id=org,
            project_id=project_id,
            source_id=source_id,
            spend_date=spend_date,
            campaign=campaign,
            amount=amount,
            origin=origin,
            external_ref=external_ref,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            note=note,
            created_by=actor.user_id,
            created_by_label=actor.label,
        )
        try:
            async with self.session.begin_nested():
                await self.repo.add_entry(entry)
        except IntegrityError as exc:
            # Two identical requests at once: the database let one in. Return the winner.
            winner = await self.repo.entry_by_key(org, idempotency_key) if idempotency_key else None
            if winner is None:
                raise ConflictError("This spend entry already exists.") from exc
            if winner.request_hash != request_hash:
                raise IdempotencyKeyReusedError from exc
            return winner, False
        return entry, True

    async def create_spend(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        data: SpendCreate,
        idempotency_key: str,
        client: ClientInfo,
    ) -> tuple[SpendDetail, bool]:
        if not _SAFE_KEY.fullmatch(idempotency_key):
            raise UnprocessableError(
                "Idempotency-Key must be 8 to 100 letters, digits, '-' or '_'."
            )
        request_hash = hashlib.sha256(
            json.dumps([str(project_id), data.model_dump(mode="json")], sort_keys=True).encode()
        ).hexdigest()
        actor = SpendActor(auth.organization.id, auth.user.id, auth.user.name)
        entry, created = await self.record_spend(
            actor,
            project_id,
            source_id=data.source_id,
            spend_date=data.spend_date,
            amount=data.amount,
            campaign=data.campaign,
            note=data.note,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
        )
        if created:
            await self._audit(
                auth, client, "Recorded spend", entry, f"{entry.amount} for {entry.spend_date}"
            )
        await self.session.commit()
        return await self._detail(auth.organization.id, project_id, entry.id), created

    async def edit_spend(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        entry_id: uuid.UUID,
        data: SpendUpdate,
        client: ClientInfo,
    ) -> SpendDetail:
        await self._project(auth, project_id)
        entry = await self.repo.entry(auth.organization.id, project_id, entry_id)
        if entry is None:
            raise NotFoundError("Spend entry not found.")
        if entry.origin == "synced":
            raise ConflictError("An entry from a connected channel cannot be edited.")
        if entry.voided_at is not None:
            raise ConflictError("A voided entry cannot be edited.")
        values = {name: getattr(data, name) for name in data.model_fields_set - {"version"}}
        if await self.repo.edit_entry(entry_id, data.version, values) is None:
            raise ConflictError("Someone else changed this entry. Reload it and try again.")
        await self._audit(auth, client, "Edited spend", entry, f"{entry.amount}: note or campaign")
        await self.session.commit()
        return await self._detail(auth.organization.id, project_id, entry_id)

    async def void_spend(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        entry_id: uuid.UUID,
        reason: str,
        client: ClientInfo,
    ) -> SpendDetail:
        await self._project(auth, project_id)
        entry = await self.repo.entry(auth.organization.id, project_id, entry_id)
        if entry is None:
            raise NotFoundError("Spend entry not found.")
        done = await self.repo.void_entry(
            entry_id, by=auth.user.id, reason=reason, at=datetime.now(UTC)
        )
        if done is None:
            raise ConflictError("This entry is already voided.")
        await self._audit(
            auth, client, "Voided spend", entry, f"{entry.amount} for {entry.spend_date}"
        )
        await self.session.commit()
        return await self._detail(auth.organization.id, project_id, entry_id)

    # --- attachments -----------------------------------------------------------------------------

    async def add_attachment(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        entry_id: uuid.UUID,
        *,
        file_name: str,
        declared_type: str,
        chunks: AsyncIterator[bytes],
        client: ClientInfo,
    ) -> AttachmentOut:
        """Streams the file to storage in chunks, hashing and counting as it goes, and stops as soon
        as it is too big. The type comes from the content; a mismatch with the declared type is
        refused. The first attachment makes the entry an ``invoice`` entry."""
        org = auth.organization.id
        await self._project(auth, project_id)
        entry = await self.repo.entry(org, project_id, entry_id)
        if entry is None:
            raise NotFoundError("Spend entry not found.")
        if entry.voided_at is not None:
            raise ConflictError("A voided entry cannot take new files.")
        if declared_type not in CONTENT_TYPES:
            raise UnsupportedMediaTypeError
        if len(await self.repo.attachments(entry_id)) >= MAX_ATTACHMENTS:
            raise ConflictError(f"An entry can have at most {MAX_ATTACHMENTS} files.")

        head = b""
        async for chunk in chunks:
            head += chunk
            if len(head) >= 16:
                break
        if not head:
            raise UnprocessableError("The file is empty.")
        actual = sniff(head)
        if actual is None or actual != declared_type:
            raise UnsupportedMediaTypeError

        seen = hashlib.sha256()
        size = 0

        async def stream() -> AsyncIterator[bytes]:
            nonlocal size
            pending: bytes | None = head
            while pending is not None:
                size += len(pending)
                if size > MAX_FILE_BYTES:
                    raise PayloadTooLargeError
                seen.update(pending)
                yield pending
                pending = await anext(chunks, None)

        key = new_key(org, entry_id)
        await self.storage.save(key, stream())
        try:
            attachment = await self.repo.add_attachment(
                SpendAttachment(
                    organization_id=org,
                    spend_entry_id=entry_id,
                    file_name=clean_file_name(file_name),
                    content_type=actual,
                    size_bytes=size,
                    sha256=seen.hexdigest(),
                    storage_key=key,
                    uploaded_by=auth.user.id,
                )
            )
            await self.repo.mark_invoice(entry_id)
            await self._audit(auth, client, "Added attachment", entry, f"{size} bytes, {actual}")
            await self.session.commit()
        except BaseException:
            await self.storage.delete(key)
            raise
        return AttachmentOut.model_validate(attachment, from_attributes=True)

    # --- marketing assets ----------------------------------------------------------------------

    async def list_assets(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        *,
        offset: int,
        limit: int,
        source_id: uuid.UUID | None = None,
    ) -> MarketingAssetPage:
        """The project's assets, or only one channel's when ``source_id`` is given."""
        await self._project(auth, project_id)
        assets, total = await self.repo.assets(
            auth.organization.id, project_id, offset=offset, limit=limit, source_id=source_id
        )
        return MarketingAssetPage(
            items=[
                MarketingAssetOut.model_validate(asset, from_attributes=True) for asset in assets
            ],
            total=total,
        )

    async def add_asset(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        *,
        file_name: str,
        declared_type: str,
        chunks: AsyncIterator[bytes],
        client: ClientInfo,
        source_id: uuid.UUID | None = None,
    ) -> MarketingAssetOut:
        org = auth.organization.id
        await self._project(auth, project_id)
        if declared_type not in CONTENT_TYPES:
            raise UnsupportedMediaTypeError
        if source_id is not None and await self.repo.source(org, source_id) is None:
            raise NotFoundError("Channel not found.")

        head = b""
        async for chunk in chunks:
            head += chunk
            if len(head) >= 16:
                break
        if not head:
            raise UnprocessableError("The file is empty.")
        actual = sniff(head)
        if actual is None or actual != declared_type:
            raise UnsupportedMediaTypeError

        seen = hashlib.sha256()
        size = 0

        async def stream() -> AsyncIterator[bytes]:
            nonlocal size
            pending: bytes | None = head
            while pending is not None:
                size += len(pending)
                if size > MAX_FILE_BYTES:
                    raise PayloadTooLargeError
                seen.update(pending)
                yield pending
                pending = await anext(chunks, None)

        asset_id = uuid.uuid4()
        key = new_key(org, asset_id)
        await self.storage.save(key, stream())
        try:
            asset = await self.repo.add_asset(
                MarketingAsset(
                    id=asset_id,
                    organization_id=org,
                    project_id=project_id,
                    source_id=source_id,
                    file_name=clean_file_name(file_name),
                    content_type=actual,
                    size_bytes=size,
                    sha256=seen.hexdigest(),
                    storage_key=key,
                    uploaded_by=auth.user.id,
                )
            )
            await self._audit_asset(
                auth, client, "Added marketing asset", asset, f"{size} bytes, {actual}"
            )
            await self.session.commit()
        except BaseException:
            await self.storage.delete(key)
            raise
        return MarketingAssetOut.model_validate(asset, from_attributes=True)

    async def asset_for_download(
        self, auth: AuthContext, project_id: uuid.UUID, asset_id: uuid.UUID
    ) -> MarketingAsset:
        await self._project(auth, project_id)
        asset = await self.repo.asset(auth.organization.id, project_id, asset_id)
        if asset is None:
            raise NotFoundError("Marketing asset not found.")
        return asset

    async def asset_link(
        self, auth: AuthContext, project_id: uuid.UUID, asset_id: uuid.UUID, *, ttl_seconds: int
    ) -> FileLinkOut:
        """A short-lived direct link to a brochure or image (or the answer to stream it)."""
        asset = await self.asset_for_download(auth, project_id, asset_id)
        return await issue_link(
            self.storage,
            asset.storage_key,
            file_name=asset.file_name,
            content_type=asset.content_type,
            ttl_seconds=ttl_seconds,
        )

    async def remove_asset(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        asset_id: uuid.UUID,
        client: ClientInfo,
    ) -> None:
        await self._project(auth, project_id)
        asset = await self.repo.mark_asset_deleted(
            auth.organization.id, project_id, asset_id, datetime.now(UTC)
        )
        if asset is None:
            raise NotFoundError("Marketing asset not found.")
        await self._audit_asset(auth, client, "Removed marketing asset", asset, asset.file_name)
        await self.session.commit()

    async def attachment_for_download(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        entry_id: uuid.UUID,
        attachment_id: uuid.UUID,
    ) -> SpendAttachment:
        await self._project(auth, project_id)
        if await self.repo.entry(auth.organization.id, project_id, entry_id) is None:
            raise NotFoundError("Spend entry not found.")
        attachment = await self.repo.attachment(auth.organization.id, entry_id, attachment_id)
        if attachment is None:
            raise NotFoundError("Attachment not found.")
        return attachment

    async def remove_attachment(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        entry_id: uuid.UUID,
        attachment_id: uuid.UUID,
        client: ClientInfo,
    ) -> None:
        await self._project(auth, project_id)
        entry = await self.repo.entry(auth.organization.id, project_id, entry_id)
        if entry is None:
            raise NotFoundError("Spend entry not found.")
        attachment = await self.repo.attachment(auth.organization.id, entry_id, attachment_id)
        if attachment is None:
            raise NotFoundError("Attachment not found.")
        if entry.voided_at is not None:
            raise ConflictError("A voided entry cannot change its files.")
        if entry.origin == "invoice" and len(await self.repo.attachments(entry_id)) <= 1:
            raise ConflictError("An invoice entry needs at least one file. Void the entry instead.")
        await self.repo.mark_attachment_deleted(attachment_id, datetime.now(UTC))
        await self._audit(
            auth, client, "Removed attachment", entry, f"{attachment.size_bytes} bytes"
        )
        await self.session.commit()

    # --- export -----------------------------------------------------------------------------------

    async def export_csv(
        self,
        auth: AuthContext,
        project_id: uuid.UUID,
        filters: SpendFilters,
        client: ClientInfo,
    ) -> tuple[tempfile.SpooledTemporaryFile[bytes], int, bool]:
        """The filtered log as CSV, at most 50,000 rows, read in keyset batches into a temporary
        file that spills to disk, so memory stays small. Returns the file, the row count and
        whether the cap cut it short. One audit entry per export."""
        org = auth.organization.id
        await self._project(auth, project_id)
        out: tempfile.SpooledTemporaryFile[bytes] = tempfile.SpooledTemporaryFile(  # noqa: SIM115
            max_size=1 << 20  # closed by the response that streams it
        )
        text = io.TextIOWrapper(out, encoding="utf-8", newline="")
        writer = csv.writer(text)
        writer.writerow(
            [
                "Date",
                "Channel",
                "Campaign",
                "Amount",
                "Origin",
                "Note",
                "Entered by",
                "Status",
                "Void reason",
            ]
        )
        count = 0
        after: tuple[date, uuid.UUID] | None = None
        truncated = False
        while count < EXPORT_ROWS:
            rows = await self.repo.list_entries(
                org,
                project_id,
                filters,
                after=after,
                limit=min(EXPORT_BATCH, EXPORT_ROWS - count + 1),
            )
            if not rows:
                break
            for row in rows:
                if count == EXPORT_ROWS:
                    truncated = True
                    break
                writer.writerow(
                    _cell(v)
                    for v in (
                        row.spend_date.isoformat(),
                        row.source_name,
                        row.campaign,
                        row.amount,
                        row.origin,
                        row.note,
                        row.created_by_label,
                        "Voided" if row.voided_at else "Active",
                        row.void_reason,
                    )
                )
                count += 1
            if truncated or len(rows) < min(EXPORT_BATCH, EXPORT_ROWS - count + 1):
                break
            after = (rows[-1].spend_date, rows[-1].id)
        text.flush()
        text.detach()
        out.seek(0)
        await record_audit(
            self.session,
            auth,
            client,
            category="Marketing",
            action="Exported spend",
            detail=f"{count} rows" + (" (cut at the limit)" if truncated else ""),
            target_type="spend",
        )
        await self.session.commit()
        return out, count, truncated

    async def _audit(
        self, auth: AuthContext, client: ClientInfo, action: str, entry: SpendEntry, detail: str
    ) -> None:
        await record_audit(
            self.session,
            auth,
            client,
            category="Marketing",
            action=action,
            detail=detail,
            target_type="spend",
            target_id=entry.id,
        )

    async def _audit_asset(
        self, auth: AuthContext, client: ClientInfo, action: str, asset: MarketingAsset, detail: str
    ) -> None:
        await record_audit(
            self.session,
            auth,
            client,
            category="Marketing",
            action=action,
            detail=detail,
            target_type="marketing_asset",
            target_id=asset.id,
        )


async def purge_deleted_attachments(
    session: AsyncSession, storage: FileStorage, *, batch: int = 100, max_batches: int = 50
) -> int:
    """Delete the files of removed attachments and marketing assets. For a scheduler, daily.

    Runs outside any organization, so it needs a database role that sees every one (the owner role
    or a superuser), like the other operator commands. Bounded: ``batch * max_batches`` files.
    """
    repo = MarketingRepository(session)
    removed = 0
    for _ in range(max_batches):
        older_than = datetime.now(UTC) - PURGE_AFTER
        attachments = await repo.purgeable(older_than=older_than, limit=batch)
        assets = await repo.purgeable_assets(older_than=older_than, limit=batch - len(attachments))
        due_count = len(attachments) + len(assets)
        if due_count == 0:
            break
        for attachment in attachments:
            await storage.delete(attachment.storage_key)
        for asset in assets:
            await storage.delete(asset.storage_key)
        await repo.forget_attachments([item.id for item in attachments])
        await repo.forget_assets([item.id for item in assets])
        await session.commit()
        removed += due_count
        if due_count < batch:
            break
    return removed
